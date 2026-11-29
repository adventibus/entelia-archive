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


def test_a_survey_runs_across_three_languages(tmp_path, rust_worker):
    markers = tmp_path / "markers"
    markers.mkdir()
    with EngineProcess(tmp_path / "data", env={"ENTELIA_HEARTBEAT": "0.3"}) as engine:
        url = engine.url
        ts = start([NODE, "examples/survey/ts/inspect.ts", "--url", url], tmp_path / "ts.log")
        rs = start(
            [str(rust_worker), "--url", url, "--crash-marker", str(markers)], tmp_path / "rs.log"
        )
        py = start(
            [sys.executable, "examples/survey/python/survey.py", "--url", url], tmp_path / "py.log"
        )
        restarted = None
        try:
            client = Client(url)
            deadline = time.monotonic() + 60
            while len(client.workers()) < 3:
                assert time.monotonic() < deadline, (tmp_path / "rs.log").read_text(
                    errors="replace"
                )
                time.sleep(0.2)
            languages = sorted(w["language"] for w in client.workers())
            assert languages == ["python", "rust", "typescript"]
            sites = ["north", "harbor", "ridge", "delta"]
            client.start("survey:run", {"sites": sites, "crash": ["harbor"]}, run="s1")
            # harbor goes to the Rust inspector, whose first attempt ends its process mid-state
            deadline = time.monotonic() + 60
            while rs.poll() is None:
                assert time.monotonic() < deadline, "the Rust worker did not crash"
                time.sleep(0.1)
            assert rs.returncode == 17
            restarted = start(
                [str(rust_worker), "--url", url, "--crash-marker", str(markers)],
                tmp_path / "rs2.log",
            )
            try:
                row = client.wait("s1", 90)
            except TimeoutError:
                tree = [
                    (r["id"], r["view"], r["state"], r["reasons"], r["error"])
                    for r in client.run("s1")["tree"]
                ]
                logs = {
                    n: (tmp_path / f"{n}.log").read_text(errors="replace")[-1500:]
                    for n in ("ts", "rs", "rs2", "py")
                    if (tmp_path / f"{n}.log").exists()
                }
                raise AssertionError(
                    f"{tree}\n{[(i['agent'], i['effect'], i['status'], i['worker'][:6], i['agent_session'][:6], i['error']) for i in client.invocations('s1')]}\n{[(w['worker_id'], w['session_id'][:6], w['running']) for w in client.workers()]}\n{logs}"
                ) from None
            assert client.questions("s1"), [
                (r["id"], r["view"], r["reasons"], r["error"]) for r in row["tree"]
            ]
            [question] = client.questions("s1")
            assert question["question"].startswith("Approve the survey?")
            client.answer(question["question_id"], True)
            row = client.wait("s1", 60, stop_on=("fault",))
            assert row["status"] == "succeeded", row
            findings = row["result"]["findings"]
            assert [f["site"] for f in findings] == sorted(sites)
            assert {f["by"] for f in findings} == {"typescript", "rust"}
            assert all(f["grade"] in ("good", "fair", "poor") for f in findings)
            files = client.files(row["workspace"])
            assert sorted(files) == sorted(f"sites/{s}.json" for s in sites)
            measured = [i for i in client.invocations("s1") if i["effect"] == "survey:measure"]
            assert len({i["agent"] for i in measured}) == len(sites)
        finally:
            for p in (ts, rs, py, restarted):
                if p is not None and p.poll() is None:
                    p.terminate()
                    p.wait(10)
