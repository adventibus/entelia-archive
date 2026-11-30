"""docs/openapi.json lists every route the engine serves (scripts/openapi.py writes it)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_api_reference_is_current():
    spec = importlib.util.spec_from_file_location("openapi_script", ROOT / "scripts" / "openapi.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (ROOT / "docs" / "openapi.json").read_text() == module.render(), (
        "run: python scripts/openapi.py"
    )
    paths = module.spec()["paths"]
    assert "/api/runs" in paths and "post" in paths["/api/runs"]
    assert "/v3/runs/{run}/complete" in paths and "/v3/sessions/{s}/poll" in paths
