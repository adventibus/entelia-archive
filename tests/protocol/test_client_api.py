"""The client API, the same on both engines (docs/openapi.json is the one document both serve).

What must hold, after the survey ran through a worker:
  * history: every committed change with its full record; events: the durable log as
    server-sent events (`id` is the sequence); files and file: the run's workspace;
  * calls, attempts and faults list what the store holds; metrics count the runs (JSON and
    Prometheus text); maintenance holds new steps and lets them go again;
  * a budget is set and read back; repin returns the current pins; resolving a call that does
    not exist is 404; the registry views list the agent types, tools and providers;
  * signals and answers are 204; `/openapi.json` is the shared document.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, ROOT, Stack, answer_and_finish, engine_kind, until


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    made = Stack(tmp_path, engine_kind(request))
    try:
        yield made
    finally:
        made.stop()


@pytest.mark.timeout(240)
def test_the_client_api(stack) -> None:
    stack.start_engine()
    stack.start_worker("a")
    api = httpx.Client(base_url=stack.url, timeout=30)
    until(lambda: api.get("/v1/registry").json()["workers"])
    survey = {"agent": "survey", "root": "c1", "input": {"sites": ["north"]}}
    made = api.post("/agents", json=survey)
    assert made.status_code == 201, made.text
    answer_and_finish(stack, "c1")

    history = api.get("/agents/c1/history").json()
    assert [h["revision"] for h in history] == sorted(h["revision"] for h in history)
    assert history[0]["kind"] == "created" and history[-1]["record"]["status"] == "succeeded"
    assert api.get("/agents/nope/history").status_code == 404

    with api.stream("GET", "/agents/c1/events", params={"since": 0, "follow": 0}) as events:
        assert events.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in events.iter_lines() if line.startswith(("id:", "data:"))]
    sent = [json.loads(line[5:]) for line in lines if line.startswith("data:")]
    assert sent and [e["seq"] for e in sent] == sorted(e["seq"] for e in sent)

    assert "shared/report.md" in api.get("/agents/c1/files", params={"prefix": "shared"}).json()
    report = api.get("/agents/c1/file", params={"path": "shared/report.md"})
    assert report.status_code == 200 and report.content.startswith(b"# Survey report")
    assert api.get("/agents/c1/file", params={"path": "shared/none"}).status_code == 404
    assert api.get("/agents/c1/files", params={"prefix": "../x"}).status_code in (400, 403)

    assert isinstance(api.get("/agents/c1/calls").json(), list)
    assert api.get("/agents/c1/attempts").json() == []
    assert api.get("/faults").json() == []
    metrics = api.get("/metrics", params={"format": "json"}).json()
    assert metrics["runs"] == 1 and metrics["agents"] == {"succeeded": 2}
    assert "entelia_runs 1" in api.get("/metrics").text

    budget = api.post("/agents/c1/budget", json={"limit": {"usd": 2.0}}).json()
    assert budget["limit"] == {"usd": 2.0}
    assert api.get("/agents/c1/budget").json()["limit"] == {"usd": 2.0}
    missing = api.post("/calls/c1%2Fnone/resolve", json={"outcome": "failed"})
    assert missing.status_code == 404

    tools = {t["name"]: t for t in api.get("/registry/tools").json()}
    assert tools["survey.measure"]["binding"]["provider"] == "worker"
    assert "survey" in {a["name"] for a in api.get("/registry/agents").json()}
    assert "worker" in {p["name"] for p in api.get("/registry/providers").json()}
    expected = json.loads((ROOT / "docs" / "openapi.json").read_text())
    assert api.get("/openapi.json").json() == expected

    # maintenance: no new step starts; off again, the run goes on
    assert api.post("/maintenance", json={"on": True}).json() == {"on": True}
    api.post("/agents", json={"agent": "survey", "root": "c2", "input": {"sites": ["ridge"]}})
    time.sleep(1.5)
    assert api.get("/agents/c2").json()["step"] == 0
    assert api.post("/maintenance", json={"on": False}).json() == {"on": False}
    until(lambda: api.get("/agents/c2").json()["step"] >= 1, 60)
    stop = api.post("/agents/c2/signals", json={"signal": "STOP"})
    assert stop.status_code == 204, stop.text
    pins = api.post("/agents/c2/repin").json()
    assert pins["definition"]["name"] == "survey" and "survey.measure" not in pins["bindings"]
