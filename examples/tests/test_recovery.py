"""Faults and recovery end to end: a handler fault resumed by CONT, an effect worker killed in the
middle of a non-repeatable call (Unknown: observed, or blocked until an operator decides), a
provider that reconciles, and an engine killed and restarted in the middle of a run."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
import recovery
from support import EXAMPLES, events, promises, until

from entelia.testing import engine_available, runtime

pytestmark = [pytest.mark.skipif(not engine_available(), reason="build the engine first"), pytest.mark.timeout(120)]


def effect_worker(url: str, folder, *, hang: bool) -> subprocess.Popen:
    env = {**os.environ, "DEMO_DIR": str(folder)}
    env.pop("DEMO_HANG", None)
    if hang:
        env["DEMO_HANG"] = "1"
    cmd = [sys.executable, "-m", "entelia", "--url", url, "worker", "--path", str(EXAMPLES), "--effects", "recovery"]
    return subprocess.Popen(cmd, env=env, cwd=EXAMPLES, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def _served(rt, n: int) -> None:
    await until(lambda: _count_workers(rt, n), timeout=30)


async def _count_workers(rt, n: int) -> bool:
    return len((await rt.client.workers())["items"]) >= n


async def test_a_fault_needs_attention_and_cont_resumes_it(tmp_path):
    async with runtime(tmp_path, agents=recovery.AGENTS) as rt:
        run = await rt.start("demo:flaky", run="f1")
        row = await rt.wait(run)
        assert row["status"] == "attention"
        [fault] = [a for a in row["attention"] if a["kind"] == "fault"]
        assert "the first run breaks" in fault["fault"]["reason"]  # the reason, for the person who fixes it
        assert any(e["kind"] == "step.fault" for e in await events(rt.client, run))
        await rt.client.signal(run, "CONT")
        assert await rt.result(run) == {"runs": 2}


async def _lose_a_call(rt, tmp_path, agent: str, *, run: str, observe: bool):
    """Start `agent`, let its effect start on a worker that then dies mid-call."""
    worker = effect_worker(rt.url, tmp_path / "fx", hang=True)
    try:
        await _served(rt, 2)
        await rt.client.start(agent, {"amount": 5}, run=run, observe_unknown=observe)
        what = "charge" if agent == "demo:payer" else "transfer"
        await until(lambda: (tmp_path / "fx" / f"{what}.started").exists())
    finally:
        worker.kill()
        worker.wait()


async def test_a_lost_non_repeatable_call_is_observed_as_unknown(tmp_path):
    async with runtime(tmp_path, agents=recovery.AGENTS) as rt:
        await _lose_a_call(rt, tmp_path, "demo:payer", run="u1", observe=True)
        out = await rt.result("u1", timeout=60)
        assert out["status"] == "unknown"  # the agent saw it, and decided (here: to report it)
        [inv] = (await rt.client.invocations(run="u1"))["items"]
        assert inv["status"] == "unknown" and inv["ep"] == 1  # never sent again
        await rt.client.decide("u1", inv["id"], "ok", {"charged": 5})  # later: only the journal learns it
        [inv] = (await rt.client.invocations(run="u1"))["items"]
        assert inv["status"] == "decided" and inv["decision"] == "ok"
        assert (await rt.client.run("u1"))["result"]["status"] == "unknown"


async def test_a_blocked_unknown_waits_for_an_operators_decision(tmp_path):
    async with runtime(tmp_path, agents=recovery.AGENTS) as rt:
        await _lose_a_call(rt, tmp_path, "demo:payer", run="u2", observe=False)
        row = await rt.wait("u2", timeout=60)
        assert row["status"] == "attention" and [a["kind"] for a in row["attention"]] == ["unknown"]
        [p] = [p for p in await promises(rt.client, "u2") if p["kind"] == "effect"]
        assert p["status"] == "pending"  # the agent waits
        await rt.client.decide("u2", p["id"], "ok", {"charged": 5})
        out = await rt.result("u2")
        assert out["status"] == "ok" and out["value"] == {"charged": 5}
        assert (tmp_path / "fx" / "charge.started").read_text() == p["id"]  # it ran once
        [inv] = (await rt.client.invocations(run="u2"))["items"]
        assert inv["status"] == "decided" and inv["decision"] == "ok" and inv["source"] is None  # a decision, not a fact


async def test_a_provider_reconciles_what_a_lost_worker_applied(tmp_path):
    async with runtime(tmp_path, agents=recovery.AGENTS) as rt:
        await _lose_a_call(rt, tmp_path, "demo:mover", run="m1", observe=False)
        await until(lambda: _unknown(rt, "m1"), timeout=30)
        second = effect_worker(rt.url, tmp_path / "fx", hang=False)  # a provider that can reconcile
        try:
            row = await rt.client.wait("m1", 60, stop_on=())  # attention until the provider answers
            assert row["status"] == "done", row
            out = row["result"]
        finally:
            second.terminate()
            second.wait()
        assert out["status"] == "ok" and out["value"] == {"moved": 5, "reconciled": True}
        ledger = (tmp_path / "fx" / "ledger.jsonl").read_text().splitlines()
        assert [json.loads(x)["amount"] for x in ledger] == [5]  # applied once, never re-sent
        [inv] = (await rt.client.invocations(run="m1"))["items"]
        assert inv["status"] == "done_ok" and inv["source"] == "reconcile"


async def _unknown(rt, run: str) -> bool:
    items = (await rt.client.invocations(run=run))["items"]
    return bool(items) and items[0]["status"] == "unknown"


async def test_an_engine_killed_mid_run_resumes_it_and_the_timer_fires_once(tmp_path):
    async with runtime(tmp_path, agents=recovery.AGENTS) as rt:
        run = await rt.start("demo:sleeper", {"seconds": 3}, run="t1")
        await until(lambda: _timer_set(rt, run))
        rt.engine.process.kill()  # a power cut: no graceful shutdown
        rt.engine.process.wait()
        rt.engine.start()  # the same data folder and port; the worker reconnects by itself
        assert await rt.result(run, timeout=60) == {"fired": "ok"}
        fired = [e for e in await events(rt.client, run) if e["kind"] == "promise.settled"]
        assert len(fired) == 1


async def _timer_set(rt, run: str) -> bool:
    return any(p["kind"] == "timer" for p in await promises(rt.client, run))
