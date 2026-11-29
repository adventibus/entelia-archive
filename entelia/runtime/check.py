"""`check`: an application's manifest against what an engine serves (docs/protocol.md §14).

    protocol: "1"
    agents: {survey: ">=1.0,<2"}
    mcp: {geo: ">=0.4"}

Each entry is reported with its problems: `missing`, `version` (outside the range), `unrunnable`
(no live worker serves it), `lifecycle` (deprecated is a warning; draining and retired are
errors). The report is `ok` when no entry has an error. The Rust engine builds the same report;
both run the conformance tests in `tests/protocol`.
"""

from __future__ import annotations

from typing import Any

from .versions import matches

LIFECYCLES = ("active", "deprecated", "draining", "retired")
#: lifecycles that refuse new runs
CLOSED = ("draining", "retired")


def _problem(kind: str, detail: str, severity: str = "error") -> dict[str, str]:
    return {"kind": kind, "severity": severity, "detail": detail}


def check(
    manifest: dict[str, Any],
    *,
    protocols: tuple[str, ...],
    agents: dict[str, dict[str, Any]],
    live: set[str],
    lifecycle: dict[str, str],
    mcp: dict[str, str] | None = None,
) -> dict[str, Any]:
    """`agents`: registered type -> declaration (`version`); `live`: types a session serves;
    `lifecycle`: `type@version` -> state (absent: active); `mcp`: server -> version."""
    entries: list[dict[str, Any]] = []
    wanted = str(manifest.get("protocol") or "1")
    if wanted not in protocols:
        entries.append({
            "kind": "protocol", "name": wanted, "want": wanted, "version": None,
            "problems": [_problem("version", f"the engine speaks {list(protocols)}")],
        })  # fmt: skip
    for name, spec in sorted((manifest.get("agents") or {}).items()):
        spec = "" if spec is None else str(spec)
        found = agents.get(name)
        problems: list[dict[str, str]] = []
        version = None if found is None else str(found.get("version"))
        if version is None:
            problems.append(_problem("missing", f"no agent type {name} is registered"))
        else:
            try:
                inside = matches(version, spec)
            except ValueError as exc:
                problems.append(_problem("version", str(exc)))
            else:
                if not inside:
                    problems.append(_problem("version", f"{version} is outside {spec!r}"))
            state = lifecycle.get(f"{name}@{version}", "active")
            if state == "deprecated":
                problems.append(_problem("lifecycle", f"{version} is deprecated", "warning"))
            elif state in CLOSED:
                problems.append(_problem("lifecycle", f"{version} is {state}: no new runs"))
            if name not in live:
                problems.append(_problem("unrunnable", "no live worker serves it"))
        entries.append(
            {"kind": "agent", "name": name, "want": spec, "version": version, "problems": problems}
        )
    servers = mcp or {}
    for name, spec in sorted((manifest.get("mcp") or {}).items()):
        spec = "" if spec is None else str(spec)
        version = servers.get(name)
        problems = []
        if version is None:
            problems.append(_problem("missing", f"no MCP server {name} is registered"))
        elif spec and not version:
            problems.append(_problem("version", "the server did not state its version"))
        elif spec:
            try:
                if not matches(version, spec):
                    problems.append(_problem("version", f"{version} is outside {spec!r}"))
            except ValueError as exc:
                problems.append(_problem("version", str(exc)))
        entries.append(
            {"kind": "mcp", "name": name, "want": spec, "version": version, "problems": problems}
        )
    ok = not any(p["severity"] == "error" for e in entries for p in e["problems"])
    return {"ok": ok, "entries": entries}
