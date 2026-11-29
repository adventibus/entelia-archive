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
    """The Rust engine binary: `ENTELIA_ENGINE_BIN`, else the newest cargo build here."""
    given = os.environ.get("ENTELIA_ENGINE_BIN")
    if given:
        return Path(given) if Path(given).is_file() else None
    built = [p for p in (ROOT / "target" / k / "entelia-engine" for k in ("release", "debug"))
             if p.is_file()]  # fmt: skip
    return max(built, key=lambda p: p.stat().st_mtime) if built else None


def rust_providers() -> str:
    """What the built Rust engine links (`entelia-engine providers`)."""
    found = rust_engine()
    if found is None:
        return ""
    listed = subprocess.run([str(found), "providers"], capture_output=True, text=True)
    return listed.stdout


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
    def __init__(
        self,
        tmp_path: Path,
        engine: str = "python",
        token: str | None = None,
        store: dict | None = None,
        workspace: dict | None = None,
        plugins: list[str] | None = None,
    ) -> None:
        self.kind = engine
        self.token = token
        if (
            engine == "rust"
        ):  # a standalone build has no postgres or s3: build with --features server
            linked = rust_providers()
            for section in (store, workspace):
                if section and section["provider"] not in linked:
                    import pytest

                    pytest.skip(f"this Rust engine has no {section['provider']} ({linked.strip()})")
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.config = tmp_path / "engine.yaml"
        self.config.write_text(json.dumps({
            "store": store or {"provider": "sqlite", "path": str(tmp_path / "engine.db")},
            "workspace": workspace or {"provider": "local", "root": str(tmp_path / "workspaces")},
            "runtime": {"lease_ttl": 2, "beat": 0.2, "scan_every": 0.05},
            **({"plugins": plugins} if plugins else {}),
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
