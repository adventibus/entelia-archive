"""Sessions as the interface: rerun from an agent, fork, attach, answers, the lease.

What must hold
  * a resume with `rerun_from` replays what finished before the agent and runs it and every call
    that started after it again, in a new journal generation (the earlier one stays as it was);
    what the rerun calls wrote leaves the index first; the episodes read the new generation;
  * a fork (`command_framework.app`) is a new session with the same context; edited artifacts go
    through their contracts; resuming the fork leaves the source as it was;
  * attaching copies another session's artifacts, index and state in (the session's own win), and
    an agent with `optional_reads: ["*"]` reads them;
  * a person's answers are given to the session, not to the call that resumes it; a question
    unanswered past the run's `answer_timeout_s` takes its default on resume;
  * a session runs one run at a time: a run whose heartbeat is fresh keeps others out.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from command_framework.adapters import FilesStore
from command_framework.app import SessionError, Sessions, attach_session
from command_framework.runtime import (
    STATUS_PATH,
    NothingToResume,
    RunWaiting,
    SessionBusy,
    give_answers,
    read_episodes,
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
        await ctx.write("seen", {"raw": raw["value"], "stages": sorted(state["stages"])})
    """,
)


def tools() -> MemoryTools:
    return MemoryTools(handlers={"geo.measure": lambda a: {"value": a.get("x", 0) * 10}})


def measured(t: MemoryTools) -> list[int]:
    return [c["arguments"]["x"] for c in t.calls if c["tool"] == "measure"]


def payload(t: MemoryTools, agent: str, kind: str) -> dict:
    return json.loads(t.files[f"artifacts/{agent}/{kind}.json"])["payload"]


# ---- rerun from an agent -----------------------------------------------------------------------
def test_a_rerun_from_an_agent_replays_before_and_runs_the_rest(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    t = tools()
    run_agent(feature, "pipeline", store=FilesStore(t), tools=t, scenario={"x": 1})
    first_journals = {p: v for p, v in t.files.items() if p.startswith(".journal/run-1/")}
    results = run_agent(
        feature, "pipeline", store=FilesStore(t), tools=t, resume=True, rerun_from="publish"
    )
    assert {r.agent: r.status for r in results} == {
        "fetch": "replayed",
        "publish": "succeeded",
        "pipeline": "succeeded",
    }
    assert measured(t) == [1, 10, 10]  # fetch's tool once; publish's twice (first run, rerun)
    assert {p: v for p, v in t.files.items() if p.startswith(".journal/run-1/")} == first_journals
    board = asyncio.run(read_status(FilesStore(t)))
    assert (
        board["generation"] == 1 and board["reruns"][0]["from_call"] == "pipeline/agent.publish#1"
    )
    episodes = {e["agent"]: e for e in asyncio.run(read_episodes(FilesStore(t)))}
    assert [s["name"] for s in episodes["publish"]["steps"]][-1] == "geo.measure"
    assert [s["name"] for s in episodes["fetch"]["steps"]] == ["geo.measure"]
    # a later plain resume of the finished run continues from the new generation
    with pytest.raises(NothingToResume):
        run_agent(feature, "pipeline", store=FilesStore(t), tools=t, resume=True, rerun_from="x")


def test_a_fork_is_a_new_session_with_the_same_context(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    sessions_tools = {"a": tools(), "b": tools(), "c": tools()}
    sessions = Sessions(lambda s: sessions_tools[s])
    asyncio.run(sessions.start("a", feature, "pipeline", scenario={"x": 3}))
    record = asyncio.run(sessions.fork("a", "b", edits={"raw": {"value": 5}}))
    assert record["origin"] == "a" and record["edited"] == ["raw"]
    asyncio.run(sessions.resume("b", feature, "pipeline", rerun_from="publish"))
    assert payload(sessions_tools["b"], "publish", "published") == {"value": 50}
    assert payload(sessions_tools["a"], "publish", "published") == {"value": 300}
    assert (asyncio.run(sessions.status("b")) or {})["status"] == "succeeded"
    with pytest.raises(SessionError, match="already holds a run"):
        asyncio.run(sessions.fork("a", "b"))
    with pytest.raises(SessionError, match="holds none"):
        asyncio.run(sessions.fork("a", "c", edits={"nothing": {}}))


def test_an_attached_session_is_copied_in_and_read_like_ones_own(make_feature):
    feature = make_feature({"fetch": FETCH, "publish": PUBLISH, "pipeline": PIPELINE})
    analysis = tools()
    run_agent(feature, "pipeline", store=FilesStore(analysis), tools=analysis, scenario={"x": 2})
    reader = make_feature({"reader": READER, "fetch": FETCH})
    chat = tools()
    brought = asyncio.run(attach_session(FilesStore(analysis), FilesStore(chat), "analysis"))
    assert brought == ["published", "raw"]
    run_agent(reader, "reader", store=FilesStore(chat), tools=chat)
    seen = payload(chat, "reader", "seen")
    assert seen["raw"] == 20 and seen["stages"] == ["fetch", "publish"]
    assert json.loads(chat.files["analysis/attached.json"])[0]["session"] == "analysis"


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


def test_answers_are_given_to_the_session(make_feature):
    feature = make_feature({"picker": PICKER})
    t = MemoryTools()
    with pytest.raises(RunWaiting):
        run_agent(feature, "picker", store=FilesStore(t), tools=t)
    asyncio.run(give_answers(FilesStore(t), {"picker:which": "b"}))
    run_agent(feature, "picker", store=FilesStore(t), tools=t, resume=True)
    assert payload(t, "picker", "pick") == {"picked": "b"}


# ---- the lease ---------------------------------------------------------------------------------
def test_a_running_session_keeps_others_out_until_its_heartbeat_is_old(make_feature):
    feature = make_feature({"fetch": FETCH})
    t = tools()
    run_agent(feature, "fetch", store=FilesStore(t), tools=t, scenario={"x": 1})
    board = json.loads(t.files[STATUS_PATH])
    board.update(status="running", beat=time.time())
    t.files[STATUS_PATH] = json.dumps(board)
    with pytest.raises(SessionBusy):
        run_agent(feature, "fetch", store=FilesStore(t), tools=t, resume=True)
    board["beat"] = time.time() - 3600  # the other process died long ago
    t.files[STATUS_PATH] = json.dumps(board)
    run_agent(feature, "fetch", store=FilesStore(t), tools=t, resume=True)
