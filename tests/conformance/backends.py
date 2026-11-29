"""The two deployments the engine is tested on: standalone (SQLite + local files) and server
(PostgreSQL + S3). The server backend runs PostgreSQL and SeaweedFS in Docker from images that are
already present locally; nothing is pulled during a test run (skipped otherwise)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator

import httpx

from .raw import free_port

POSTGRES = os.environ.get("ENTELIA_TEST_POSTGRES_IMAGE", "postgres:16-alpine")
SEAWEEDFS = os.environ.get("ENTELIA_TEST_S3_IMAGE", "chrislusf/seaweedfs:4.55")


def missing(*images: str) -> str | None:
    if shutil.which("docker") is None:
        return "docker is not available"
    for image in images:
        if (
            subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode
            != 0
        ):
            return f"{image} is not available locally"
    return None


@contextlib.contextmanager
def container(
    image: str, port: int, inside: int, *args: str, env: dict | None = None
) -> Iterator[str]:
    name = f"entelia-test-{uuid.uuid4().hex[:8]}"
    flags = [f for k, v in (env or {}).items() for f in ("-e", f"{k}={v}")]
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-p",
            f"127.0.0.1:{port}:{inside}",
            *flags,
            image,
            *args,
        ],
        check=True,
        capture_output=True,
    )
    try:
        yield name
    finally:
        subprocess.run(["docker", "stop", "-t", "1", name], capture_output=True)


@contextlib.contextmanager
def postgres() -> Iterator[str]:
    """A DSN; `ENTELIA_PG_DSN` uses an existing server instead of a container."""
    given = os.environ.get("ENTELIA_PG_DSN")
    if given:
        yield given
        return
    port = free_port()
    with container(
        POSTGRES,
        port,
        5432,
        env={"POSTGRES_PASSWORD": "entelia", "POSTGRES_USER": "entelia", "POSTGRES_DB": "entelia"},
    ) as name:
        deadline = time.monotonic() + 60
        while (
            subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "entelia", "-h", "127.0.0.1"],
                capture_output=True,
            ).returncode
            != 0
        ):
            if time.monotonic() > deadline:
                raise TimeoutError("PostgreSQL did not start")
            time.sleep(0.3)
        yield f"postgresql://entelia:entelia@127.0.0.1:{port}/entelia"


@contextlib.contextmanager
def seaweedfs() -> Iterator[str]:
    port = free_port()
    # one container: every component on loopback, so none advertises an address it cannot reach
    with container(
        SEAWEEDFS, port, 8333, "server", "-s3", "-dir=/data", "-ip=127.0.0.1", "-ip.bind=0.0.0.0"
    ):
        endpoint = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 90
        while True:
            try:
                httpx.get(endpoint, timeout=1)
                break
            except httpx.HTTPError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)
        yield endpoint


def make_bucket(endpoint: str, wait: float = 90) -> str:
    bucket = f"entelia-{uuid.uuid4().hex[:8]}"
    deadline = time.monotonic() + wait
    last = ""
    while True:
        try:
            if httpx.put(f"{endpoint}/{bucket}", timeout=5).status_code in (200, 409):
                # the filer is ready when an object can be written, not only a bucket
                probe = httpx.put(f"{endpoint}/{bucket}/.ready", content=b"1", timeout=5)
                if probe.status_code == 200:
                    return bucket
                last = f"object write: {probe.status_code} {probe.text[:300]}"
        except httpx.HTTPError as exc:
            last = repr(exc)
        if time.monotonic() > deadline:
            raise TimeoutError(f"SeaweedFS made no bucket ({last})")
        time.sleep(0.5)


class Server:
    """The server deployment for one session: PostgreSQL and S3; each engine gets its own schema
    and bucket."""

    def __init__(self) -> None:
        self.stack = contextlib.ExitStack()
        os.environ.setdefault("AWS_ACCESS_KEY_ID", "entelia")
        os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "entelia")
        self.dsn = self.stack.enter_context(postgres())
        self.s3 = self.stack.enter_context(seaweedfs())
        # one bucket: SeaweedFS gives each bucket its own volumes, so a bucket per engine would
        # run a small disk out of space; each engine gets a prefix of its own instead
        self.bucket = make_bucket(self.s3)

    def config(self) -> dict:
        return {
            "store": {
                "provider": "postgres",
                "dsn": self.dsn,
                "schema": f"t_{uuid.uuid4().hex[:10]}",
            },
            "workspace": {
                "provider": "s3",
                "endpoint": self.s3,
                "bucket": self.bucket,
                "prefix": f"e-{uuid.uuid4().hex[:10]}",
            },
        }

    def close(self) -> None:
        self.stack.close()
