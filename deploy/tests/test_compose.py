"""The Compose stack (deploy/compose): engine, PostgreSQL, SeaweedFS and a Python worker.

What must hold: `up --wait` brings it up (the bucket made before the engine starts); the engine
refuses a request without the token; the quickstart runs to the end, answered through the API;
the engine restarted keeps the run; `down -v` leaves nothing behind.
Needs Docker and the images `entelia-engine:local`, `entelia:local` (deploy/docker),
`postgres:16-alpine` and `chrislusf/seaweedfs:4.55`; skipped without.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid

import httpx
import pytest

from entelia import Client

from .quickstart_checks import ROOT, free_port, run_the_quickstart, until

COMPOSE = ROOT / "deploy" / "compose" / "compose.yaml"
IMAGES = ["entelia-engine:local", "entelia:local", "postgres:16-alpine", "chrislusf/seaweedfs:4.55"]


@pytest.fixture
def stack():
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    for image in IMAGES:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            pytest.skip(f"{image} is not available locally")
    project = f"entelia-test-{uuid.uuid4().hex[:6]}"
    port = free_port()
    token = uuid.uuid4().hex
    env = {**os.environ, "ENTELIA_TOKEN": token, "ENTELIA_PORT": str(port),
           "ENTELIA_ENGINE_IMAGE": "entelia-engine:local", "ENTELIA_IMAGE": "entelia:local"}  # fmt: skip
    compose = ["docker", "compose", "-p", project, "-f", str(COMPOSE)]
    up = subprocess.run(
        [*compose, "up", "-d", "--wait"], env=env, capture_output=True, text=True, timeout=600
    )
    try:
        assert up.returncode == 0, up.stderr[-3000:]
        yield compose, env, f"http://127.0.0.1:{port}", token
    finally:
        logs = subprocess.run(
            [*compose, "logs", "--no-color", "--tail", "50"],
            env=env,
            capture_output=True,
            text=True,
        )
        print(logs.stdout[-5000:])
        subprocess.run([*compose, "down", "-v"], env=env, capture_output=True, timeout=300)
        left = subprocess.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}", "-q"],
                              capture_output=True, text=True)  # fmt: skip
        assert left.stdout.strip() == ""


@pytest.mark.timeout(900)
def test_the_quickstart_runs_on_compose(stack):
    compose, env, url, token = stack
    assert httpx.get(f"{url}/api/runs").status_code == 401
    client = Client(url, token=token)
    caps = client.capabilities()
    assert caps["store"] == "postgres" and caps["workspace"]["provider"] == "s3"
    run_the_quickstart(client, "compose-1")
    restarted = subprocess.run(
        [*compose, "restart", "engine"], env=env, capture_output=True, text=True, timeout=120
    )
    assert restarted.returncode == 0, restarted.stderr
    until(lambda: client.health())
    assert client.run("compose-1")["result"] == {"total": 100}
