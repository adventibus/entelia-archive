"""One run across Python, TypeScript and Rust workers (examples/survey), on one engine; a Rust
worker killed in the middle of a state hands its step to a restarted one."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from entelia import Client
from entelia.engine import EngineProcess
from entelia.testing import engine_available

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
CARGO = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
pytestmark = pytest.mark.skipif(not engine_available() or not NODE or not Path(CARGO).exists(),
                                reason="needs the engine, node and cargo")  # fmt: skip


@pytest.fixture(scope="module")
def rust_worker() -> Path:
    subprocess.run(
        [CARGO, "build", "-q", "-p", "survey-inspect"], cwd=ROOT, check=True, timeout=600
    )
    return ROOT / "target" / "debug" / "survey-inspect"


def start(command: list[str], log: Path) -> subprocess.Popen:
    return subprocess.Popen(command, cwd=ROOT, stdout=log.open("ab"), stderr=subprocess.STDOUT)


def _files(engine_dir: Path, workspace: str) -> list[str]:
    root = next(engine_dir.rglob(f"{workspace}/files"))
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_a_survey_runs_across_three_languages(tmp_path, rust_worker):
    markers = tmp_path / "markers"
    markers.mkdir()
    env = {"ENTELIA_BEAT_TTL": "3", "ENTELIA_STEP_TTL": "5", "ENTELIA_INVOCATION_TTL": "6"}
    with EngineProcess(tmp_path / "data", env=env) as engine:
        url = engine.url
        ts = start([NODE, "examples/survey/ts/inspect.ts", "--url", url], tmp_path / "ts.log")
        rs = start([str(rust_worker), "--url", url, "--crash-marker", str(markers)], tmp_path / "rs.log")
        py = start([sys.executable, "examples/survey/python/survey.py", "--url", url], tmp_path / "py.log")
        restarted = None
        try:
            client = Client(url)

            def logs() -> dict[str, str]:
                return {n: (tmp_path / f"{n}.log").read_text(errors="replace")[-1500:]
                        for n in ("ts", "rs", "rs2", "py") if (tmp_path / f"{n}.log").exists()}  # fmt: skip

            deadline = time.monotonic() + 60
            while len(client.workers()["items"]) < 3:
                assert time.monotonic() < deadline, logs()
                time.sleep(0.2)
            assert sorted(w["language"] for w in client.workers()["items"]) == ["python", "rust", "typescript"]
            sites = ["north", "harbor", "ridge", "delta"]
            client.start("survey:run", {"sites": sites, "crash": ["harbor"]}, run="s1")
            # harbor goes to the Rust inspector, whose first attempt ends its process mid-state
            deadline = time.monotonic() + 60
            while rs.poll() is None:
                assert time.monotonic() < deadline, "the Rust worker did not crash"
                time.sleep(0.1)
            assert rs.returncode == 17
            restarted = start([str(rust_worker), "--url", url, "--crash-marker", str(markers)], tmp_path / "rs2.log")
            try:
                row = client.wait("s1", 90)
            except TimeoutError:
                raise AssertionError(f"{client.run('s1')}\n{logs()}") from None
            assert row["status"] == "attention", (row, logs())
            [task] = client.tasks()["items"]
            assert task["question"].startswith("Approve the survey?")
            client.answer("s1", task["id"], True)
            row = client.wait("s1", 60)
            assert row["status"] == "done", row
            findings = row["result"]["findings"]
            assert row["result"]["approved"] is True
            assert [f["site"] for f in findings] == sorted(sites)
            assert {f["by"] for f in findings} == {"typescript", "rust"}
            assert all(f["grade"] in ("good", "fair", "poor") for f in findings)
            detail = client.run("s1")
            assert _files(tmp_path / "data", detail["workspace"]) == sorted(f"sites/{s}.json" for s in sites)
            measured = [i for i in client.invocations(run="s1")["items"] if i["effect"] == "survey:measure"]
            assert len({i["agent"] for i in measured}) == len(sites)
            harbor = next(a for a in detail["agents"] if a["input"] and a["input"].get("site") == "harbor")
            steps = [e for e in client.steps("s1", limit=1000)["items"]
                     if e["kind"] == "step.committed" and e["detail"]["agent"] == harbor["id"]]  # fmt: skip
            assert [e["detail"]["from"] for e in steps] == ["inspect", "record", "report"]  # each state committed once
        finally:
            for p in (ts, rs, py, restarted):
                if p is not None and p.poll() is None:
                    p.terminate()
                    p.wait(10)
