"""The Python SDK on a real engine: agents and effects in this process, in worker processes,
over HTTP and IPC, and the standalone Runtime Manager."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from entelia import Client, Worker
from entelia.engine import EngineProcess
from entelia.testing import engine_available, runtime

from . import demo

pytestmark = pytest.mark.skipif(not engine_available(), reason="build the engine first")
ROOT = Path(__file__).resolve().parents[2]
EVERYTHING = dict(
    agents=[demo.Add, demo.Total, demo.Writer, demo.Careful, demo.Keys],
    effects=[demo.add, demo.note, demo.fail, demo.key],
)


async def test_spawn_join_artifacts_and_a_question(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:total", run="t1")
        row = await rt.wait(run)
        [question] = await rt.questions(run)
        assert question["question"] == "Multiply by?" and row["view"] == "suspended"
        await rt.answer(question["question_id"], 10)
        assert await rt.result(run) == {"total": 100}
        tree = (await rt.client.run(run))["tree"]
        assert sorted(r["status"] for r in tree) == ["succeeded"] * 3
        kinds = sorted(a["kind"] for a in await rt.client.artifacts(run))
        assert kinds == ["sum", "sum"]


async def test_an_effect_writes_in_the_runs_workspace(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:writer", {"text": "hello"})
        assert await rt.result(run) == "notes/a.txt"
        workspace = (await rt.client.run(run))["workspace"]
        assert "hello" in await rt.client.file(workspace, "notes/a.txt")


async def test_an_effect_error_reaches_the_agent_with_its_class(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        run = await rt.start("demo:careful")
        assert await rt.result(run) == {"kind": "rejected", "message": "no stock"}
        [inv] = await rt.client.invocations(run)
        assert inv["status"] == "failed"


async def test_keys_name_requests(tmp_path):
    async with runtime(tmp_path, **EVERYTHING) as rt:
        first, named = await rt.result(await rt.start("demo:keys"))
        assert named == "order-7" and "demo:key#1" in first


async def test_effects_over_ipc_from_another_worker(tmp_path):
    with EngineProcess(tmp_path / "data") as engine:
        effects = Worker(engine.url, effects=[demo.add], ipc=True)
        agents = Worker(engine.url, agents=[demo.Add])
        async with effects, agents:
            assert effects._connectivity["kind"] == "ipc"
            client = Client(engine.url)
            run = client.start("demo:add", {"a": 2, "b": 5})["run"]
            row = await asyncio.to_thread(client.wait, run, 30)
            assert row["result"] == 7
            assert len(client.workers()) == 2


async def test_an_unrunnable_run_starts_when_its_effect_arrives(tmp_path):
    with EngineProcess(tmp_path / "data") as engine:
        client = Client(engine.url)
        async with Worker(engine.url, agents=[demo.Add]):
            started = client.start("demo:add", {"a": 1, "b": 1})
            assert started["runnable"] is False
            assert client.run(started["run"])["view"] == "unrunnable"
            async with Worker(engine.url, effects=[demo.add]):
                row = await asyncio.to_thread(client.wait, started["run"], 30)
                assert row["result"] == 2


def _worker(url: str, *args: str, env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "entelia", "--url", url, "worker", *args],
        cwd=ROOT, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )  # fmt: skip


def test_a_killed_worker_s_step_reruns_and_reuses_the_recorded_effect(tmp_path):
    counts = tmp_path / "counts"
    counts.mkdir()
    env = {"DEMO_COUNTS": str(counts)}
    with EngineProcess(tmp_path / "data", env={"ENTELIA_HEARTBEAT": "0.3"}) as engine:
        effects = _worker(engine.url, "--effects", "tests.sdk.demo:count", env=env)
        hanging = _worker(
            engine.url, "--agents", "tests.sdk.demo:Counter", env={**env, "DEMO_HANG": "1"}
        )
        try:
            client = Client(engine.url)
            deadline = time.monotonic() + 30
            while len(client.workers()) < 2 and time.monotonic() < deadline:
                time.sleep(0.1)
            run = client.start("demo:counter", run="c1")["run"]
            deadline = time.monotonic() + 30
            while not (counts / "c1.hanging").exists():
                assert time.monotonic() < deadline, (
                    hanging.stdout.read1().decode() if hanging.stdout else ""
                )
                time.sleep(0.1)
            hanging.kill()
            hanging.wait()
            healthy = _worker(engine.url, "--agents", "tests.sdk.demo:Counter", env=env)
            try:
                row = client.wait(run, 60)
                assert row["status"] == "succeeded" and row["result"] == 1
                assert (counts / "c1").read_text() == "1"  # the effect ran once
            finally:
                healthy.kill()
        finally:
            effects.kill()
            hanging.kill()


def test_the_runtime_manager_runs_and_restarts_processes(tmp_path):
    port = __import__("entelia.engine", fromlist=["free_port"]).free_port()
    api = __import__("entelia.engine", fromlist=["free_port"]).free_port()
    (tmp_path / "runtime.yaml").write_text(json.dumps({
        "engine": {"data_dir": "data", "port": port, "binary": os.environ["ENTELIA_ENGINE_BIN"]},
        "api": {"port": api},
        "workers": [{"name": "all", "command": [sys.executable, "-m", "entelia", "--url", f"http://127.0.0.1:{port}",
                     "worker", "--path", str(ROOT), "--agents", "tests.sdk.demo:Add", "--effects", "tests.sdk.demo:add"]}],
    }))  # fmt: skip
    manager = subprocess.Popen([sys.executable, "-m", "entelia", "runtime", "--config", "runtime.yaml"],
                               cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # fmt: skip
    try:
        client = Client(f"http://127.0.0.1:{port}")

        def ready():
            try:
                return (
                    client.capabilities()["capabilities"]["process_management"]
                    and len(client.workers()) == 1
                )
            except Exception:
                return False

        deadline = time.monotonic() + 60
        while not ready():
            assert time.monotonic() < deadline and manager.poll() is None
            time.sleep(0.2)
        processes = httpx.get(f"http://127.0.0.1:{api}/runtime/processes").json()
        assert {p["name"]: p["status"] for p in processes} == {
            "engine": "running",
            "all": "running",
        }
        run = client.start("demo:add", {"a": 20, "b": 22})["run"]
        assert client.wait(run, 30)["result"] == 42
        # a worker that dies is started again
        os.kill(next(p["pid"] for p in processes if p["name"] == "all"), 9)
        deadline = time.monotonic() + 30
        while True:
            rows = httpx.get(f"http://127.0.0.1:{api}/runtime/processes").json()
            worker = next(p for p in rows if p["name"] == "all")
            if worker["restarts"] >= 1 and worker["status"] == "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.2)
        stopped = httpx.post(f"http://127.0.0.1:{api}/runtime/processes/all/stop").json()
        assert stopped["status"] == "stopped"
        assert httpx.get(f"http://127.0.0.1:{api}/runtime/processes/all/logs").json()["lines"]
    finally:
        manager.terminate()
        manager.wait(20)


def test_the_cli_starts_and_waits(tmp_path):
    with EngineProcess(tmp_path / "data") as engine:
        worker = _worker(
            engine.url, "--agents", "tests.sdk.demo:Add", "--effects", "tests.sdk.demo:add", env={}
        )
        try:
            client = Client(engine.url)
            deadline = time.monotonic() + 30
            while not client.workers():
                assert time.monotonic() < deadline
                time.sleep(0.1)
            out = subprocess.run(
                [sys.executable, "-m", "entelia", "--url", engine.url, "run", "demo:add", "--input", '{"a": 1, "b": 2}', "--wait"],
                capture_output=True, text=True, timeout=60, check=True,
            )  # fmt: skip
            assert json.loads(out.stdout)["result"] == 3
            listed = subprocess.run([sys.executable, "-m", "entelia", "--url", engine.url, "agents"],
                                    capture_output=True, text=True, check=True)  # fmt: skip
            assert "demo:add" in listed.stdout
        finally:
            worker.kill()
