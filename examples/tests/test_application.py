"""An application given to the runtime by the configuration (`application:` in entelia.yaml).

What must hold
  * the application's conventions reach the runtime: its envelope on every artifact, its state
    in `ctx.state()`, its agents and services registered;
  * `entelia run` and the console build the same runtime from the same file;
  * an application setting a runtime option it may not set, an unknown key, or an entry that is
    not installed is a configuration error.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from entelia import Runtime
from entelia.runtime.config import ConfigError, runtime_from_config

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "examples" / "application" / "entelia.yaml"


def config(tmp_path: Path, **application) -> Path:
    data = yaml.safe_load(CONFIG.read_text())
    data["store"] = {"provider": "sqlite", "path": str(tmp_path / "app.db")}
    data["workspace"] = {"provider": "local", "root": str(tmp_path / "workspaces")}
    data["application"].update(application)
    path = tmp_path / "entelia.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


async def test_the_conventions_reach_the_runtime(tmp_path) -> None:
    runtime = Runtime.from_config(config(tmp_path))
    async with runtime:
        root = await runtime.spawn("app:intake", {"note": "hello"}, root_id="n1")
        rows = await runtime.run(root, timeout=30)
        assert rows[0]["view"] == "succeeded"
        report = await runtime.artifact(root, "intake_report")
        assert report["payload"] == {"note": "HELLO", "seen": {"done": ["stamp"]}}
        stamped = await runtime.artifact(root, "stamped", f"{root}/stamp")
        assert stamped["origin"] == "survey-office"


def test_the_cli_and_the_console_build_the_same_runtime(tmp_path) -> None:
    path = config(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("ENTELIA_TOKEN", None)
    ran = subprocess.run(
        [sys.executable, "-m", "entelia", "run", "app:intake", "--config", str(path), "--root",
         "n2", "--input", json.dumps({"note": "cli"})], env=env, capture_output=True, text=True,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    port = _free_port()
    console = subprocess.Popen(
        [sys.executable, "-m", "entelia.console", "--config", str(path), "--executors", "0",
         "--port", str(port)], env=env,
    )  # fmt: skip
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/api/health", timeout=1).is_success:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        registry = httpx.get(f"{base}/api/registry", timeout=10).json()
        found = {f["name"]: {a["id"] for a in f["agents"]} for f in registry["features"]}
        assert found["app"] == {"intake", "stamp"}  # grouped by feature prefix
        run = httpx.get(f"{base}/api/runs/n2", timeout=10).json()
        assert {a["view"] for a in run["agents"]} == {"succeeded"}
    finally:
        console.terminate()
        console.wait(10)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"settings": {"origin": "x", "colour": "red"}}, "unknown settings"),
        ({"entry": "no_such_package.app:Application"}, "application.entry"),
        ({"extra": 1}, "application"),
    ],
)
def test_bad_applications_are_refused(tmp_path, change, error) -> None:
    with pytest.raises(ConfigError, match=error):
        runtime_from_config(config(tmp_path, **change))


def test_an_application_may_set_only_its_conventions(tmp_path, monkeypatch) -> None:
    from examples.application import app

    monkeypatch.setattr(app.Application, "runtime_options", lambda self: {"executors": 9})
    with pytest.raises(ConfigError, match="it may set"):
        runtime_from_config(config(tmp_path))
