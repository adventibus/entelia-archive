"""SeaweedFS for the S3 workspace tests (skipped without Docker or the image)."""

from __future__ import annotations

import pytest

from entelia.s3.testing import make_bucket, seaweedfs


@pytest.fixture(scope="session")
def endpoint():
    with seaweedfs() as found:
        yield found


@pytest.fixture
def bucket(endpoint) -> str:
    return make_bucket(endpoint)
