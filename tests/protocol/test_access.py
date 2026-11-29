"""Access through the protocol (docs/protocol.md §10, §16), on both engines, with no SDK: the
test opens a session itself and holds one attempt.

What must hold
  * an attempt route needs that attempt's credential: none or another is 403; an attempt that
    ended answers 410, even with its credential;
  * the workspace rules hold for the worker's file requests: it writes `shared/`, its own private
    folder and its staging; it may not write or create anywhere else (another agent's home, a
    published object, its own objects folder), nor read another agent's private files, nor leave
    the workspace with `..`;
  * with a token, every route but `/health` needs it (401 without).
"""

from __future__ import annotations

import base64
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, Stack, engine_kind, until

AGENT = {"type": "probe", "version": "1.0.0", "states": ["go"], "start": "go", "tools": [],
         "spawns": [], "reads": None, "writes": ["note"], "optional_reads": [], "input": None,
         "attach": "none", "digest": "sha256:" + "0" * 64}  # fmt: skip
TOKEN = "t-" + uuid.uuid4().hex


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    made = Stack(tmp_path, engine_kind(request), token=TOKEN)
    try:
        made.start_engine()
        yield made
    finally:
        made.stop()


def op() -> str:
    return uuid.uuid4().hex


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


@pytest.mark.timeout(120)
def test_credentials_workspace_rules_and_the_token(stack) -> None:
    assert httpx.get(f"{stack.url}/health").status_code == 200
    assert httpx.get(f"{stack.url}/v1/registry").status_code == 401
    assert httpx.post(f"{stack.url}/agents", json={"agent": "probe"}).status_code == 401
    api = httpx.Client(base_url=stack.url, timeout=30,
                       headers={"authorization": f"Bearer {TOKEN}"})  # fmt: skip
    hello = api.post(
        "/v1/sessions",
        json={
            "protocol": ["1"],
            "language": "none",
            "worker_id": "probe",
            "serves": [AGENT],
            "tools": [],
        },
    )
    assert hello.status_code == 201, hello.text
    session = hello.json()["session_id"]
    assert api.post("/agents", json={"agent": "probe", "root": "p1"}).status_code < 300

    def task():
        got = api.post(f"/v1/sessions/{session}/poll", json={"operation": op(), "wait": 1})
        return got.json() if got.status_code == 200 else None

    t = until(task, 60)
    base = f"/v1/attempts/{t['attempt_id']}"
    mine = {"x-entelia-credential": t["credential"]}

    # the attempt's credential
    assert api.get(f"{base}/state").status_code == 403
    assert api.get(f"{base}/state", headers={"x-entelia-credential": "nope"}).status_code == 403
    assert api.get(f"{base}/state", headers=mine).status_code == 200

    def files(**body):
        return api.post(f"{base}/files", json=body, headers=mine)

    # what it may write
    assert files(op="write", path="shared/a.txt", data=b64("a")).status_code == 200
    assert files(op="write", path="home/p1/private/b.txt", data=b64("b")).status_code == 200
    assert files(op="write", path=f"{t['staging']}/c.txt", data=b64("c")).status_code == 200
    assert files(op="read", path="shared/a.txt").json()["data"] == b64("a")
    # what it may not
    for path in ("home/other/private/x.txt", "home/p1/objects/x.json", "home/other/objects/x"):
        assert files(op="write", path=path, data=b64("x")).status_code == 403, path
    assert files(op="create", path="home/p1/private/y.txt", data=b64("y")).status_code == 403
    assert files(op="read", path="home/other/private/b.txt").status_code in (403, 404)
    assert files(op="write", path="../escape.txt", data=b64("x")).status_code in (403, 422)

    # the attempt ends: its credential no longer opens anything
    published = api.post(
        f"{base}/artifacts",
        headers=mine,
        json={"operation": op(), "artifact_type": "note", "payload": {"n": 1}},
    )
    assert published.status_code == 200, published.text
    done = api.post(f"{base}/complete", headers=mine,
                    json={"operation": op(), "data": {}, "done": True})  # fmt: skip
    assert done.status_code == 200, done.text
    until(lambda: api.get("/agents/p1").json()["view"] == "succeeded", 30)
    assert api.get(f"{base}/state", headers=mine).status_code == 410
    path = api.get("/agents/p1").json()["published"]
    assert path == ["note"]
