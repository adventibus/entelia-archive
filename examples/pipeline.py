"""Fan-out and fan-in with a quorum, a deadline, and retries the agent decides.

The agent asks every source at once and needs `quorum` good answers:

    plan     --emit fetches + deadline-->  collect
    collect  quorum reached          --join Quorum-->           stop     (cancel what still runs)
             success impossible      --join Any (the failures)-> retry
             the deadline fired      --join deadline | Any-->    retry
             otherwise               pending (runs again on the next resolution or the deadline)
    retry    another round: the failed sources again, or only a new deadline when the slow ones
             still run (at most `rounds` in all); then give up: cancel what still runs, and fail
    stop     --cancel the round's open fetches-->  drain
    drain    waits until every fetch resolved, takes the late ones once, then drops what it took
    summary  --finish

A round counts every fetch not taken yet (`.unjoined()`): its own, and an earlier round's still
running, so no answer is counted twice and a slow one is still welcome. Its deadline is the timer
created by its own emit (`.since(step)`).

    python examples/pipeline.py
"""

from __future__ import annotations

import asyncio
import sys

from entelia import FAIL, FINISH, Agent, All, Any, Quorum, Runtime, Selection, effect_ref, state, timer

try:
    from . import fakes
except ImportError:  # run as a script
    import fakes  # type: ignore[no-redef]


class Pipeline(Agent):
    """Fetches from every source, needs a quorum of answers, retries failed sources."""

    name = "demo:pipeline"
    version = "1.0.0"
    fetch = effect_ref("demo:fetch", "^1")

    def _round(self, ctx, sources: list[str]):
        ctx.data["round_at"] = ctx.step
        calls = [self.fetch(source=s, attempt=ctx.data["round"]) for s in sources]  # (none: only a new deadline)
        return ctx.emit([*calls, timer(ctx.input.get("deadline", 30))], label="fetch", to="collect")

    @state(start=True, to=["collect"], uses={fetch: 16})
    def plan(self, ctx):
        ctx.data.update(round=1, need=ctx.input["quorum"], got={}, failed=[], late=[])
        return self._round(ctx, ctx.input["sources"])

    def _take(self, ctx, ids: list[str]) -> None:
        """Record what a join takes: answers by source, and the sources that failed."""
        for p in ctx.promises("fetch", ids=ids):
            if p.kind != "effect":
                continue
            if p.ok:
                ctx.data["got"][p.args["source"]] = p.value["value"]
            else:
                ctx.data["failed"].append(p.args["source"])

    @state(to=["stop", "retry"])
    def collect(self, ctx):
        d = ctx.data
        calls = ctx.promises("fetch").effects.unjoined()
        deadline = ctx.promises("fetch").since(d["round_at"]).timers
        need = d["need"] - len(d["got"])
        if ctx.joinable(Quorum(need, calls)):
            self._take(ctx, ctx.evaluate(Quorum(need, calls))[1])
            return ctx.join(Quorum(need, calls), to="stop")
        if calls.ok_count + calls.open_count < need and ctx.joinable(Any(calls)):
            cond = Any(calls)  # success is no longer possible: take the failures, retry them
            self._take(ctx, ctx.evaluate(cond)[1])
            return ctx.join(cond, to="retry")
        if deadline.all_resolved:  # the deadline fired: take what resolved, retry the failures
            cond = All(deadline) | Any(calls)
            self._take(ctx, ctx.evaluate(cond)[1])
            return ctx.join(cond, to="retry")
        return ctx.pending()

    @state(to=["collect", "stop", "give_up", FAIL], uses={fetch: 16})
    def retry(self, ctx):
        d = ctx.data
        if len(d["got"]) >= d["need"]:
            return ctx.go("stop")
        running = [p.id for p in ctx.promises("fetch").effects.unjoined() if not p.resolved]
        if d["round"] >= ctx.input.get("rounds", 3) or not (d["failed"] or running):
            if running:  # nobody will take their answers: cancel them, so that the end does not wait
                return ctx.cancel(ctx.promises("fetch", ids=running), to="give_up")
            return ctx.go("give_up")
        d["round"] += 1
        sources, d["failed"] = sorted(set(d["failed"])), []
        return self._round(ctx, sources)

    @state(to=[FAIL])
    def give_up(self, ctx):
        d = ctx.data
        return ctx.fail({"reason": "not enough answers", "got": d["got"], "rounds": d["round"]})

    @state(to=["drain"])
    def stop(self, ctx):
        running = ctx.promises("fetch").effects.unjoined()
        open_ = [p.id for p in running if not p.resolved]
        if not open_:
            return ctx.go("drain")
        return ctx.cancel(ctx.promises("fetch", ids=open_), to="drain")

    @state(to=["drain", "summary"])
    def drain(self, ctx):
        rest = ctx.promises("fetch").effects.unjoined()
        if not rest.all_resolved:
            return ctx.pending()
        if rest:  # late answers (or cancellations), taken once
            ctx.data["late"] += [{"source": p.args["source"], "status": p.status} for p in rest]
            return ctx.join(All(rest), to="drain")
        # everything was taken: drop the joined members so the label does not grow
        return ctx.drop(Selection("fetch", kind="effect", joined="joined"), to="summary")

    @state(to=[FINISH])
    def summary(self, ctx):
        d = ctx.data
        return ctx.finish({"got": d["got"], "late": d["late"], "rounds": d["round"],
                           "members": len(ctx.promises("fetch").effects)})  # fmt: skip


async def main(folder: str = ".entelia-pipeline") -> dict:
    fakes.SCRIPT[("fetch", "b", 1)] = "fail"
    async with Runtime(folder, agents=[Pipeline], effects=fakes.ALL) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b", "c"], "quorum": 3})
        result = await rt.result(run, timeout=60)
        print(result)
        return result


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
