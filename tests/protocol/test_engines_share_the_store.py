"""The two engines keep one store format: a run one engine started, the other finishes.

The Python engine starts a survey under a worker and is cut off mid-run; the Rust engine opens
the same store (SQLite, or a PostgreSQL schema) and workspaces (a folder, or an S3 bucket), the
worker reconnects, and the run ends as it would have (and the other way round)."""

from __future__ import annotations

import signal
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import Stack, answer_and_finish, rust_engine, until

pytestmark = pytest.mark.skipif(rust_engine() is None, reason="the Rust engine is not built")


@pytest.fixture(scope="module")
def pg_dsn():
    from entelia.providers.store.postgres.testing import postgres

    with postgres() as dsn:
        yield dsn


@pytest.fixture(scope="module")
def s3_bucket():
    from entelia.providers.workspace.s3.testing import make_bucket, seaweedfs

    with seaweedfs() as endpoint:
        yield endpoint, make_bucket(endpoint)


@pytest.mark.timeout(240)
@pytest.mark.parametrize("backend", ["sqlite", "postgres", "postgres-s3"])
@pytest.mark.parametrize(("first", "second"), [("python", "rust"), ("rust", "python")])
def test_a_run_moves_between_engines(tmp_path, request, backend, first, second) -> None:
    store = workspace = None
    if backend.startswith("postgres"):
        schema = f"t_{uuid.uuid4().hex[:8]}"
        store = {"provider": "postgres", "dsn": request.getfixturevalue("pg_dsn"), "schema": schema}
    if backend.endswith("s3"):
        endpoint, bucket = request.getfixturevalue("s3_bucket")
        workspace = {"provider": "s3", "bucket": bucket, "prefix": uuid.uuid4().hex[:8],
                     "endpoint": endpoint}  # fmt: skip
    stack = Stack(tmp_path, first, store=store, workspace=workspace)
    try:
        stack.start_engine()
        stack.start_worker("a")
        until(lambda: stack.registry()["workers"])
        made = httpx.post(
            f"{stack.url}/agents",
            json={
                "agent": "survey",
                "root": "m1",
                "input": {"sites": ["north", "harbor", "ridge"]},
            },
            timeout=60,
        )  # fmt: skip (the first S3 write probes create-only writes)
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
