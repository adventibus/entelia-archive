"""The Compose stack (deploy/compose): the survey runs on it end to end.

What must hold
  * `docker compose up --wait` brings up the API, a worker, the console, PostgreSQL and S3, with
    the bucket made before any entelia process starts;
  * the API and the console refuse a request without the token;
  * the survey's crashing child kills the container that ran it; Docker starts it again
    (`restart: unless-stopped`) and the job completes, the person answering in the console;
  * the console shows the tree, the S3 files and the events; `down -v` leaves nothing behind;
  * the same holds with `compose.workers.yaml` over it: the engine runs no agent code, protocol
    workers serve the survey, and the crash takes down (and Docker restarts) a worker;
  * and with `compose.rust.yaml` over both: the Rust engine (image `entelia-engine:local`) is the
    API on the same PostgreSQL and S3, and the Python console reads the same store.
Needs Docker and the images `entelia:local` (`docker build -f deploy/docker/Dockerfile -t
entelia:local .`), `postgres:16-alpine` and `chrislusf/seaweedfs:4.55`; skipped without.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from survey_checks import ROOT, free_port, run_the_survey

COMPOSE = ROOT / "deploy" / "compose" / "compose.yaml"
IMAGES = ["entelia:local", "postgres:16-alpine", "chrislusf/seaweedfs:4.55"]


@pytest.fixture(params=["engine", "workers", "rust"])
def stack(request):
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    for image in IMAGES:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            pytest.skip(f"{image} is not available locally")
    token = uuid.uuid4().hex
    ports = {"ENTELIA_PORT": str(free_port()), "ENTELIA_CONSOLE_PORT": str(free_port())}
    env = {**os.environ, "ENTELIA_TOKEN": token, "ENTELIA_IMAGE": "entelia:local",
           "ENTELIA_ENGINE_IMAGE": "entelia-engine:local", **ports}  # fmt: skip
    files = ["-f", str(COMPOSE)]
    if request.param in ("workers", "rust"):  # agent code in protocol workers, outside the engine
        files += ["-f", str(COMPOSE.with_name("compose.workers.yaml"))]
    if request.param == "rust":  # the Rust engine as the API
        if subprocess.run(["docker", "image", "inspect", "entelia-engine:local"],
                          capture_output=True).returncode:  # fmt: skip
            pytest.skip("entelia-engine:local is not built (deploy/docker/Dockerfile.engine)")
        files += ["-f", str(COMPOSE.with_name("compose.rust.yaml"))]
    compose = ["docker", "compose", *files, "-p", f"entelia-test-{token[:8]}"]
    up = subprocess.run([*compose, "up", "-d", "--wait"], env=env, capture_output=True, text=True)
    try:
        assert up.returncode == 0, up.stderr[-3000:]
        yield token, ports, compose, env, request.param
    finally:
        subprocess.run([*compose, "down", "-v", "--remove-orphans"], env=env, capture_output=True)


@pytest.mark.timeout(900)
def test_the_survey_runs_on_the_compose_stack(stack) -> None:
    token, ports, compose, env, layout = stack
    headers = {"Authorization": f"Bearer {token}"}
    api_url = f"http://127.0.0.1:{ports['ENTELIA_PORT']}"
    console_url = f"http://127.0.0.1:{ports['ENTELIA_CONSOLE_PORT']}"
    assert httpx.get(f"{api_url}/agents").status_code == 401
    assert httpx.get(f"{console_url}/api/runs").status_code == 401
    with (
        httpx.Client(base_url=api_url, headers=headers, timeout=30) as api,
        httpx.Client(base_url=console_url, headers=headers, timeout=30) as console,
    ):
        run_the_survey(api, console, "survey-compose")
    ids = subprocess.run(
        [
            *compose,
            "ps",
            "--all",
            "-q",
            *(["agent-worker"] if layout in ("workers", "rust") else ["api", "workers"]),
        ],
        env=env,
        capture_output=True,
        text=True,
    ).stdout.split()
    counts = subprocess.run(
        ["docker", "inspect", "--format", "{{.RestartCount}}", *ids], capture_output=True, text=True
    ).stdout.split()
    assert sorted(int(c) for c in counts) == [0, 1]  # the crash took one container down, once
