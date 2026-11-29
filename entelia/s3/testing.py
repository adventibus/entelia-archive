"""An S3 endpoint for tests: SeaweedFS in Docker (public testing API).

    with seaweedfs() as endpoint:            # skips the test when Docker or the image is missing
        bucket = make_bucket(endpoint)

The image must be present locally (`docker pull chrislusf/seaweedfs:4.55`); nothing is pulled
during a test run. SeaweedFS accepts any credentials; the helpers set dummy AWS_* values only
when none are set.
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
from typing import Any

#: a SeaweedFS whose create-only writes (`If-None-Match: *`) hold under concurrency: 3.80
#: ignores the condition, 4.00 checks it but lets racing writes all succeed
IMAGE = "chrislusf/seaweedfs:4.55"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def credentials() -> None:
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "entelia")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "entelia")
    os.environ.setdefault("AWS_REGION", "us-east-1")


def available(image: str = IMAGE) -> str | None:
    """Why SeaweedFS cannot run here, or None when it can."""
    docker = shutil.which("docker")
    if docker is None:
        return "docker is not available"
    found = subprocess.run([docker, "image", "inspect", image], capture_output=True)
    return None if found.returncode == 0 else f"{image} is not available locally"


@contextlib.contextmanager
def seaweedfs(image: str = IMAGE) -> Iterator[str]:
    """A SeaweedFS S3 endpoint (`http://127.0.0.1:<port>`) for the duration of the block."""
    import pytest

    why = available(image)
    if why:
        pytest.skip(why)
    credentials()
    port = _free_port()
    name = f"entelia-test-s3-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:8333", image,
         "server", "-s3", "-dir=/data"],
        check=True,
        capture_output=True,
    )  # fmt: skip
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        subprocess.run(["docker", "stop", name], capture_output=True)


def client(endpoint: str) -> Any:
    import boto3

    credentials()
    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")


def make_bucket(endpoint: str, *, wait: float = 90) -> str:
    """A new bucket, made once the server answers."""
    bucket = f"entelia-{uuid.uuid4().hex[:8]}"
    s3 = client(endpoint)
    deadline = time.monotonic() + wait
    while True:
        try:
            s3.create_bucket(Bucket=bucket)
            return bucket
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


__all__ = ["IMAGE", "available", "client", "credentials", "make_bucket", "seaweedfs"]
