"""The standalone engine: one binary, no configuration, no services (plan v2.4).

What must hold
  * `entelia-engine serve --data-dir DIR` with no configuration keeps its state in SQLite and
    its workspaces in a folder, both under DIR, and runs the survey with a worker;
  * a section a configuration does give chooses another provider by name, and a name this
    binary does not have is refused at start with the providers it has.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import WORKER, answer_and_finish, env, free_port, rust_engine, until

pytestmark = pytest.mark.skipif(rust_engine() is None, reason="the Rust engine is not built")


class Standalone:
    def __init__(self, data: Path) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.processes = [subprocess.Popen(
            [str(rust_engine()), "serve", "--data-dir", str(data), "--port", str(self.port)],
            env=env(),
        )]  # fmt: skip
        until(lambda: httpx.get(f"{self.url}/health", timeout=1).is_success)
        self.processes.append(subprocess.Popen(
            [sys.executable, "-m", "entelia", "worker", "--config", str(WORKER), "--url",
             self.url, "--worker-id", "a"], env=env(),
        ))  # fmt: skip

    def stop(self) -> None:
        for p in reversed(self.processes):  # the worker first: its long poll holds the engine
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.mark.timeout(120)
def test_no_configuration_means_sqlite_and_a_folder(tmp_path) -> None:
    data = tmp_path / "data"
    stack = Standalone(data)
    try:
        until(lambda: httpx.get(f"{stack.url}/v1/registry").json()["workers"])
        made = httpx.post(f"{stack.url}/agents", json={
            "agent": "survey", "root": "solo", "input": {"sites": ["north", "ridge"]},
        })  # fmt: skip
        assert made.status_code < 300, made.text
        report = answer_and_finish(stack, "solo")
        assert report["payload"]["status"] == "approved"
    finally:
        stack.stop()
    assert (data / "engine.db").is_file()
    assert (data / "workspaces" / "solo" / "shared" / "report.md").is_file()


def test_an_unknown_provider_is_refused_with_the_ones_there_are(tmp_path) -> None:
    config = tmp_path / "engine.yaml"
    config.write_text(json.dumps({"store": {"provider": "cassandra"}}))
    started = subprocess.run(
        [str(rust_engine()), "serve", "--config", str(config), "--port", str(free_port())],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert started.returncode == 2
    assert "cassandra" in started.stderr and "sqlite" in started.stderr
