"""MCP servers registered through the API (`POST /v1/mcp`), on both engines (plan v2.4: the
engine reaches them through an effect provider kind it does not name).

What must hold
  * the engine connects, lists the tools as `<name>.<tool>` with the operator's policies, and
    lists the server in the registry; `check` sees it; an unreachable server is 502;
  * an agent running in a worker calls the server's tool and the engine executes it;
  * the registration survives a restart of the engine.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, ROOT, Stack, engine_kind, env, free_port, until

CALC = ROOT / "tests" / "effect-mcp"
WORKER = {
    "agents": {"adder": {"entry": "mcp_adder:Adder", "version": "1.0.0", "tools": ["calc.add"],
                         "writes": ["sum"]}},
}  # fmt: skip


@pytest.fixture(scope="module")
def calc_url():
    port = free_port()
    server = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {str(CALC)!r}); import uvicorn; "
         "from calc_server import server; "
         f"uvicorn.run(server.streamable_http_app(), host='127.0.0.1', port={port}, "
         "log_level='warning')"], env=env(),
    )  # fmt: skip
    url = f"http://127.0.0.1:{port}/mcp"
    until(lambda: httpx.post(url, json={}, timeout=1).status_code > 0, 30)
    yield url
    server.send_signal(signal.SIGTERM)
    server.wait(10)


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    made = Stack(tmp_path, engine_kind(request), plugins=["effect-mcp"])
    try:
        yield made
    finally:
        made.stop()


@pytest.mark.timeout(180)
def test_a_registered_server_serves_a_worker_agent(stack, calc_url, tmp_path) -> None:
    stack.start_engine()
    api = httpx.Client(base_url=stack.url, timeout=30)
    assert (
        api.post("/v1/mcp", json={"name": "far", "url": "http://127.0.0.1:9/mcp"}).status_code
        == 502
    )
    made = api.post(
        "/v1/mcp", json={"name": "calc", "url": calc_url, "policies": {"add": "read_only"}}
    )
    assert made.status_code == 201, made.text
    listed = api.get("/v1/registry").json()["mcp"]
    assert [s["name"] for s in listed] == ["calc"] and listed[0]["reachable"]
    tools = {t["name"]: t["policy"] for t in listed[0]["tools"]}
    assert tools["calc.add"] == "read_only" and tools["calc.send"] == "non_repeatable"
    assert api.post("/v1/check", json={"mcp": {"calc": ""}}).json()["ok"]

    config = tmp_path / "adder.yaml"
    config.write_text(json.dumps(WORKER))
    worker_env = {**env(), "PYTHONPATH": f"{ROOT}:{Path(__file__).parent}"}
    stack.workers.append(subprocess.Popen(
        [sys.executable, "-m", "entelia", "worker", "--config", str(config), "--url", stack.url,
         "--worker-id", "w"], env=worker_env,
    ))  # fmt: skip
    until(lambda: api.get("/v1/registry").json()["workers"])
    assert (
        api.post(
            "/agents", json={"agent": "adder", "root": "a1", "input": {"a": 2, "b": 3}}
        ).status_code
        < 300
    )
    until(lambda: api.get("/agents/a1").json()["view"] in ("succeeded", "faulted"), 60)
    assert api.get("/agents/a1").json()["view"] == "succeeded", api.get("/agents/a1").json()
    assert api.get("/agents/a1/artifacts/sum").json()["payload"] == {"value": 5}

    stack.engine.send_signal(signal.SIGKILL)  # a power cut: the registration is in the store
    stack.engine.wait(15)
    stack.start_engine()
    listed = httpx.get(f"{stack.url}/v1/registry").json()["mcp"]
    assert [s["name"] for s in listed] == ["calc"] and listed[0]["reachable"]
