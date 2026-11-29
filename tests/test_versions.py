"""Version ranges: the shared cases both engines run (`tests/protocol/cases/versions.json`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from entelia.runtime.versions import compare, matches

CASES = json.loads((Path(__file__).parent / "protocol" / "cases" / "versions.json").read_text())


@pytest.mark.parametrize(("version", "spec", "expected"), CASES)
def test_the_shared_cases(version: str, spec: str, expected: bool) -> None:
    assert matches(version, spec) is expected


def test_a_pre_release_sorts_before_its_release() -> None:
    assert compare("1.0.0-rc.1", "1.0.0") == -1
    assert compare("1.0", "1.0.0") == 0


def test_a_bad_version_is_refused() -> None:
    with pytest.raises(ValueError):
        matches("one", ">=1")
