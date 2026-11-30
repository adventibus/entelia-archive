"""Complex workflows: fan-out and fan-in (quorum, deadlines, retries, cancel, late results, drop) and
a supervisor of nested children (respawns, TERM of a subtree)."""

from __future__ import annotations

import fakes
import pipeline
import pytest
import supervisor
from support import committed, events, promises, until

from entelia.testing import engine_available, runtime

pytestmark = [pytest.mark.skipif(not engine_available(), reason="build the engine first"), pytest.mark.timeout(120)]


def _pipeline(tmp_path):
    return runtime(tmp_path, agents=[pipeline.Pipeline], effects=fakes.ALL)


async def test_a_failed_source_is_retried_by_the_agent(tmp_path):
    fakes.SCRIPT[("fetch", "b", 1)] = "fail"
    async with _pipeline(tmp_path) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b", "c"], "quorum": 3}, run="p1")
        out = await rt.result(run)
        assert out["got"] == {"a": 10, "b": 10, "c": 10} and out["rounds"] == 2
        assert out["members"] == 0  # the joined fetches were dropped from the label
        assert ("fetch", "b", 2) in fakes.CALLS and ("fetch", "a", 2) not in fakes.CALLS
        steps = [(f, a) for f, a, _ in await committed(rt.client, run)]
        assert steps[:4] == [("plan", "emit"), ("collect", "join"), ("retry", "emit"), ("collect", "join")]
        assert steps[-2:] == [("drain", "drop"), ("summary", "finish")]
        fetches = [p for p in await promises(rt.client, run) if p["kind"] == "effect"]
        assert len(fetches) == 4 and all(p["joined"] is not None for p in fetches)  # each taken once


async def test_a_quorum_cancels_the_stragglers_and_takes_their_end_once(tmp_path):
    fakes.SCRIPT[("fetch", "c", 1)] = "gate:c"
    fakes.SCRIPT[("fetch", "d", 1)] = "gate:d"
    async with _pipeline(tmp_path) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b", "c", "d"], "quorum": 2}, run="p2")
        out = await rt.result(run, timeout=60)
        assert out["got"] == {"a": 10, "b": 10} and out["rounds"] == 1
        assert sorted(x["source"] for x in out["late"]) == ["c", "d"]
        assert {x["status"] for x in out["late"]} == {"cancelled"}
        assert [a for _, a, _ in await committed(rt.client, run)][:3] == ["emit", "join", "cancel"]


async def test_when_success_is_impossible_the_agent_retries_then_fails(tmp_path):
    for attempt in (1, 2):
        fakes.SCRIPT[("fetch", "b", attempt)] = "fail"
    async with _pipeline(tmp_path) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b", "c"], "quorum": 3, "rounds": 2}, run="p3")
        row = await rt.wait(run)
        assert row["status"] == "failed" and row["result"]["reason"] == "not enough answers"
        assert row["result"]["got"] == {"a": 10, "c": 10} and row["result"]["rounds"] == 2
        root = next(a for a in (await rt.client.run(run))["agents"] if a["id"] == run)
        assert root["how"] == "fail" and fakes.CALLS.count(("fetch", "b", 2)) == 1


async def test_a_deadline_gives_a_slow_source_another_round(tmp_path):
    fakes.SCRIPT[("fetch", "b", 1)] = "gate:b"
    async with _pipeline(tmp_path) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b"], "quorum": 2, "deadline": 1}, run="p4")
        # the deadline fires with b still running and nothing failed: a new round, only a new deadline
        await until(lambda: _rounds(rt, run, 2), timeout=30)
        fakes.open_gate("b")
        out = await rt.result(run)
        assert out["got"] == {"a": 10, "b": 10} and out["rounds"] >= 2
        assert fakes.CALLS.count(("fetch", "b", 1)) == 1 and ("fetch", "b", 2) not in fakes.CALLS  # not asked again
        steps = await committed(rt.client, run)
        assert steps[1] == ("collect", "join", "retry") and steps[2] == ("retry", "emit", "collect")


async def test_giving_up_cancels_what_still_runs(tmp_path):
    fakes.SCRIPT[("fetch", "b", 1)] = "gate:b"  # never opened
    async with _pipeline(tmp_path) as rt:
        run = await rt.start("demo:pipeline", {"sources": ["a", "b"], "quorum": 2, "deadline": 1, "rounds": 2}, run="p5")
        row = await rt.wait(run, timeout=60)
        assert row["status"] == "failed" and row["result"]["reason"] == "not enough answers"
        assert ("retry", "cancel", "give_up") in await committed(rt.client, run)
        [b] = [p for p in await promises(rt.client, run) if p["kind"] == "effect" and p["args"]["source"] == "b"]
        assert b["status"] == "cancelled"  # the run did not wait for it


async def _rounds(rt, run, n):
    return sum(1 for _, a, _ in await committed(rt.client, run) if a == "emit") >= n


async def _committed_action(rt, run, action):
    return any(a == action for _, a, _ in await committed(rt.client, run))


# ---- the supervisor ------------------------------------------------------------------------


def _supervisor(tmp_path):
    return runtime(tmp_path, agents=supervisor.AGENTS, effects=fakes.ALL)


async def test_the_supervisor_respawns_a_failed_worker_and_joins_nested_children(tmp_path):
    fakes.SCRIPT[("job", "b", 1)] = "fail"
    jobs = [{"job": "a", "parts": ["a1", "a2"]}, {"job": "b"}, {"job": "c", "parts": ["c1"]}]
    async with _supervisor(tmp_path) as rt:
        run = await rt.start("demo:supervisor", {"jobs": jobs, "retries": 1}, run="s1")
        out = await rt.result(run)
        val = {n: sum(map(ord, n)) % 97 for n in ["a", "a1", "a2", "b", "c", "c1"]}
        assert out["results"] == {"a": val["a"] + val["a1"] + val["a2"], "b": val["b"], "c": val["c"] + val["c1"]}
        assert out["attempts"] == {"a": 1, "b": 2, "c": 1} and out["failed"] == [] and out["ended"] == []
        agents = (await rt.client.run(run))["agents"]
        assert len(agents) == 1 + 4 + 3  # supervisor, four workers (b twice), three helpers
        by_parent = {a["id"]: a["parent"] for a in agents}
        helpers = [a for a in agents if a["definition"].startswith("demo:helper")]
        assert all(by_parent[by_parent[h["id"]]] == run for h in helpers)  # grandchildren
        failed = [p for p in await promises(rt.client, run, agent=run) if p["status"] == "fail"]
        assert len(failed) == 1 and failed[0]["error"]["job"] == "b"  # the child's error, as given


async def test_a_deadline_terms_a_straggling_subtree(tmp_path):
    fakes.SCRIPT[("job", "slow", 1)] = "gate:slow"
    fakes.SCRIPT[("job", "slowpart", 1)] = "gate:slowpart"
    jobs = [{"job": "quick"}, {"job": "slow", "parts": ["slowpart"]}]
    async with _supervisor(tmp_path) as rt:
        run = await rt.start("demo:supervisor", {"jobs": jobs, "deadline": 5}, run="s2")
        out = await rt.result(run, timeout=60)
        assert list(out["results"]) == ["quick"] and out["ended"] == ["slow"]
        agents = {a["id"]: a for a in (await rt.client.run(run))["agents"]}
        slow = [a for a in agents.values() if a["how"] == "signal"]
        assert len(slow) == 2 and {(a["life"], a["how"]) for a in slow} == {("done", "signal")}  # worker + helper
        # TERM reached the gated job and its helper's call: both were asked to stop
        stopped = {i["args"]["name"]: i["status"] for i in (await rt.client.invocations(run=run))["items"]
                   if i["args"]["name"] in ("slow", "slowpart")}  # fmt: skip
        assert set(stopped) == {"slow", "slowpart"}
        assert set(stopped.values()) <= {"cancel_req", "after_cancel", "cancelled"}, stopped
