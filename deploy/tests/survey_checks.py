"""What the deployment tests (Compose, Helm) check on a running stack: the survey end to end."""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
SITES = ["north", "harbor", "ridge"]
INPUT = {"sites": SITES, "crash": "harbor"}
REPORT_ROWS = ["| north | 86 | good |", "| harbor | 75 | good |", "| ridge | 25 | poor |"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def until(check, *, timeout: float = 180, every: float = 0.5):
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = check()
        except httpx.HTTPError:
            found = None
        if found:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        time.sleep(every)


def run_the_survey(api: httpx.Client, console: httpx.Client, root: str) -> None:
    """Spawn the survey through the API, answer through the console, check what the console
    shows: the stack's own processes do everything else (the crash included)."""
    made = api.post("/agents", json={"agent": "survey", "input": INPUT, "root": root})
    assert made.status_code < 300, made.text

    def question():
        found = console.get(f"/api/runs/{root}").json().get("questions") or []
        return next((q for q in found if q["name"] == "approve"), None)

    asked = until(question)
    sent = console.post(
        "/api/answers", json={"question_id": asked["question_id"], "answer": "approve"}
    )
    assert sent.status_code < 300, sent.text
    until(lambda: api.get(f"/agents/{root}").json()["view"] == "succeeded")
    tree = console.get(f"/api/runs/{root}").json()
    assert {a["view"] for a in tree["agents"]} == {"succeeded"} and len(tree["agents"]) == 4
    files = console.get(f"/api/runs/{root}/files", params={"prefix": "shared"}).json()
    paths = {f if isinstance(f, str) else f["path"] for f in files}
    assert {"shared/report.md", *(f"shared/sites/{s}.json" for s in SITES)} <= paths
    report = console.get(f"/api/runs/{root}/file", params={"path": "shared/report.md"}).json()
    assert all(row in report["text"] for row in REPORT_ROWS)
    events = []
    with console.stream("GET", f"/api/runs/{root}/events", params={"since": 0}) as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
            if len(events) >= 5:
                break
    assert events
