from __future__ import annotations

from pathlib import Path

import pytest

from command_framework.loop import Domain, Harness, ModelFactory, Task

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def domain() -> Domain:
    return Domain.load(FIXTURES / "domain")


@pytest.fixture
def task() -> Task:
    return Task(
        id="numbers",
        profile="worker",
        prompt="Write a report on the numbers.",
        seed={"input/numbers.json": [3, 1, 2]},
        expect={"artifacts/report.json": "report"},
    )


@pytest.fixture
def make_harness(domain, tmp_path):
    def make(scripts, **kw) -> Harness:
        return Harness(domain, ModelFactory.scripted(scripts), runs_dir=tmp_path, **kw)

    return make
