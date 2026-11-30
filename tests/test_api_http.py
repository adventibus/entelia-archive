"""The engine's HTTP layer with raw requests (no SDK): the token, the error shape, poll replay, the
event stream, and the runtime routes (docs/protocol.md §4, §7, §8)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
BINARY = os.environ.get("ENTELIA_ENGINE_BIN") or str(ROOT / "target" / "debug" / "entelia-engine")
TOKEN = "test-token"
pytestmark = pytest.mark.skipif(not Path(BINARY).is_file(), reason="build the engine first")

AGENT = {"kind": "agent", "name": "h:one", "version": "1.0.0", "description": "", "workspace": "none",
         "input_schema": None, "imports": {}, "start": "go", "states": {"go": {"to": ["finish"], "uses": {}}}}  # fmt: skip


@pytest.fixture(scope="module")
def engine():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tempfile.mkdtemp(prefix="entelia-http-")
    proc = subprocess.Popen([BINARY, "serve", "--port", str(port), "--data-dir", data, "--token", TOKEN],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
    url = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(f"{url}/api/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield url
    proc.terminate()
    proc.wait(10)


def auth() -> dict[str, str]:
    return {"authorization": f"Bearer {TOKEN}"}


def test_the_token_guards_every_route_but_health_and_capabilities(engine):
    for path in ("/", "/api/health", "/api/capabilities"):
        assert httpx.get(engine + path).status_code == 200
    caps = httpx.get(engine + "/api/capabilities").json()
    assert caps["protocol"] == ["3"] and caps["api_version"] == "2"
    denied = httpx.get(engine + "/api/runs")
    assert denied.status_code == 401
    assert set(denied.json()["error"]) == {"code", "message", "details"} and denied.json()["error"]["code"] == "unauthorized"
    assert httpx.get(engine + "/api/runs", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert httpx.get(engine + "/api/runs", headers=auth()).status_code == 200
    missing = httpx.get(engine + "/api/nothing-here", headers=auth())
    assert missing.status_code == 404 and "error" in missing.json()


def test_a_repeated_poll_gets_the_same_tasks(engine):
    h = auth()
    hello = httpx.post(engine + "/v3/sessions", headers=h, json={
        "protocol": ["3"], "worker_id": "raw", "language": "none", "publish": [AGENT],
        "serves": [{"kind": "agent", "name": "h:one", "version": "1.0.0"}]}).json()  # fmt: skip
    assert hello["accepted"] and not hello["refused"]
    s = hello["session"]
    assert httpx.post(engine + "/api/runs", headers=h, json={"agent": "h:one", "run": "h1"}).json()["run"] == "h1"
    body = {"operation": "op-1", "wait": 5, "max": 1, "kinds": ["step"]}
    first = httpx.post(f"{engine}/v3/sessions/{s}/poll", headers=h, json=body, timeout=10).json()["tasks"]
    again = httpx.post(f"{engine}/v3/sessions/{s}/poll", headers=h, json=body, timeout=10).json()["tasks"]
    assert len(first) == 1 and first == again  # the same task, the same credential
    t = first[0]
    done = {"agent": t["agent"], "step": t["step"], "ep": t["ep"], "credential": t["credential"],
            "outcome": {"kind": "transition", "transition": {"to": "finish", "action": {"kind": "finish", "result": 7},
                                                             "ctx": {}, "consume": []}}}  # fmt: skip
    r1 = httpx.post(f"{engine}/v3/runs/h1/complete", headers=h, json=done).json()
    r2 = httpx.post(f"{engine}/v3/runs/h1/complete", headers=h, json=done).json()
    assert r1["receipt"] == "committed" and r1 == r2  # a resend gets the first receipt
    assert httpx.get(f"{engine}/api/runs/h1", headers=h).json()["status"] == "done"
    gone = httpx.post(f"{engine}/v3/sessions/unknown/poll", headers=h, json=body)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "session"


def test_events_long_poll_and_server_sent_events_resume(engine):
    h = auth()
    httpx.post(engine + "/v3/sessions", headers=h, json={"protocol": ["3"], "worker_id": "ev", "publish": [AGENT], "serves": []})
    httpx.post(engine + "/api/runs", headers=h, json={"agent": "h:one", "run": "ev1"})  # events of its own
    page = httpx.get(f"{engine}/api/events", headers=h, params={"since": 0}).json()
    assert page["items"] and page["next"] == page["items"][-1]["seq"]
    seqs = [e["seq"] for e in page["items"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    mid = seqs[len(seqs) // 2]
    with httpx.stream("GET", f"{engine}/api/events", headers={**h, "accept": "text/event-stream", "last-event-id": str(mid)},
                      timeout=10) as stream:  # fmt: skip
        ids = []
        for line in stream.iter_lines():
            if line.startswith("id:"):
                ids.append(int(line[3:].strip()))
            if line.startswith("data:"):
                assert json.loads(line[5:])["seq"] == ids[-1]
            if len(ids) == len([x for x in seqs if x > mid]):
                break
    assert ids == [x for x in seqs if x > mid]  # resumed after Last-Event-ID, in order


def test_the_runtime_routes_accept_only_an_origin_and_the_process_api(engine):
    h = auth()
    assert httpx.get(f"{engine}/api/runtime/processes", headers=h).status_code == 404  # none attached
    for bad in ("http://host:1/path", "http://host:1/?x=1", "ftp://host", "http://user@host"):
        assert httpx.post(f"{engine}/api/runtime", headers=h, json={"url": bad}).status_code == 400, bad
    assert httpx.post(f"{engine}/api/runtime", headers=h, json={"url": "http://127.0.0.1:9"}).status_code == 200
    assert httpx.get(f"{engine}/api/capabilities").json()["capabilities"]["process_management"] is True
    assert httpx.post(f"{engine}/api/runtime/processes/a/delete", headers=h).status_code == 404
    assert httpx.get(f"{engine}/api/runtime/processes/a%3Fx/logs", headers=h).status_code == 404
    assert httpx.post(f"{engine}/api/runtime/processes/a/stop", headers=h).status_code == 502  # nobody listens


def test_since_latest_gives_the_head_without_the_history(engine):
    h = auth()
    httpx.post(engine + "/v3/sessions", headers=h, json={"protocol": ["3"], "worker_id": "hd", "publish": [AGENT], "serves": []})
    httpx.post(engine + "/api/runs", headers=h, json={"agent": "h:one", "run": "hd1"})
    everything = httpx.get(f"{engine}/api/events", headers=h, params={"since": 0}).json()
    head = httpx.get(f"{engine}/api/events", headers=h, params={"since": "latest"}).json()
    assert head["items"] == [] and head["next"] == everything["items"][-1]["seq"]
    httpx.post(engine + "/api/runs", headers=h, json={"agent": "h:one", "run": "hd2"})
    after = httpx.get(f"{engine}/api/events", headers=h, params={"since": head["next"]}).json()
    assert after["items"] and all(e["seq"] > head["next"] for e in after["items"])
