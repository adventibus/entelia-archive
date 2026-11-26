"""Durable runs: every finished call is journaled; a run resumes from its session.

What must hold
  * after a crash, `resume=True` on the same session replays finished calls (a finished child
    agent does not run again: no tool calls) and continues the interrupted one live;
  * the status board in the session shows each agent call's status, before and after resume,
    and can be read from outside (`read_status`);
  * `ctx.status()` tells an agent which of its agents are ready (reads exist) and done;
  * a resumed call whose arguments differ from the journal's stops the resume;
  * there is nothing to resume in an empty session, or for another agent;
  * an llm agent resumed replays its model's earlier turns, so it decides the same way.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, call, say
from command_framework.runtime import (
    AgentFailed,
    NothingToResume,
    ReplayMismatch,
    read_status,
    run_agent,
)
from command_framework.testing import MemoryTools

FETCH = (
    """\
    id: fetch
    writes: [raw]
    tools: [geo.measure]
    """,
    """\
    async def run(ctx):
        got = await ctx.call("geo.measure", x=ctx.arguments.get("x", 1))
        await ctx.write("raw", {"value": got["value"]})
    """,
)
PUBLISH = (
    """\
    id: publish
    reads: [raw]
    writes: [published]
    tools: [geo.flaky]
    """,
    """\
    async def run(ctx):
        raw = (await ctx.input("raw")).payload
        await ctx.call("geo.flaky")
        await ctx.write("published", {"value": raw["value"]})
    """,
)
PIPELINE = (
    """\
    id: pipeline
    writes: []
    tools: [agent.fetch, agent.publish]
    """,
    """\
    async def run(ctx):
        await ctx.status()
        await ctx.call("agent.fetch", x=ctx.scenario.get("x", 1))
        assert (await ctx.status())["agents"]["publish"]["ready"]
        await ctx.call("agent.publish")
    """,
)


class Flaky:
    """A tool that fails the first `failures` times, like a crash in the middle of a run."""

    def __init__(self, failures: int) -> None:
        self.failures = failures

    def __call__(self, _arguments: dict) -> dict:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("the server went away")
        return {"ok": True}


def tools(flaky: Flaky) -> MemoryTools:
    return MemoryTools(
        handlers={"geo.measure": lambda a: {"value": a.get("x", 0) * 10}, "geo.flaky": flaky}
    )


def measured(t: MemoryTools) -> int:
    return sum(1 for c in t.calls if c["tool"] == "measure")


def test_a_crashed_run_resumes_from_its_session(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools(Flaky(failures=1))
    with pytest.raises(AgentFailed, match="publish"):
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 4})
    board = asyncio.run(read_status(FilesStore(t)))
    assert board["status"] == "failed" and board["attempt"] == 1
    statuses = {c["agent"]: c["status"] for c in board["calls"].values()}
    assert statuses == {"pipeline": "failed", "fetch": "succeeded", "publish": "failed"}
    assert measured(t) == 1

    results = run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True)
    assert {r.agent: r.status for r in results} == {
        "fetch": "replayed",
        "publish": "succeeded",
        "pipeline": "succeeded",
    }
    assert measured(t) == 1  # fetch did not run again
    assert json.loads(t.files["artifacts/publish/published.json"])["payload"] == {"value": 40}
    board = asyncio.run(read_status(FilesStore(t)))
    assert board["status"] == "succeeded" and board["attempt"] == 2
    assert {c["agent"]: c["status"] for c in board["calls"].values()} == {
        "pipeline": "succeeded",
        "fetch": "replayed",
        "publish": "succeeded",
    }


def test_a_fresh_run_does_not_replay_an_earlier_one(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools(Flaky(failures=0))
    run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 1})
    run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 1})
    assert measured(t) == 2
    assert asyncio.run(read_status(FilesStore(t)))["run"] == 2


def test_changed_code_stops_the_resume(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools(Flaky(failures=1))
    with pytest.raises(AgentFailed):
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 4})
    t.files["input/workspace_snapshot.json"] = json.dumps({"x": 5})  # fetch now gets other args
    with pytest.raises(AgentFailed) as failed:
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True)
    assert isinstance(failed.value.__cause__, ReplayMismatch)


def test_there_is_nothing_to_resume_in_an_empty_session(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools(Flaky(failures=0))
    with pytest.raises(NothingToResume):
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True)
    run_agent(feature, "fetch", store=FilesStore(t), tools=t)
    with pytest.raises(NothingToResume):
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True)


THINKER = (
    """\
    id: thinker
    modes: [llm]
    writes: [answer]
    tools: [agent.fetch, geo.flaky]
    """,
    """\
    from command_framework.loop import ModelAgent

    async def run(ctx):
        agent = ModelAgent(ctx, instruction="Check the status, fetch, then check the flaky tool.")
        text = await agent.ask("go")
        await ctx.write("answer", {"text": text})
    """,
)


def test_an_llm_agent_resumes_with_the_same_model_turns(make_feature):
    feature = make_feature({"fetch": FETCH, "thinker": THINKER})
    steps = [
        call("session_status"),
        call("agent__fetch", arguments={"x": 2}),
        call("geo__flaky", arguments={}),
        say("all done"),
    ]
    t = tools(Flaky(failures=1))
    # first attempt: three model turns, the flaky tool fails, then the model endpoint dies
    with pytest.raises(AgentFailed, match="model endpoint went away"):
        run_agent(
            feature,
            "thinker",
            store=FilesStore(t),
            tools=t,
            agent_mode="llm",
            model=_failing_after(ScriptedLlm(steps=steps), turns=3),
        )
    assert measured(t) == 1
    # resume with a model that only knows the last turn: turns 1-3 replay from the journal, the
    # flaky call (not journaled, it failed) runs again live, and the model answers
    later = ScriptedLlm(steps=[say("all done")])
    run_agent(feature, "thinker", store=FilesStore(t), tools=t, resume=True, model=later)
    assert json.loads(t.files["artifacts/thinker/answer.json"])["payload"] == {"text": "all done"}
    assert measured(t) == 1  # fetch ran once, in the first attempt
    assert later.cursor == 1  # the new model was asked only once
    flaky_calls = [c for c in t.calls if c["tool"] == "flaky"]
    assert len(flaky_calls) == 2  # failed once, then succeeded on resume


def _failing_after(model: ScriptedLlm, turns: int) -> ScriptedLlm:
    """A scripted model that dies (like a crashed process) after `turns` turns."""

    def step(_request):
        if model.cursor >= turns:
            raise ConnectionError("the model endpoint went away")
        entry = model.steps[model.cursor]
        model.cursor += 1
        return entry

    return ScriptedLlm(step_fn=step)


LOOPER = (
    """\
    id: looper
    reads: [raw]
    writes: [seen]
    tools: [agent.fetch, agent.publish]
    """,
    """\
    async def run(ctx):
        await ctx.call("agent.fetch", x=1)
        first = (await ctx.input("raw")).payload["value"]      # 10, then fetch overwrites raw
        await ctx.call("agent.fetch", x=2)
        await ctx.write("seen", {"first": first})
        await ctx.call("agent.publish")                       # crashes in the first attempt
    """,
)


def test_reads_of_the_session_replay_what_was_seen_then(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "looper": LOOPER})
    t = tools(Flaky(failures=1))
    with pytest.raises(AgentFailed):
        run_agent(feature, "looper", store=FilesStore(t), tools=t)
    assert json.loads(t.files["artifacts/fetch/raw.json"])["payload"] == {"value": 20}
    run_agent(feature, "looper", store=FilesStore(t), tools=t, resume=True)
    # without journaled reads the resumed run would read today's raw (20) and decide otherwise
    assert json.loads(t.files["artifacts/looper/seen.json"])["payload"] == {"first": 10}
    assert measured(t) == 2  # both fetches ran once, in the first attempt
