"""Forking a run from an agent: everything before it replays, it and what came after run again.

    await fork_run(source, target, from_agent="avenue_reevaluation",
                   edits={"avenue_artifact": payload})                  # optional new payloads
    await run_agent_async(registry, top_agent, store=target, ..., resume=True)

The run's status board says in which order its agent calls started (`seq`). Forking from an
agent drops its first call and every call that started after it: their journal files, the
artifacts they wrote (from the session's index), and their stage entries in the cumulative state.
Every call that stays keeps its journal up to its first line that names a dropped call or a call
on the way down to the agent (its parent, the parent's parent, ...): a resume re-runs that call
live, and so everything after it.
`edits` replace the payload of artifacts that stay (an input the re-run reads), and are recorded
in `analysis/fork.json` with the fork's origin.

The target may be the source itself (rerun in place) or another, empty session (a branch that
leaves the source as it was). Both are stores that can also list and delete (`SessionFiles`).
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .artifacts import STATE_PATH
from .context import INDEX_PATH
from .durable import JOURNAL_DIR, STATUS_PATH, dumps, journal_path

FORK_PATH = "analysis/fork.json"
AGENT_STEP = "/agent."


class SessionFiles(Protocol):
    async def get(self, path: str) -> bytes: ...

    async def exists(self, path: str) -> bool: ...

    async def write(self, path: str, data: bytes, content_type: str = ...) -> Any: ...

    async def list(self, prefix: str = "") -> list[str]: ...

    async def delete(self, path: str) -> bool: ...


class CannotFork(ValueError):
    """There is no run to fork, the agent never ran in it, or the target is not empty."""


def ancestors(call_id: str) -> list[str]:
    """The agent calls above a call, top first: `a/agent.b#1/agent.c#2` -> [`a`, `a/agent.b#1`]."""
    found, at = [], call_id.find(AGENT_STEP)
    while at != -1:
        found.append(call_id[:at])
        at = call_id.find(AGENT_STEP, at + 1)
    return found


def dropped_calls(board: dict[str, Any], from_agent: str) -> tuple[str, set[str]]:
    """(the agent's first call, every call that started with or after it)."""
    calls = board.get("calls") or {}
    mine = [cid for cid, c in calls.items() if c.get("agent") == from_agent]
    if not mine:
        raise CannotFork(f"agent {from_agent} did not run in this session's last run")
    first = min(mine, key=lambda cid: int(calls[cid].get("seq") or 0))
    start = int(calls[first].get("seq") or 0)
    return first, {cid for cid, c in calls.items() if int(c.get("seq") or 0) >= start}


def kept_journal(text: str, stops: set[str]) -> str:
    """A journal up to (not including) its first line whose call is in `stops`."""
    kept = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if json.loads(line)["id"] in stops:
            break
        kept.append(line)
    return "".join(f"{line}\n" for line in kept)


async def fork_run(
    source: SessionFiles,
    target: SessionFiles,
    *,
    from_agent: str,
    edits: dict[str, Any] | None = None,
    origin: str = "",
) -> dict[str, Any]:
    """Make `target` hold the source's last run, forked from `from_agent` (see the module).
    Returns the fork record: origin, agent, the calls dropped and the artifact types edited."""
    if not await source.exists(STATUS_PATH):
        raise CannotFork("no run in the source session")
    board = json.loads(await source.get(STATUS_PATH))
    first, dropped = dropped_calls(board, from_agent)
    calls = board["calls"]
    run_number = int(board["run"])
    in_place = target is source
    if not in_place and await target.exists(STATUS_PATH):
        raise CannotFork("the target session already holds a run; fork into an empty one")
    index = json.loads(await source.get(INDEX_PATH)) if await source.exists(INDEX_PATH) else {}
    gone_artifacts = {path for cid in dropped for path in (calls[cid].get("writes") or {}).values()}
    gone_journals = {journal_path(run_number, cid) for cid in dropped}
    stops = dropped | set(ancestors(first))
    rewritten: dict[str, bytes] = {}
    for cid in calls:
        path = journal_path(run_number, cid)
        if cid in dropped or not await source.exists(path):
            continue
        text = (await source.get(path)).decode("utf-8")
        cut = kept_journal(text, stops)
        if cut != text:
            rewritten[path] = cut.encode("utf-8")
    skip = gone_artifacts | gone_journals | set(rewritten)
    if not in_place:
        for path in await source.list(""):
            if path not in skip:
                await target.write(path, await source.get(path))
    else:
        for path in gone_artifacts | gone_journals:
            await target.delete(path)
    for path, data in rewritten.items():
        await target.write(path, data, "application/x-ndjson")
    index = {t: p for t, p in index.items() if p not in gone_artifacts}
    await target.write(INDEX_PATH, dumps(index), "application/json")
    if await source.exists(STATE_PATH):
        state = json.loads(await source.get(STATE_PATH))
        again = {str(calls[cid].get("agent")) for cid in dropped}
        stages = {k: v for k, v in (state.get("stages") or {}).items() if k not in again}
        await target.write(STATE_PATH, dumps({**state, "stages": stages}), "application/json")
    for artifact_type, payload in (edits or {}).items():
        if artifact_type not in index:
            raise CannotFork(f"cannot edit {artifact_type}: the forked run does not keep it")
        artifact = json.loads(await target.get(index[artifact_type]))
        artifact["payload"] = payload
        await target.write(index[artifact_type], dumps(artifact), "application/json")
    board["calls"] = {cid: c for cid, c in calls.items() if cid not in dropped}
    board["status"] = "forked"
    await target.write(STATUS_PATH, dumps(board), "application/json")
    record = {
        "origin": origin,
        "from_agent": from_agent,
        "from_call": first,
        "dropped_calls": sorted(dropped),
        "edited": sorted(edits or {}),
        "run": run_number,
    }
    await target.write(FORK_PATH, dumps(record), "application/json")
    return record


__all__ = [
    "FORK_PATH",
    "JOURNAL_DIR",
    "CannotFork",
    "SessionFiles",
    "ancestors",
    "dropped_calls",
    "fork_run",
    "kept_journal",
]
