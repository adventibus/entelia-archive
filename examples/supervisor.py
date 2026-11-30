"""A supervisor of child agents: nested children, respawns, a deadline, and TERM of a subtree.

    Supervisor  --spawn a Worker per job (label workers), then a deadline timer-->  watch
    watch       a worker ended        --join Any(workers)-->   decide
                the deadline fired    --signal TERM to the workers still running-->  watch
                otherwise             pending
    decide      respawn failed jobs (at most `retries` each) --spawn--> watch, or finish

    Worker      runs its job (an effect) and, when asked, a Helper child per part, joins
                everything and finishes with the sum; it fails when its job fails.
    Helper      one effect, its result.

A child's end is its spawn promise's resolution: `ok` with the result after `finish`, `fail` with
the error after `fail`, `cancelled` after TERM (TERM reaches the child's own children too).

    python examples/supervisor.py
"""

from __future__ import annotations

import asyncio
import sys

from entelia import FAIL, FINISH, Agent, All, Any, Runtime, agent_ref, effect_ref, state, timer

try:
    from . import fakes
except ImportError:  # run as a script
    import fakes  # type: ignore[no-redef]


class Helper(Agent):
    """Runs one part of a job."""

    name = "demo:helper"
    version = "1.0.0"
    job = effect_ref("demo:job", "^1")

    @state(start=True, to=["done"], uses={job: 1})
    def go(self, ctx):
        return ctx.emit(self.job(name=ctx.input["part"]), label="part", to="done")

    @state(to=[FINISH, FAIL])
    def done(self, ctx):
        p = ctx.promises("part")
        if not p.all_resolved:
            return ctx.pending()
        return ctx.finish(p[0].value) if p[0].ok else ctx.fail(p[0].error)


class Worker(Agent):
    """Runs a job, with a helper child per part; finishes with the sum."""

    name = "demo:worker"
    version = "1.0.0"
    job = effect_ref("demo:job", "^1")
    helper = agent_ref("demo:helper", "^1")

    @state(start=True, to=["parts"], uses={job: 1})
    def go(self, ctx):
        return ctx.emit(self.job(name=ctx.input["job"], attempt=ctx.input.get("attempt", 1)), label="work", to="parts")

    @state(to=["gather"], uses={helper: 4})
    def parts(self, ctx):
        parts = ctx.input.get("parts", [])
        return ctx.spawn([self.helper(part=p) for p in parts], label="work", to="gather")

    @state(to=[FINISH, FAIL])
    def gather(self, ctx):
        work = ctx.promises("work")
        if not work.all_resolved:
            return ctx.pending()
        bad = [p for p in work if not p.ok]
        if bad:
            return ctx.fail({"job": ctx.input["job"], "error": bad[0].error, "status": bad[0].status})
        return ctx.finish(sum(work.values()))


class Supervisor(Agent):
    """Runs one worker per job, respawns failed ones, ends stragglers at a deadline."""

    name = "demo:supervisor"
    version = "1.0.0"
    worker = agent_ref("demo:worker", "^1")

    @state(start=True, to=["arm"], uses={worker: 8})
    def start_jobs(self, ctx):
        jobs = ctx.input["jobs"]
        ctx.data.update(results={}, failed={}, ended=[], attempts={j["job"]: 1 for j in jobs}, termed=False)
        return ctx.spawn([self.worker(**j) for j in jobs], label="workers", to="arm")

    @state(to=["watch"])
    def arm(self, ctx):
        return ctx.emit(timer(ctx.input.get("deadline", 60)), label="deadline", to="watch")

    @state(to=["decide", "watch"])
    def watch(self, ctx):
        workers = ctx.promises("workers").unjoined()
        if ctx.joinable(Any(workers)):
            for p in workers.resolved():
                job = p.args["job"]
                if p.ok:
                    ctx.data["results"][job] = p.value
                elif p.status == "cancelled":
                    ctx.data["ended"].append(job)
                else:
                    ctx.data["failed"][job] = p.error
            return ctx.join(Any(workers), to="decide")
        if ctx.promises("deadline").all_resolved and not ctx.data["termed"]:
            ctx.data["termed"] = True
            return ctx.signal(workers, "TERM", to="watch")
        return ctx.pending()

    @state(to=["watch", FINISH], uses={worker: 8})
    def decide(self, ctx):
        d = ctx.data
        jobs = {j["job"]: j for j in ctx.input["jobs"]}
        again = [j for j in d["failed"] if d["attempts"][j] <= ctx.input.get("retries", 1) and not d["termed"]]
        if again:
            for j in again:
                d["attempts"][j] += 1
                del d["failed"][j]
            return ctx.spawn([self.worker(**{**jobs[j], "attempt": d["attempts"][j]}) for j in again],
                             label="workers", to="watch")  # fmt: skip
        if ctx.promises("workers").unjoined():
            return ctx.go("watch")
        return ctx.finish({"results": d["results"], "failed": sorted(d["failed"]), "ended": sorted(d["ended"]),
                           "attempts": d["attempts"]})  # fmt: skip


AGENTS = [Supervisor, Worker, Helper]


async def main(folder: str = ".entelia-supervisor") -> dict:
    fakes.SCRIPT[("job", "b", 1)] = "fail"  # b fails once, then succeeds when respawned
    jobs = [{"job": "a", "parts": ["a1", "a2"]}, {"job": "b"}, {"job": "c", "parts": ["c1"]}]
    async with Runtime(folder, agents=AGENTS, effects=fakes.ALL) as rt:
        run = await rt.start("demo:supervisor", {"jobs": jobs, "retries": 1})
        result = await rt.result(run, timeout=60)
        print(result)
        return result


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
