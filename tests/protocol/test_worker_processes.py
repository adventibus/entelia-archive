"""Engine and workers as separate processes (`entelia serve`, `entelia worker`).

What must hold
  * an engine with no agents of its own runs the survey with two workers serving it;
  * the child that kills its process mid-state takes one worker down (exit 17); the engine
    gives up that attempt when the worker's session stops beating, and the other worker runs
    the step again; nothing is lost and nothing commits twice;
  * the engine killed and started again on the same store: the workers open new sessions and
    the run finishes;
  * a person answers through the API;
  * the same on a PostgreSQL store (when PostgreSQL is available).
"""

from __future__ import annotations

import signal
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, Stack, answer_and_finish, engine_kind, until


@pytest.fixture(scope="module")
def pg_dsn():
    from entelia.providers.store.postgres.testing import postgres

    with postgres() as dsn:
        yield dsn


@pytest.fixture(params=[(e, b) for b in ("sqlite", "postgres") for e in ENGINES],
                ids=lambda p: f"{p[0]}-{p[1]}")  # fmt: skip
def stack(tmp_path, request):
    engine, backend = request.param
    store = None
    if backend == "postgres":
        dsn = request.getfixturevalue("pg_dsn")
        store = {"provider": "postgres", "dsn": dsn, "schema": f"w_{uuid.uuid4().hex[:8]}"}
    request.param = engine  # engine_kind reads it
    made = Stack(tmp_path, engine_kind(request), store=store)
    try:
        yield made
    finally:
        made.stop()


@pytest.mark.timeout(240)
def test_a_worker_dies_and_the_other_takes_over(stack) -> None:
    stack.start_engine()
    a, b = stack.start_worker("a"), stack.start_worker("b")
    until(lambda: len(stack.registry()["workers"]) == 2)
    made = httpx.post(f"{stack.url}/agents", json={
        "agent": "survey", "root": "s1",
        "input": {"sites": ["north", "harbor", "ridge"], "crash": "harbor"},
    })  # fmt: skip
    assert made.status_code < 300, made.text
    report = answer_and_finish(stack, "s1")
    assert report["payload"]["status"] == "approved"
    assert len(report["payload"]["findings"]) == 3
    exits = sorted(p.poll() for p in (a, b) if p.poll() is not None)
    assert exits == [17]  # one worker died in the middle of a state
    tree = httpx.get(f"{stack.url}/agents/s1", params={"tree": 1}).json()
    assert {r["view"] for r in tree} == {"succeeded"}


@pytest.mark.timeout(240)
def test_the_engine_restarts_under_running_workers(stack) -> None:
    stack.start_engine()
    stack.start_worker("a")
    until(lambda: stack.registry()["workers"])
    made = httpx.post(f"{stack.url}/agents", json={
        "agent": "survey", "root": "s2", "input": {"sites": ["north", "ridge"]},
    })  # fmt: skip
    assert made.status_code < 300, made.text
    until(lambda: httpx.get(f"{stack.url}/agents/s2").json()["step"] >= 1)
    stack.engine.send_signal(signal.SIGKILL)  # a power cut
    stack.engine.wait(10)
    stack.start_engine()
    report = answer_and_finish(stack, "s2")
    assert report["payload"]["status"] == "approved"
