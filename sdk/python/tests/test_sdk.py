"""The Python SDK on a real engine: agents and effects in this process and in worker processes."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import demo
import pytest

from entelia import Client
from entelia.context import Context, TransitionError
from entelia.engine import EngineProcess
from entelia.testing import engine_available, runtime

ROOT = Path(__file__).resolve().parent  # where `demo` is importable
EVERYTHING = dict(
    agents=[demo.Add, demo.Total, demo.Writer, demo.Careful, demo.Keys, demo.Race],
    effects=[demo.add, demo.note, demo.fail, demo.key],
)
needs_engine = pytest.mark.skipif(not engine_available(), reason="build the engine first")


# ---- without an engine: the definitions and the context ------------------------------------


def test_a_definition_is_canonical_and_declares_only_what_may_happen():
    d = demo.Total.definition()
    assert d["start"] == "split"
    assert d["states"]["split"] == {"to": ["gather"], "uses": {"adder": 2}}
    assert d["imports"] == {"adder": {"agent": "demo:add", "range": "^1"}, "ask": {"effect": "human:ask", "range": "^1"}}
    assert demo.Total.digest() == demo.Total.digest() and demo.Total.digest().startswith("sha256:")


def _task(state, promises=None, decl=None, data=None):
    return {"run": "r", "agent": "r", "state": state, "step": 3, "input": {}, "data": data or {},
            "declaration": decl or {"to": ["next"], "uses": {"plus": 2}},
            "snapshot": {"seq": 1, "promises": promises or {}, "messages": []}}  # fmt: skip


def test_the_context_checks_the_declaration_and_joins():
    ps = {
        "r/1.0": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 1}, "rs": 2, "joined": None},
        "r/1.1": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 2}, "rs": 1, "joined": None},
        "r/1.2": {"kind": "effect", "status": "pending", "label": "x", "rs": 0, "joined": None},
    }
    ctx = Context(_task("s", ps))
    assert not ctx.joinable(demo.All("x"))
    assert ctx.evaluate(demo.First("x")) == (True, ["r/1.1"])  # resolved earliest
    t = ctx.join(demo.First("x"), to="next")
    assert t.body["transition"]["action"] == {"kind": "join", "cond": {"comb": "and", "rules": [
        {"op": "first", "sel": {"label": "x", "kind": None, "joined": "any", "ids": None}}]}}  # fmt: skip
    with pytest.raises(TransitionError):
        ctx.go("elsewhere")
    with pytest.raises(TransitionError):
        ctx.emit([demo.Add.plus(a=1, b=2)] * 3, label="y", to="next")  # three of at most two
    with pytest.raises(TransitionError):
        ctx.join(demo.All("x"), to="next")  # does not hold
    assert [p.id for p in ctx.promises("x").unjoined().resolved()] == ["r/1.0", "r/1.1"]


# ---- on an engine --------------------------------------------------------------------------


@needs_engine
async def test_spawn_join_and_a_human_task(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:total", run="t1")
        row = await rt.wait(run)
        assert row["status"] == "attention"
        [task] = await rt.tasks()
        assert task["question"] == "Multiply by?"
        await rt.answer(run, task["id"], 10)
        assert await rt.result(run) == {"total": 100}
        detail = await rt.client.run(run)
        assert sorted(a["life"] for a in detail["agents"]) == ["done"] * 3


@needs_engine
async def test_an_effect_writes_in_the_runs_workspace(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:writer", {"text": "hello"})
        assert await rt.result(run) == "notes/a.txt"


@needs_engine
async def test_an_effect_error_reaches_the_agent_with_its_class(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:careful")
        out = await rt.result(run)
        assert out["status"] == "fail" and out["error"]["class"] == "refused"


@needs_engine
async def test_first_of_a_race_and_keys(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        out = await rt.result(await rt.start("demo:race"))
        assert len(out["first"]) == 1 and out["first"][0] in (0, 2, 4)
        k1, k2 = await rt.result(await rt.start("demo:keys"))
        assert k1 != k2


@needs_engine
def test_a_killed_worker_s_step_reruns_and_the_effect_is_not_repeated(tmp_path):
    counts = tmp_path / "counts"
    counts.mkdir()
    with EngineProcess(tmp_path / "data") as engine:
        env = {**os.environ, "DEMO_COUNTS": str(counts), "PYTHONPATH": str(ROOT)}
        cmd = [sys.executable, "-m", "entelia", "--url", engine.url, "worker", "--agents", "demo", "--effects", "demo"]
        first = subprocess.Popen(cmd, env={**env, "DEMO_HANG": "1"}, cwd=ROOT)
        client = Client(engine.url)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    client.start("demo:counter", run="c1")
                    break
                except Exception:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.2)
            while not (counts / "c1.hanging").exists():
                assert time.monotonic() < deadline, "the step did not start"
                time.sleep(0.1)
            first.kill()
            first.wait()
            second = subprocess.Popen(cmd, env=env, cwd=ROOT)
            try:
                row = client.wait("c1", timeout=120)
                assert row["status"] == "done" and row["result"] == 1
                assert (counts / "c1").read_text() == "1"  # the effect ran once
            finally:
                second.terminate()
                second.wait()
        finally:
            if first.poll() is None:
                first.kill()
            client.close()


@needs_engine
async def test_a_run_waits_for_its_effect_worker(tmp_path):
    from entelia import Worker
    from entelia.effect import definition_of

    async with runtime(tmp_path, agents=[demo.Add], effects=[]) as rt:
        await rt.client.publish(definition_of(demo.add).definition())
        run = await rt.start("demo:add", {"a": 2, "b": 5})
        await asyncio.sleep(0.5)
        assert (await rt.client.run(run))["status"] == "running"
        async with Worker(rt.url, effects=[demo.add], poll_wait=2):
            assert await rt.result(run) == 7


def _worker(url: str, *args: str, env: dict[str, str]) -> subprocess.Popen:
    cmd = [sys.executable, "-m", "entelia", "--url", url, "worker", "--path", str(ROOT), *args]
    return subprocess.Popen(cmd, env={**os.environ, **env}, cwd=ROOT)


@needs_engine
def test_the_runtime_manager_runs_and_restarts_processes(tmp_path):
    import json

    import httpx

    from entelia.engine import free_port

    port, api = free_port(), free_port()
    (tmp_path / "runtime.yaml").write_text(json.dumps({
        "engine": {"data_dir": "data", "port": port, "binary": str(__import__("entelia.engine", fromlist=["find"]).find())},
        "api": {"port": api},
        "workers": [{"name": "all", "command": [sys.executable, "-m", "entelia", "--url", f"http://127.0.0.1:{port}",
                     "worker", "--path", str(ROOT), "--agents", "demo:Add", "--effects", "demo:add"]}],
    }))  # fmt: skip
    manager = subprocess.Popen([sys.executable, "-m", "entelia", "runtime", "--config", "runtime.yaml"],
                               cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # fmt: skip
    try:
        client = Client(f"http://127.0.0.1:{port}")

        def ready():
            try:
                caps = client.capabilities()
                return caps["capabilities"]["process_management"] and len(client.workers()["items"]) == 1
            except Exception:
                return False

        deadline = time.monotonic() + 60
        while not ready():
            assert time.monotonic() < deadline and manager.poll() is None
            time.sleep(0.2)
        processes = httpx.get(f"http://127.0.0.1:{api}/runtime/processes").json()
        assert {p["name"]: p["status"] for p in processes} == {"engine": "running", "all": "running"}
        run = client.start("demo:add", {"a": 20, "b": 22})["run"]
        assert client.wait(run, 30)["result"] == 42
        os.kill(next(p["pid"] for p in processes if p["name"] == "all"), 9)  # a worker that dies starts again
        deadline = time.monotonic() + 30
        while True:
            rows = httpx.get(f"http://127.0.0.1:{api}/runtime/processes").json()
            worker = next(p for p in rows if p["name"] == "all")
            if worker["restarts"] >= 1 and worker["status"] == "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.2)
        assert httpx.post(f"http://127.0.0.1:{api}/runtime/processes/all/stop").json()["status"] == "stopped"
    finally:
        manager.terminate()
        manager.wait(20)


@needs_engine
def test_the_cli_publishes_starts_signals_and_waits(tmp_path):
    import json

    def cli(*args: str) -> str:
        out = subprocess.run([sys.executable, "-m", "entelia", "--url", engine.url, *args],
                             capture_output=True, text=True, timeout=60, check=True, cwd=ROOT)  # fmt: skip
        return out.stdout

    with EngineProcess(tmp_path / "data") as engine:
        assert json.loads(cli("compile", "demo:Race"))[0]["ok"] is True
        worker = _worker(engine.url, "--agents", "demo:Add", "--effects", "demo:add", env={})
        try:
            client = Client(engine.url)
            deadline = time.monotonic() + 30
            while not client.workers()["items"]:
                assert time.monotonic() < deadline
                time.sleep(0.1)
            out = json.loads(cli("run", "demo:add", "--input", '{"a": 1, "b": 2}', "--wait"))
            assert out["status"] == "done" and out["result"] == 3
            assert "demo:add" in cli("agents")
        finally:
            worker.kill()
            worker.wait()


# ---- the definitions every SDK checks (sdk/fixtures/definitions.json) -----------------------


def test_definitions_are_the_shared_fixture():
    """The Python, TypeScript and Rust SDKs all check this file: the same definitions, the same bytes.
    (It was written from these classes; change it only with a change of the canonical definition.)"""
    import json

    from entelia.effect import definition_of
    from entelia.protocol import canonical

    fixtures = json.loads((ROOT.parent.parent / "fixtures" / "definitions.json").read_text())
    ours = {"demo:add": demo.Add, "demo:total": demo.Total, "demo:race": demo.Race, "math:add": definition_of(demo.add)}
    assert sorted(ours) == sorted(fixtures)
    for name, d in ours.items():
        want = fixtures[name]
        assert canonical(d.definition()).decode() == want["canonical"], name
        assert canonical(want["definition"]).decode() == want["canonical"], name
        assert d.digest() == want["digest"], name


def test_canonical_json_is_the_shared_fixture():
    """sdk/fixtures/canonical.json: numbers as ECMAScript writes them, keys by UTF-16 code units."""
    import json

    from entelia.protocol import canonical

    fixture = json.loads((ROOT.parent.parent / "fixtures" / "canonical.json").read_text())
    for case in fixture["cases"]:
        assert canonical(json.loads(case["json"])).decode() == case["canonical"], case["json"]


def test_ids_select_across_labels_and_results_are_promise_views():
    ps = {
        "r/1.1": {"kind": "effect", "status": "ok", "label": "a", "value": {"inline": 1}, "rs": 2, "joined": 3},
        "r/1.2": {"kind": "effect", "status": "fail", "label": "a", "error": {"class": "x"}, "rs": 3, "joined": 3},
        "r/2.1": {"kind": "timer", "status": "ok", "label": "b", "rs": 4, "joined": None},
    }
    task = _task("s", ps)
    task["snapshot"]["events"] = [{"kind": "resolved", "promise": "r/2.1", "status": "ok", "seq": 4}]
    ctx = Context(task)
    both = ctx.promises(ids=["r/1.2", "r/2.1"])
    assert both.selection().wire() == {"label": None, "kind": None, "joined": "any", "ids": ["r/1.2", "r/2.1"]}
    assert ctx.evaluate(demo.All(both)) == (True, ["r/2.1"])  # r/1.2 was joined before
    with pytest.raises(ValueError):
        ctx.promises().selection()  # neither a label nor ids
    rs = ctx.results("a")
    assert [r.value for r in rs if r.ok] == [1] and [r.error for r in rs if not r.ok] == [{"class": "x"}]
    assert ctx.events == [{"kind": "resolved", "promise": "r/2.1", "status": "ok", "seq": 4}]


def test_an_id_the_run_cannot_see_is_an_error_not_left_out():
    from entelia.context import TransitionError

    ps = {"r/1.1": {"kind": "effect", "status": "ok", "label": "a", "rs": 1, "joined": None}}
    ctx = Context(_task("s", ps))
    for ids, label in ((["r/1.1", "r/9.9"], None), (["r/1.1"], "b")):
        with pytest.raises(TransitionError):
            ctx.promises(label, ids=ids)
    assert ctx.promises(ids=["r/1.1"]).ids == ["r/1.1"]
