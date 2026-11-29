from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from entelia.testing import engine_available

pytestmark = pytest.mark.skipif(not engine_available(), reason="build the engine first")


async def test_quickstart(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "quickstart", Path(__file__).parents[1] / "quickstart.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert await module.main(str(tmp_path / "state"), scale=10) == {"total": 100}
    # run again on the same folder: the run is already done and is read back
    assert await module.main(str(tmp_path / "state"), scale=99) == {"total": 100}
