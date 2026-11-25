"""Verifiers read a finished workspace and its episodes; they never change a run.
The reward for a task is computed from these results."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .types import TypeRegistry, check_file


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def score(self) -> float:
        return sum(c.ok for c in self.checks) / len(self.checks) if self.checks else 0.0

    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]


CheckFn = Callable[[Path], Check | list[Check]]


def check_artifacts(workspace: Path, types: TypeRegistry, expect: dict[str, str]) -> list[Check]:
    out = []
    for rel, type_name in expect.items():
        res = check_file(workspace.resolve(), types, rel, type_name)
        out.append(Check(f"artifact:{rel}", res["ok"], "; ".join(res["errors"])))
    return out


def verify(
    workspace: Path,
    types: TypeRegistry,
    expect: dict[str, str],
    extra: list[CheckFn] | None = None,
    episodes: list[Any] | None = None,
) -> Report:
    report = Report(check_artifacts(workspace, types, expect))
    for fn in extra or []:
        res = fn(workspace)
        report.checks.extend(res if isinstance(res, list) else [res])
    if episodes is not None:
        report.checks.append(
            Check("finished", bool(episodes), "" if episodes else "no model calls recorded")
        )
    return report
