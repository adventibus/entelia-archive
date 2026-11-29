"""Engine and workers as separate processes (`entelia serve`, `entelia worker`).

What must hold
  * an engine with no agents of its own runs the survey with two workers serving it;
  * the child that kills its process mid-state takes one worker down (exit 17); the engine
    gives up that attempt when the worker's session stops beating, and the other worker runs
    the step again; nothing is lost and nothing commits twice;
  * the engine killed and started again on the same store: the workers open new sessions and
    the run finishes;
  * a person answers through the API.
"""

from __future__ import annotations

import signal
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, Stack, answer_and_finish, engine_kind, until


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    made = Stack(tmp_path, engine_kind(request))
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
