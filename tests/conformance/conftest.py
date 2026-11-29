"""Each conformance test runs on both deployments: standalone (SQLite + local files) and server
(PostgreSQL + S3, skipped without Docker and the images)."""

from __future__ import annotations

import pytest

from .backends import POSTGRES, SEAWEEDFS, Server, missing
from .raw import Engine, engine_binary


@pytest.fixture(scope="session")
def server():
    why = missing(POSTGRES, SEAWEEDFS)
    if engine_binary("server") is None:
        why = (
            "build the server engine: "
            "cargo build -p entelia-engine --features server --target-dir target/server"
        )
    if why:
        pytest.skip(why)
    made = Server()
    yield made
    made.close()


@pytest.fixture(params=["standalone", "server"])
def deployment(request):
    if request.param == "server":
        server = request.getfixturevalue("server")
        return "server", lambda extra: {**server.config(), **extra}
    return "standalone", lambda extra: {
        "store": {"provider": "sqlite"},
        "workspace": {"provider": "fs"},
        **extra,
    }


@pytest.fixture
def make_engine(deployment, tmp_path):
    made: list[Engine] = []

    def make(
        extra: dict | None = None, token: str | None = None, config: dict | None = None, data=None
    ) -> Engine:
        build, configure = deployment
        config = config or configure(extra or {})
        engine = Engine(
            data or tmp_path / f"engine-{len(made)}",
            config=config,
            token=token,
            binary=engine_binary(build),
        )
        engine.config = config
        made.append(engine)
        return engine

    yield make
    for engine in made:
        engine.stop()


@pytest.fixture
def engine(make_engine):
    return make_engine()
