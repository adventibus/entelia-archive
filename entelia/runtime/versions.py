"""Versions and version ranges, as the registry and `check` compare them (docs/protocol.md §14).

A version is `MAJOR[.MINOR[.PATCH]][-PRE]`; missing parts are 0 and a pre-release sorts before its
release. A range is comma-separated clauses: `>=1.2`, `<2`, `==1.0.0`, `!=1.0.1`, `>`, `<=`, a bare
version (equal), `^1.2` (same major; same minor below 1.0), `~1.2` (same minor); empty or `*`
matches every version. The Rust engine keeps the same rules; both run `tests/protocol/cases/
versions.json`.
"""

from __future__ import annotations

import re

_VERSION = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?\s*$")
_CLAUSE = re.compile(r"^\s*(>=|<=|==|!=|>|<|=|\^|~)?\s*(.+?)\s*$")


def parse(version: str) -> tuple[int, int, int, str | None]:
    found = _VERSION.match(str(version))
    if found is None:
        raise ValueError(f"{version!r} is not a version (MAJOR[.MINOR[.PATCH]][-PRE])")
    major, minor, patch, pre = found.groups()
    return int(major), int(minor or 0), int(patch or 0), pre


def compare(a: str, b: str) -> int:
    """-1, 0 or 1 as `a` sorts before, with or after `b`."""
    x, y = parse(a), parse(b)
    if x[:3] != y[:3]:
        return -1 if x[:3] < y[:3] else 1
    if x[3] == y[3]:
        return 0
    if x[3] is None:
        return 1
    if y[3] is None:
        return -1
    return -1 if x[3] < y[3] else 1


def _clauses(spec: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for part in str(spec).split(","):
        if not part.strip() or part.strip() == "*":
            continue
        match = _CLAUSE.match(part)
        if match is None:
            raise ValueError(f"{part!r} is not a version clause")
        op, version = match.group(1) or "==", match.group(2)
        major, minor, _patch, _pre = parse(version)
        if op == "^":
            upper = f"{major + 1}.0.0" if major > 0 else f"0.{minor + 1}.0"
            found += [(">=", version), ("<", upper)]
        elif op == "~":
            found += [(">=", version), ("<", f"{major}.{minor + 1}.0")]
        else:
            found.append(("==" if op == "=" else op, version))
    return found


def matches(version: str, spec: str) -> bool:
    """Whether `version` is inside the range `spec`."""
    tests = {
        ">=": lambda c: c >= 0,
        "<=": lambda c: c <= 0,
        ">": lambda c: c > 0,
        "<": lambda c: c < 0,
        "==": lambda c: c == 0,
        "!=": lambda c: c != 0,
    }
    return all(tests[op](compare(version, bound)) for op, bound in _clauses(spec))
