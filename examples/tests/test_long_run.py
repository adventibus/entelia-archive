"""A long-running agent: hundreds of transitions in one run. The snapshot a step sees stays small
(joined promises are dropped from the label), commits do not slow down as the run grows, and the
run's record grows by one promise and one journal record per call (kept for the audit trail)."""

from __future__ import annotations

import time

import fakes
import pytest
from support import events, promises

from entelia import FINISH, Agent, All, Selection, effect_ref, state
from entelia.testing import engine_available, runtime

pytestmark = [pytest.mark.skipif(not engine_available(), reason="build the engine first"), pytest.mark.timeout(300)]

ROUNDS = 150


class Loop(Agent):
    """Calls an effect, takes its result, forgets it, and goes again: three commits per round."""

    name = "demo:loop"
    version = "1.0.0"
    job = effect_ref("demo:job", "^1")

    @state(start=True, to=["take", FINISH], uses={job: 1})
    def call(self, ctx):
        d = ctx.data
        d.setdefault("n", 0)
        d.setdefault("seen", 0)
        if d["n"] >= ctx.input["rounds"]:
            return ctx.finish({"rounds": d["n"], "seen": d["seen"]})
        return ctx.emit(self.job(name=f"j{d['n']}"), label="calls", to="take")

    @state(to=["forget"])
    def take(self, ctx):
        ctx.data["seen"] = max(ctx.data["seen"], len(ctx.promises("calls")))  # what a step sees of the label
        calls = ctx.promises("calls").unjoined()
        if not calls.all_resolved:
            return ctx.pending()
        ctx.data["n"] += 1
        return ctx.join(All(calls), to="forget")

    @state(to=["call"])
    def forget(self, ctx):
        return ctx.drop(Selection("calls", joined="joined"), to="call")


async def test_a_long_run_keeps_its_snapshots_small_and_its_commits_fast(tmp_path):
    async with runtime(tmp_path, agents=[Loop], effects=fakes.ALL) as rt:
        t0 = time.monotonic()
        run = await rt.start("demo:loop", {"rounds": ROUNDS}, run="long1")
        out = await rt.result(run, timeout=280)
        took = time.monotonic() - t0
        assert out == {"rounds": ROUNDS, "seen": 1}  # the label never holds more than the call in flight
        commits = [e["at"] for e in await events(rt.client, run) if e["kind"] == "step.committed"]
        assert len(commits) == 3 * ROUNDS + 1
        gaps = [b - a for a, b in zip(commits, commits[1:])]
        first, last = sorted(gaps[:60])[30], sorted(gaps[-60:])[30]  # median commit-to-commit time
        assert last <= max(5 * first, 0.05), (first, last)  # no slowdown as the run grows
        record = await promises(rt.client, run)
        assert len(record) == ROUNDS and all(p["joined"] is not None for p in record)  # kept, every one taken
        print(f"{ROUNDS} rounds, {len(commits)} commits in {took:.1f}s; median gap {first * 1000:.1f} -> {last * 1000:.1f} ms")
