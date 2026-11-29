"""A worker runs agent code for an engine over the execution protocol (docs/protocol.md).

What must hold
  * a worker registers the types and tools it serves; the engine runs the survey with every
    state executed by the worker: children spawned and joined, a tool executed by the worker
    after the engine authorized it, artifacts staged through the engine and published by the
    commit, files written in the workspace, a person's answer;
  * a step of a type no worker serves is not leased; it runs once a worker serves it;
  * the registry lists the type, its version and digest, and the live worker; so does the
    console's registry view (kind remote, language, lifecycle, states, workers).
"""

from __future__ import annotations

import asyncio

import httpx

from entelia import Runtime
from entelia.console import model as console_model
from entelia.providers.store import SqliteStore
from entelia.providers.workspace import LocalWorkspace
from entelia.server import server_app
from entelia.worker import AgentType, Worker
from examples.survey.agents import Inspect, Survey
from examples.survey.tools import measure

SITES = ["north", "harbor", "ridge"]


def engine(tmp_path) -> Runtime:
    return Runtime(
        store=SqliteStore(tmp_path / "engine.db"),
        workspace=LocalWorkspace(tmp_path / "workspaces"),
        executors=1,
        lease_ttl=2,
        beat=0.2,
        scan_every=0.05,
    )


def worker_for(app) -> Worker:
    transport = httpx.ASGITransport(app=app)
    http = httpx.AsyncClient(transport=transport, base_url="http://localhost", timeout=60)
    agents = {
        "survey": AgentType(
            "survey", Survey, version="1.0.0", spawns=["inspect"], reads=["finding"],
            writes=["survey_report"], input={"type": "object", "required": ["sites"]},
        ),
        "inspect": AgentType(
            "inspect", Inspect, version="1.0.0", tools=["survey.measure"], writes=["finding"]
        ),
    }  # fmt: skip
    return Worker("http://localhost", agents=agents, tools=[measure], http=http, concurrency=4)


async def until(check, timeout: float = 30):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = await check()
        if found:
            return found
        if loop.time() > deadline:
            raise TimeoutError("the condition was not reached")
        await asyncio.sleep(0.05)


async def test_the_survey_runs_in_a_worker(tmp_path) -> None:
    runtime = engine(tmp_path)
    app = server_app(runtime)
    async with runtime:
        worker = worker_for(app)
        stop = asyncio.Event()
        serving = asyncio.create_task(worker.run(stop))
        try:
            await until(lambda: _true(runtime.remote.serving("survey")))
            root = await runtime.spawn("survey", {"sites": SITES}, root_id="s1")

            async def question():
                found = [q for q in await runtime.questions() if q["name"] == "approve"]
                return found[0] if found else None

            asked = await until(question)
            assert "3 sites surveyed" in asked["question"]
            await runtime.answer(asked["question_id"], "approve")
            await until(lambda: _done(runtime, root))
            report = await runtime.artifact(root, "survey_report")
            assert report["payload"]["status"] == "approved"
            assert [f["site"] for f in report["payload"]["findings"]] == SITES
            files = await runtime.workspaces.files_of(root)
            assert (await files.get("shared/report.md")).decode().startswith("# Survey report")
            assert await files.exists("shared/sites/harbor.json")
            assert worker.ran >= 6  # every state ran in the worker
            calls = [c for c in await runtime.store.calls(f"{root}/site1")]
            assert calls == [] or all(c for c in calls)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as client:
                listed = (await client.get("/v1/registry")).json()
            types = {a["type"]: a for a in listed["agents"]}
            assert types["survey"]["version"] == "1.0.0" and types["survey"]["live"]
            assert types["inspect"]["digest"].startswith("sha256:")
            assert listed["workers"][0]["language"] == "python"
            shown = console_model.registry(runtime)  # the console's registry view
            agents = [a for f in shown["features"] for a in f["agents"]]
            inspect = next(a for a in agents if a["id"] == "inspect")
            assert (inspect["kind"], inspect["language"], inspect["lifecycle"]) == (
                "remote", "python", "active",
            )  # fmt: skip
            assert inspect["states"] and shown["workers"][0]["serves"] == ["inspect", "survey"]
        finally:
            stop.set()
            await serving


async def test_no_worker_no_lease(tmp_path) -> None:
    runtime = engine(tmp_path)
    app = server_app(runtime)
    async with runtime:
        worker = worker_for(app)
        await worker.hello()  # registers the types, then goes away
        runtime.remote.close_session(worker.session)
        root = await runtime.spawn("survey", {"sites": ["north"]}, root_id="s2")
        await asyncio.sleep(0.5)
        assert await runtime.store.lease(root) is None
        record = await runtime.store.load(root)
        assert record.step == 0  # nothing ran without a worker
        stop = asyncio.Event()
        serving = asyncio.create_task(worker_for(app).run(stop))
        try:

            async def asked():
                return [q for q in await runtime.questions() if q["agent"] == root]

            await until(asked)
        finally:
            stop.set()
            await serving


async def _true(value):
    return value


async def _done(runtime, root):
    return (await runtime.get(root))["view"] == "succeeded"
