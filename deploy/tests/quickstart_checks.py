"""The check every deployment passes: the quickstart run, answered by a person, ends with 100."""

from __future__ import annotations

import socket
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def until(check, timeout: float = 180, every: float = 0.5):
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = check()
        except Exception:
            found = None
        if found:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        time.sleep(every)


def run_the_quickstart(client, run: str) -> dict:
    """`client` is an entelia.Client on the deployment's engine."""
    until(lambda: any(a["name"] == "quickstart:total" and a["runnable"] for a in client.agents()))
    client.start("quickstart:total", run=run)
    row = client.wait(run, 180)
    [question] = client.questions(run)
    assert question["question"] == "The sum is 10. Multiply by?"
    client.answer(question["question_id"], 10)
    row = client.wait(run, 120, stop_on=("fault",))
    assert row["status"] == "succeeded" and row["result"] == {"total": 100}, row
    assert {i["status"] for i in client.invocations(run)} == {"completed"}
    page = client.http.get("/")
    assert page.status_code == 200 and "entelia console" in page.text
    return row
