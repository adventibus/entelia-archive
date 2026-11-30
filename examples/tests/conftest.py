"""The demos run against the engine binary with short leases (a lost worker is noticed in seconds),
and every test starts with fresh fakes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(EXAMPLES), str(Path(__file__).resolve().parent)]

import fakes  # noqa: E402


@pytest.fixture(autouse=True)
def fast_engine(monkeypatch):
    monkeypatch.setenv("ENTELIA_BEAT_TTL", "3")  # heartbeats every second
    monkeypatch.setenv("ENTELIA_STEP_TTL", "5")
    monkeypatch.setenv("ENTELIA_INVOCATION_TTL", "6")
    fakes.reset()
    yield
    fakes.reset()
