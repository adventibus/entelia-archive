"""MCP servers registered through the API (`POST /v1/mcp`, docs/protocol.md §13).

What must hold
  * the engine connects, lists the tools as `<name>.<tool>`, applies the operator's policies,
    and the registry lists the server with its version and tools; `check` sees it;
  * an agent whose code runs in a worker calls the server's tool: the engine executes it (the
    worker never talks to the server) and the call is recorded with the step;
  * the registration is durable: a new engine on the same store opens the server again;
  * a server that cannot be reached is refused with 502; a name taken by a configured provider
    is refused; registering needs admin.
"""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import httpx
import uvicorn

from entelia import Agent, Done, Runtime, state
from entelia.providers.effect.mcp import register as mcp_plugin
from entelia.providers.store import SqliteStore
from entelia.providers.workspace import LocalWorkspace
from entelia.server import server_app
from entelia.worker import AgentType, Worker

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from calc_server import server  # noqa: E402


class Adder(Agent):
    start = "go"

    @state
    async def go(self, ctx, data):
        total = await ctx.call("calc.add", a=ctx.input["a"], b=ctx.input["b"])
        await ctx.write("sum", {"value": total})
        return Done


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def engine(tmp_path) -> Runtime:
    runtime = Runtime(
        store=SqliteStore(tmp_path / "engine.db"),
        workspace=LocalWorkspace(tmp_path / "workspaces"),
        executors=1,
        lease_ttl=2,
        beat=0.2,
        scan_every=0.05,
    )
    mcp_plugin(runtime.registrar)
    return runtime


async def until(check, timeout: float = 30):
    deadline = asyncio.get_running_loop().time() + timeout
    while not await check():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("the condition was not reached")
        await asyncio.sleep(0.05)


async def test_a_registered_server_serves_a_worker_agent(tmp_path) -> None:
    port = free_port()
    http = uvicorn.Server(
        uvicorn.Config(server.streamable_http_app(), host="127.0.0.1", port=port,
                       log_level="warning", lifespan="on")
    )  # fmt: skip
    serving_mcp = asyncio.create_task(http.serve())
    while not http.started:
        await asyncio.sleep(0.02)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        runtime = engine(tmp_path)
        app = server_app(runtime)
        async with runtime:
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost", timeout=30
            )
            far = await client.post(
                "/v1/mcp", json={"name": "far", "url": "http://127.0.0.1:9/mcp"}
            )
            assert far.status_code == 502
            made = await client.post("/v1/mcp", json={
                "name": "calc", "url": url, "policies": {"add": "read_only"},
            })  # fmt: skip
            assert made.status_code == 201, made.text
            listed = (await client.get("/v1/registry")).json()["mcp"]
            assert [s["name"] for s in listed] == ["calc"] and listed[0]["reachable"]
            tools = {t["name"]: t["policy"] for t in listed[0]["tools"]}
            assert tools["calc.add"] == "read_only" and tools["calc.send"] == "non_repeatable"
            report = (await client.post("/v1/check", json={"mcp": {"calc": ""}})).json()
            assert report["ok"], report

            worker = Worker(
                "http://localhost",
                agents={"adder": AgentType("adder", Adder, version="1.0.0", tools=["calc.add"],
                                           writes=["sum"])},
                http=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                       base_url="http://localhost", timeout=60),
            )  # fmt: skip
            stop = asyncio.Event()
            working = asyncio.create_task(worker.run(stop))
            try:
                await until(lambda: _true(runtime.remote.serving("adder")))
                root = await runtime.spawn("adder", {"a": 2, "b": 3}, root_id="a1")

                async def done():
                    found = await runtime.get(root)
                    assert found["view"] != "faulted", found
                    return found["view"] == "succeeded"

                await until(done)
                assert (await runtime.artifact(root, "sum"))["payload"] == {"value": 5}
            finally:
                stop.set()
                await working
            await client.aclose()

        again = engine(tmp_path)  # a new engine on the same store opens the server again
        async with again:
            assert "calc.add" in again.registry.effects
            assert [s["name"] for s in again.remote.servers.listing()] == ["calc"]
    finally:
        http.should_exit = True
        await serving_mcp


async def _true(value):
    return value
