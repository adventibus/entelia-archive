"""Attached sessions, forks, answer timeouts and the cache.

What must hold
  * attached sessions: an artifact the session lacks is read from the first attached session that
    holds it (the session's own wins); the state includes the attached stages under its own; the
    status lists them; an agent with `optional_reads: ["*"]` may read any type;
  * fork: forking from an agent replays everything that finished before it and runs it and every
    call that started after it again, with edited inputs if given; a branch into another session
    leaves the source as it was; an agent that never ran cannot be forked from;
  * a person's question unanswered past the run's `answer_timeout_s` takes its default on resume;
    without the timeout the run waits again;
  * an agent declaring `cache: true` reuses a result kept in the cache when its code, inputs and
    parameters are the same, and runs again when an input differs.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.runtime import (
    FORK_PATH,
    CannotFork,
    RunWaiting,
    fork_run,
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
        got = await ctx.call("geo.measure", x=ctx.scenario.get("x", 1))
        await ctx.write("raw", {"value": got["value"]})
    """,
)
PUBLISH = (
    """\
    id: publish
    reads: [raw]
    writes: [published]
    tools: [geo.measure]
    """,
    """\
    async def run(ctx):
        raw = (await ctx.input("raw")).payload
        got = await ctx.call("geo.measure", x=raw["value"])
        await ctx.write("published", {"value": got["value"]})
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
        await ctx.call("agent.fetch")
        await ctx.call("agent.publish")
    """,
)
READER = (
    """\
    id: reader
    optional_reads: ["*"]
    writes: [seen]
    """,
    """\
    async def run(ctx):
        raw = (await ctx.input("raw")).payload
        state = await ctx.state()
        status = await ctx.status()
        await ctx.write("seen", {"raw": raw["value"], "stages": sorted(state["stages"]),
                                 "attached": status["attached"]})
    """,
)


def tools() -> MemoryTools:
    return MemoryTools(handlers={"geo.measure": lambda a: {"value": a.get("x", 0) * 10}})


def measured(t: MemoryTools) -> list[int]:
    return [c["arguments"]["x"] for c in t.calls if c["tool"] == "measure"]


def payload(t: MemoryTools, agent: str, kind: str) -> dict:
    return json.loads(t.files[f"artifacts/{agent}/{kind}.json"])["payload"]


# ---- attached sessions -------------------------------------------------------------------------
def test_a_run_reads_what_an_attached_session_holds(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    analysis = tools()
    run_agent(feature, "pipeline", store=FilesStore(analysis), tools=analysis, scenario={"x": 2})
    reader = make_feature({"reader": READER, "fetch": FETCH})
    chat = tools()
    run_agent(
        reader,
        "reader",
        store=FilesStore(chat),
        tools=chat,
        attached={"analysis": FilesStore(analysis)},
    )
    seen = payload(chat, "reader", "seen")
    assert seen["raw"] == 20
    assert seen["stages"] == ["fetch", "publish"]
    assert seen["attached"] == {"analysis": ["published", "raw"]}
    # the session's own artifact wins over the attached one
    run_agent(reader, "fetch", store=FilesStore(chat), tools=chat, scenario={"x": 7})
    run_agent(
        reader, "reader", store=FilesStore(chat), tools=chat, attached={"a": FilesStore(analysis)}
    )
    assert payload(chat, "reader", "seen")["raw"] == 70


# ---- fork --------------------------------------------------------------------------------------
def test_a_branch_reruns_from_an_agent_with_an_edited_input(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    source = tools()
    run_agent(feature, "pipeline", store=FilesStore(source), tools=source, scenario={"x": 3})
    assert payload(source, "publish", "published") == {"value": 300}
    branch = tools()
    record = asyncio.run(
        fork_run(
            FilesStore(source),
            FilesStore(branch),
            from_agent="publish",
            edits={"raw": {"value": 5}},
            origin="source",
        )
    )
    assert record["from_call"] == "pipeline/agent.publish#1"
    assert "artifacts/publish/published.json" not in branch.files
    results = run_agent(feature, "pipeline", store=FilesStore(branch), tools=branch, resume=True)
    assert {r.agent: r.status for r in results} == {
        "fetch": "replayed",
        "publish": "succeeded",
        "pipeline": "succeeded",
    }
    assert measured(branch) == [5]  # fetch's tool call was not made again
    assert payload(branch, "publish", "published") == {"value": 50}
    assert payload(source, "publish", "published") == {"value": 300}  # the source is untouched
    assert json.loads(branch.files[FORK_PATH])["edited"] == ["raw"]


def test_a_run_is_redone_in_place_from_an_agent(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools()
    run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 1})
    store = FilesStore(t)
    asyncio.run(fork_run(store, store, from_agent="fetch"))
    before = len(measured(t))
    results = run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True)
    assert {r.agent: r.status for r in results}["fetch"] == "succeeded"
    assert len(measured(t)) == before + 2  # fetch and publish both ran again
    assert asyncio.run(read_status(FilesStore(t)))["status"] == "succeeded"


def test_an_agent_that_never_ran_cannot_be_forked_from(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools()
    run_agent(feature, "fetch", store=FilesStore(t), tools=t, scenario={"x": 1})
    with pytest.raises(CannotFork, match="publish"):
        asyncio.run(fork_run(FilesStore(t), FilesStore(tools()), from_agent="publish"))


# ---- answer timeout ----------------------------------------------------------------------------
PICKER = (
    """\
    id: picker
    writes: [pick]
    """,
    """\
    from command_framework.runtime import PersonAnswers, decide

    async def run(ctx):
        question = {"id": "which", "question": "Which one?", "facts": ["a", "b"],
                    "schema": {"type": "string"}, "default": "a"}
        await ctx.write("pick", {"picked": await decide(ctx, question, answer=PersonAnswers(ctx))})
    """,
)


def test_an_unanswered_question_takes_its_default_after_the_timeout(make_feature):
    feature = make_feature({"picker": PICKER})
    waiting = MemoryTools()
    with pytest.raises(RunWaiting):
        run_agent(feature, "picker", store=FilesStore(waiting), tools=waiting)
    with pytest.raises(RunWaiting):  # no timeout: it waits again
        run_agent(feature, "picker", store=FilesStore(waiting), tools=waiting, resume=True)

    timed = MemoryTools()
    params = {"answer_timeout_s": 0}
    with pytest.raises(RunWaiting) as first:
        run_agent(feature, "picker", store=FilesStore(timed), tools=timed, parameters=params)
    assert first.value.questions[0]["asked_at"] > 0
    run_agent(feature, "picker", store=FilesStore(timed), tools=timed, resume=True)
    assert payload(timed, "picker", "pick") == {"picked": "a"}


# ---- cache -------------------------------------------------------------------------------------
CACHED = (
    """\
    id: fetch
    writes: [raw]
    tools: [geo.measure]
    cache: true
    """,
    FETCH[1],
)


def test_a_cached_agent_reuses_a_result_with_the_same_inputs(make_feature):
    feature = make_feature({"fetch": CACHED})
    cache = FilesStore(MemoryTools())
    first, second, other = tools(), tools(), tools()
    run_agent(feature, "fetch", store=FilesStore(first), tools=first, cache=cache,
              scenario={"x": 2})  # fmt: skip
    (result,) = run_agent(
        feature, "fetch", store=FilesStore(second), tools=second, cache=cache, scenario={"x": 2}
    )
    assert result.status == "cached" and measured(second) == []
    assert payload(second, "fetch", "raw") == {"value": 20}
    # the same agent with different parameters runs again
    (again,) = run_agent(
        feature,
        "fetch",
        store=FilesStore(other),
        tools=other,
        cache=cache,
        scenario={"x": 2},
        parameters={"ipb_depth": "quick"},
    )
    assert again.status == "succeeded" and measured(other) == [2]
