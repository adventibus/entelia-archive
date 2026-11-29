"""A PostgreSQL server for tests (public testing API): `ENTELIA_PG_DSN` when set, otherwise
`postgres:16-alpine` in Docker for the duration of the block.

    with postgres() as dsn:        # skips the test when neither is available
        store = PostgresStore(dsn, schema="t1")

The image must be present locally (`docker pull postgres:16-alpine`); nothing is pulled during
a test run.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator

IMAGE = "postgres:16-alpine"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def available(image: str = IMAGE) -> str | None:
    """Why a PostgreSQL server cannot run here, or None when it can."""
    if os.environ.get("ENTELIA_PG_DSN"):
        return None
    docker = shutil.which("docker")
    if docker is None:
        return "set ENTELIA_PG_DSN or install docker"
    found = subprocess.run([docker, "image", "inspect", image], capture_output=True)
    return None if found.returncode == 0 else f"{image} is not available locally"


def _ready(dsn: str, wait: float) -> None:
    import psycopg

    deadline = time.monotonic() + wait
    while True:
        try:
            with psycopg.connect(dsn, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
            return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


@contextlib.contextmanager
def postgres(image: str = IMAGE, *, wait: float = 60) -> Iterator[str]:
    """A PostgreSQL DSN for the duration of the block."""
    import pytest

    given = os.environ.get("ENTELIA_PG_DSN")
    if given:
        yield given
        return
    why = available(image)
    if why:
        pytest.skip(why)
    port = _free_port()
    name = f"entelia-test-pg-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:5432",
         "-e", "POSTGRES_PASSWORD=entelia", "-e", "POSTGRES_USER=entelia",
         "-e", "POSTGRES_DB=entelia", image],
        check=True,
        capture_output=True,
    )  # fmt: skip
    dsn = f"postgresql://entelia:entelia@127.0.0.1:{port}/entelia"
    try:
        _ready(dsn, wait)
        yield dsn
    finally:
        subprocess.run(["docker", "stop", name], capture_output=True)


__all__ = ["IMAGE", "available", "postgres"]
