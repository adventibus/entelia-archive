"""The two engines keep one store format: a run one engine started, the other finishes.

The Python engine starts a survey under a worker and is cut off mid-run; the Rust engine opens
the same SQLite store and workspace folder, the worker reconnects, and the run ends as it would
have (and the other way round)."""

from __future__ import annotations

import signal
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import Stack, answer_and_finish, rust_engine, until

pytestmark = pytest.mark.skipif(rust_engine() is None, reason="the Rust engine is not built")


@pytest.mark.timeout(240)
@pytest.mark.parametrize(("first", "second"), [("python", "rust"), ("rust", "python")])
def test_a_run_moves_between_engines(tmp_path, first, second) -> None:
    stack = Stack(tmp_path, first)
    try:
        stack.start_engine()
        stack.start_worker("a")
        until(lambda: stack.registry()["workers"])
        made = httpx.post(f"{stack.url}/agents", json={
            "agent": "survey", "root": "m1", "input": {"sites": ["north", "harbor", "ridge"]},
        })  # fmt: skip
        assert made.status_code < 300, made.text
        until(lambda: httpx.get(f"{stack.url}/agents/m1").json()["step"] >= 1)
        stack.engine.send_signal(signal.SIGKILL)
        stack.engine.wait(10)
        stack.kind = second
        stack.start_engine()
        assert httpx.get(f"{stack.url}/health").json().get("engine", "python") == second
        report = answer_and_finish(stack, "m1")
        assert report["payload"]["status"] == "approved"
        assert [f["site"] for f in report["payload"]["findings"]] == ["north", "harbor", "ridge"]
        tree = httpx.get(f"{stack.url}/agents/m1", params={"tree": 1}).json()
        assert {r["view"] for r in tree} == {"succeeded"}
    finally:
        stack.stop()
