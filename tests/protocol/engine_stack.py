"""What the protocol tests use: an engine and workers as processes (`entelia serve`,
`entelia worker`), and the survey's question answered through the API."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "examples" / "survey" / "worker.yaml"
ENGINES = ["python", "rust"]


def rust_engine() -> Path | None:
    """The Rust engine binary: `ENTELIA_ENGINE_BIN`, else a cargo build in this checkout."""
    given = os.environ.get("ENTELIA_ENGINE_BIN")
    for found in ([Path(given)] if given else []) + [
        ROOT / "target" / "release" / "entelia-engine",
        ROOT / "target" / "debug" / "entelia-engine",
    ]:
        if found.is_file():
            return found
    return None


def engine_kind(request) -> str:
    """The engine a test runs against; the Rust one is skipped when it is not built."""
    kind = str(request.param)
    if kind == "rust" and rust_engine() is None:
        import pytest

        pytest.skip("the Rust engine is not built (cargo build -p entelia-engine)")
    return kind


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def env() -> dict[str, str]:
    found = {k: v for k, v in os.environ.items() if k != "ENTELIA_TOKEN"}
    return {**found, "PYTHONPATH": str(ROOT), "ENTELIA_HEARTBEAT": "0.4"}


def until(check, timeout: float = 60, every: float = 0.1):
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = check()
        except httpx.HTTPError:
            found = None
        if found:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        time.sleep(every)


class Stack:
    def __init__(self, tmp_path: Path, engine: str = "python", token: str | None = None) -> None:
        self.kind = engine
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.config = tmp_path / "engine.yaml"
        self.config.write_text(json.dumps({
            "store": {"provider": "sqlite", "path": str(tmp_path / "engine.db")},
            "workspace": {"provider": "local", "root": str(tmp_path / "workspaces")},
            "runtime": {"lease_ttl": 2, "beat": 0.2, "scan_every": 0.05},
        }))  # fmt: skip
        self.engine: subprocess.Popen | None = None
        self.workers: list[subprocess.Popen] = []

    def start_engine(self) -> None:
        command = (
            [str(rust_engine()), "serve"]
            if self.kind == "rust"
            else [sys.executable, "-m", "entelia", "serve"]
        )
        self.engine = subprocess.Popen(
            [*command, "--config", str(self.config), "--port", str(self.port),
             *(["--token", self.token] if self.token else [])], env=env(),
        )  # fmt: skip
        until(lambda: httpx.get(f"{self.url}/health", timeout=1).is_success)

    def start_worker(self, name: str) -> subprocess.Popen:
        worker = subprocess.Popen(
            [sys.executable, "-m", "entelia", "worker", "--config", str(WORKER), "--url",
             self.url, "--worker-id", name], env=env(),
        )  # fmt: skip
        self.workers.append(worker)
        return worker

    def registry(self) -> dict:
        return httpx.get(f"{self.url}/v1/registry", timeout=5).json()

    def stop(self) -> None:
        for process in [*self.workers, self.engine]:
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in [*self.workers, self.engine]:
            if process is not None:
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()


def answer_and_finish(stack: Stack, root: str) -> dict:
    def question():
        found = [q for q in httpx.get(f"{stack.url}/questions").json() if q["agent"] == root]
        return found[0] if found else None

    asked = until(question, timeout=90)
    sent = httpx.post(f"{stack.url}/questions/{asked['question_id']}/answer",
                      json={"answer": "approve"})  # fmt: skip
    assert sent.status_code < 300, sent.text
    until(lambda: httpx.get(f"{stack.url}/agents/{root}").json()["view"] == "succeeded", 90)
    return httpx.get(f"{stack.url}/agents/{root}/artifacts/survey_report").json()
