"""The survey sample in every deployment mode, on real adapters, checked through the console.

    local-fs    executors in the local process (`entelia run`/`resume`); SQLite; local folder
    local-s3    executors in the local process; SQLite; workspaces on S3 (SeaweedFS)
    server-fs   executors in one server (`entelia serve`, bearer token); SQLite; local folder
    server-s3   executors in two servers on one PostgreSQL store; workspaces on S3

What must hold, in every mode
  * a child that kills its process in the middle of its state does not lose the job: locally the
    next process resumes it; one server is started again; of two servers, the one left takes
    the job over once the dead one's lease runs out, with nobody starting anything;
  * the root asks a person, and the answer is given through the console, a separate process on
    the same store and workspaces;
  * the console shows the run succeeded with its whole tree, lists its workspace files and
    serves them (from S3 in the S3 modes), streams its events from the durable log, and serves
    its page;
  * the report is the same in every mode (the measurements are deterministic).
The S3 modes need Docker and `chrislusf/seaweedfs:4.55`; server-s3 also `postgres:16-alpine`
(or `ENTELIA_PG_DSN`); they are skipped without.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SURVEY = ROOT / "examples" / "survey" / "entelia.yaml"
ENTELIA = [sys.executable, "-m", "entelia"]
SITES = ["north", "harbor", "ridge"]
INPUT = {"sites": SITES, "crash": "harbor"}
REPORT = (
    "# Survey report (approved)\n\n| site | score | grade |\n|---|---|---|\n"
    "| north | 86 | good |\n| harbor | 75 | good |\n| ridge | 25 | poor |\n"
)
CRASH_EXIT = 17
WAITING = 3
TOKEN = "survey-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def environment(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ENTELIA_TOKEN"}
    return {**env, "PYTHONPATH": str(ROOT), **extra}


@pytest.fixture(scope="module")
def s3_endpoint() -> Iterator[str]:
    from entelia.providers.workspace.s3.testing import seaweedfs

    with seaweedfs() as endpoint:
        yield endpoint


@pytest.fixture(scope="module")
def pg_dsn() -> Iterator[str]:
    from entelia.providers.store.postgres.testing import postgres

    with postgres() as dsn:
        yield dsn


@dataclass
class Mode:
    name: str
    config: Path
    servers: int  # 0: executors run in the local process
    processes: list[subprocess.Popen] = field(default_factory=list)


def write_config(path: Path, store: dict, workspace: dict, servers: int) -> Path:
    data = yaml.safe_load(SURVEY.read_text())
    data["store"], data["workspace"] = store, workspace
    # a short lease: the second server takes a dead one's work over within seconds
    data["runtime"] = {"lease_ttl": 2, "beat": 0.2, "scan_every": 0.05}
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture(params=["local-fs", "local-s3", "server-fs", "server-s3"])
def mode(request, tmp_path) -> Mode:
    name = request.param
    sqlite = {"provider": "sqlite", "path": str(tmp_path / "survey.db")}
    if name.endswith("-fs"):
        workspace = {"provider": "local", "root": str(tmp_path / "workspaces")}
    else:
        from entelia.providers.workspace.s3.testing import make_bucket

        endpoint = request.getfixturevalue("s3_endpoint")
        workspace = {"provider": "s3", "bucket": make_bucket(endpoint), "endpoint": endpoint}
    store = sqlite
    if name == "server-s3":
        dsn = request.getfixturevalue("pg_dsn")
        store = {"provider": "postgres", "dsn": dsn, "schema": f"s_{uuid.uuid4().hex[:10]}"}
    servers = {"server-fs": 1, "server-s3": 2}.get(name, 0)
    return Mode(name, write_config(tmp_path / "entelia.yaml", store, workspace, servers), servers)


def wait_http(url: str, *, token: str | None = None, timeout: float = 60) -> None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    deadline = time.monotonic() + timeout
    while True:
        try:
            if httpx.get(url, headers=headers, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"{url} did not answer")
        time.sleep(0.2)


def until(check, *, timeout: float = 90, every: float = 0.3):
    deadline = time.monotonic() + timeout
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        time.sleep(every)


def start_server(mode: Mode, port: int) -> subprocess.Popen:
    command = [*ENTELIA, "serve", "--config", str(mode.config), "--port", str(port)]
    server = subprocess.Popen(command, env=environment(ENTELIA_TOKEN=TOKEN))
    mode.processes.append(server)
    wait_http(f"http://127.0.0.1:{port}/health", token=TOKEN)
    return server


@contextlib.contextmanager
def console(mode: Mode) -> Iterator[httpx.Client]:
    """The console as its own process on the same store and workspaces, running no executors."""
    port = free_port()
    command = [sys.executable, "-m", "entelia.console", "--config", str(mode.config)]
    process = subprocess.Popen(
        [*command, "--executors", "0", "--port", str(port), "--title", f"survey {mode.name}"],
        env=environment(),
    )
    mode.processes.append(process)
    base = f"http://127.0.0.1:{port}"
    wait_http(f"{base}/api/health")
    with httpx.Client(base_url=base, timeout=30) as client:
        yield client


def open_question(page: httpx.Client, root: str) -> dict | None:
    run = page.get(f"/api/runs/{root}").json()
    found = [q for q in run.get("questions") or [] if q["name"] == "approve"]
    return found[0] if found else None


def answer_through_the_console(page: httpx.Client, root: str) -> None:
    question = until(lambda: open_question(page, root))
    assert "3 sites surveyed" in question["question"]
    sent = page.post("/api/answers", json={"question_id": question["question_id"],
                                           "answer": "approve"})  # fmt: skip
    assert sent.status_code < 300, sent.text


def entelia(mode: Mode, *args: str) -> int:
    return subprocess.run(
        [*ENTELIA, *args, "--config", str(mode.config)], env=environment(), capture_output=True
    ).returncode


def run_locally(mode: Mode, page: httpx.Client, root: str) -> None:
    spawned = entelia(mode, "run", "survey", "--root", root, "--input", json.dumps(INPUT))
    assert spawned == CRASH_EXIT  # the child killed the process that ran it
    assert entelia(mode, "resume", root) == WAITING  # the next process resumed it
    answer_through_the_console(page, root)
    assert entelia(mode, "resume", root) == 0


def run_on_servers(mode: Mode, page: httpx.Client, root: str) -> None:
    ports = [free_port() for _ in range(mode.servers)]
    servers = [start_server(mode, port) for port in ports]
    headers = {"Authorization": f"Bearer {TOKEN}"}
    api = httpx.Client(base_url=f"http://127.0.0.1:{ports[0]}", headers=headers, timeout=30)
    assert httpx.post(f"http://127.0.0.1:{ports[0]}/agents", json={}).status_code == 401
    made = api.post("/agents", json={"agent": "survey", "input": INPUT, "root": root})
    assert made.status_code < 300, made.text
    dead = until(lambda: [s for s in servers if s.poll() is not None], timeout=60)
    assert [s.returncode for s in dead] == [CRASH_EXIT]  # exactly one server died, mid-state
    alive = [p for p, s in zip(ports, servers, strict=True) if s.poll() is None]
    if not alive:  # the only server: an operator starts it again
        start_server(mode, ports[0])
        alive = [ports[0]]
    api = httpx.Client(base_url=f"http://127.0.0.1:{alive[0]}", headers=headers, timeout=30)
    answer_through_the_console(page, root)
    until(lambda: api.get(f"/agents/{root}").json()["view"] == "succeeded")
    assert api.get(f"/agents/{root}/artifacts/survey_report").json()["payload"]["status"] == (
        "approved"
    )


def check_the_console(page: httpx.Client, root: str, mode: Mode) -> None:
    listed = {r["id"]: r for r in page.get("/api/runs").json()}
    assert listed[root]["view"] == "succeeded"
    tree = page.get(f"/api/runs/{root}").json()
    agents = {a["id"]: a for a in tree["agents"]}
    assert set(agents) == {root, *(f"{root}/site{i}" for i in (1, 2, 3))}
    assert {a["view"] for a in agents.values()} == {"succeeded"}
    files = page.get(f"/api/runs/{root}/files", params={"prefix": "shared"}).json()
    paths = {f if isinstance(f, str) else f["path"] for f in files}
    assert {"shared/plan.md", "shared/report.md"} <= paths
    assert {f"shared/sites/{s}.json" for s in SITES} <= paths
    report = page.get(f"/api/runs/{root}/file", params={"path": "shared/report.md"}).json()
    assert report["text"] == REPORT
    events = []
    with page.stream("GET", f"/api/runs/{root}/events", params={"since": 0}) as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
            if len(events) >= 10:
                break
    assert {e["agent"] for e in events} & {root, f"{root}/site2"}
    assert '<script src="/static/app.js">' in page.get("/").text
    assert page.get("/static/app.js").status_code == 200
    assert page.get("/api/overview").json()["title"] == f"survey {mode.name}"


def test_the_survey_in_every_mode(mode: Mode) -> None:
    root = f"survey-{mode.name}"
    try:
        with console(mode) as page:
            if mode.servers:
                run_on_servers(mode, page, root)
            else:
                run_locally(mode, page, root)
            check_the_console(page, root, mode)
    finally:
        for process in mode.processes:
            if process.poll() is None:
                process.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(10)
            if process.poll() is None:
                process.kill()
