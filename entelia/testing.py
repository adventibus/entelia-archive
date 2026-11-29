"""Testing agents and effects against a real engine.

    from entelia.testing import runtime

    async def test_total(tmp_path):
        async with runtime(tmp_path, agents=[Total], effects=[add]) as rt:
            assert await rt.result(await rt.start("demo:total")) == 3

    def test_with_pytest(entelia_engine):        # the pytest fixture (entelia.testing plugin)
        client = Client(entelia_engine.url)

The engine binary is found like everywhere else (`entelia.engine.find`); tests that need one are
skipped when there is none.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .engine import EngineNotFound, EngineProcess, find
from .runtime import Runtime


def engine_available() -> bool:
    try:
        find()
        return True
    except EngineNotFound:
        return False


def runtime(folder: str | os.PathLike | None = None, **kwargs: Any) -> Runtime:
    """A standalone runtime on a (temporary) folder."""
    return Runtime(Path(folder or tempfile.mkdtemp(prefix="entelia-test-")) / "entelia", **kwargs)


def engine(folder: str | os.PathLike | None = None, **kwargs: Any) -> EngineProcess:
    """An engine process on a (temporary) folder: `with engine() as e: e.url`."""
    return EngineProcess(
        Path(folder or tempfile.mkdtemp(prefix="entelia-test-")) / "data", **kwargs
    )


try:  # the pytest fixture, when pytest is there
    import pytest

    @pytest.fixture
    def entelia_engine(tmp_path) -> Iterator[EngineProcess]:
        if not engine_available():
            pytest.skip("no entelia-engine binary")
        with engine(tmp_path) as running:
            yield running

except ImportError:  # pragma: no cover
    pass


__all__ = ["engine", "engine_available", "runtime"]
