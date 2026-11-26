"""Views: files derived from the committed records, for readers that cannot ask the store.

A view is rebuilt from the records alone (invariant 8), so losing one costs nothing. The executor
refreshes a root's views before a step of that root runs, whenever the tree changed, so a state's
tools see every publication committed before it.

`SessionView` keeps the session layout the tool servers read by reference:

    input/workspace_snapshot.json    the root's `scenario` input
    artifacts/<agent>/<type>.json    each published artifact (its envelope), by agent id
    analysis/artifacts.json          artifact type -> the path of its latest publication
    analysis/state.json              each agent's entry: what it published, the envelope summary
                                     of its last artifact, its phase, and its notes

Entries and the index follow the order of publication (the sequence the store stamps).
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .artifacts import STATE_PATH, artifact_path
from .process import Record

INDEX_PATH = "analysis/artifacts.json"
SCENARIO_PATH = "input/workspace_snapshot.json"


class View(Protocol):
    async def refresh(
        self, files: Any, tree: list[Record], phase_of: Any, read: Any = None
    ) -> None: ...


def dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True, default=str).encode()


def short_id(record: Record) -> str:
    return record.agent.partition(":")[2] or record.agent


def published_in_order(tree: list[Record]) -> list[tuple[int, Record, str, dict[str, Any]]]:
    found = [
        (int(ref.get("seq") or 0), record, kind, ref)
        for record in tree
        for kind, ref in record.published.items()
    ]
    return sorted(found, key=lambda x: (x[0], x[1].id, int(x[3].get("n") or 0), x[2]))


async def cumulative_state(
    tree: list[Record], get: Any, phase_of: Any
) -> tuple[dict[str, Any], dict[str, str], list[tuple[str, bytes]]]:
    """(stages, index, copies) of a tree. `stages`: each agent's entry by agent id, in id order
    (its notes, then what it published: the types, the envelope of its last artifact, its
    phase). `index`: artifact type -> the path of its latest publication. `copies`: (path,
    envelope bytes) per publication. `get(path)` reads an object."""
    index: dict[str, str] = {}
    stages: dict[str, Any] = {}
    copies: list[tuple[str, bytes]] = []
    envelopes: dict[str, dict[str, Any]] = {}
    last: dict[str, Record] = {}
    for _seq, record, kind, ref in published_in_order(tree):
        body = await get(ref["path"])
        path = artifact_path(short_id(record), kind)
        copies.append((path, body))
        index[kind] = path
        envelopes[record.id] = json.loads(body)
        last[short_id(record)] = record
        entry = stages.setdefault(short_id(record), {"artifact_types": []})
        if kind not in entry["artifact_types"]:
            entry["artifact_types"].append(kind)
    for name, entry in stages.items():
        record = last[name]
        envelope = envelopes[record.id]
        outcome = {
            "artifact_types": entry["artifact_types"],
            "assumptions": envelope.get("assumptions", []),
            "confidence": envelope.get("confidence"),
            "summary": envelope.get("summary", {}),
            "structured_facts": envelope.get("structured_facts", {}),
        }
        phase = phase_of(record.agent)
        if phase:
            outcome["phase"] = phase
        stages[name] = {**record.notes, **outcome}
    for record in tree:
        if record.notes and short_id(record) not in stages:
            stages[short_id(record)] = dict(record.notes)
    return dict(sorted(stages.items())), index, copies


class SessionView:
    def __init__(self) -> None:
        self._done: dict[str, set[str]] = {}

    async def refresh(
        self, files: Any, tree: list[Record], phase_of: Any, read: Any = None
    ) -> None:
        root = next((r for r in tree if r.parent is None), None)
        copied = self._done.setdefault(root.id if root else "", set())
        if root is not None and "scenario" in root.input and SCENARIO_PATH not in copied:
            await files.put(SCENARIO_PATH, dumps(root.input["scenario"]))
            copied.add(SCENARIO_PATH)
        stages, index, copies = await cumulative_state(tree, read or files.get, phase_of)
        for path, body in copies:
            key = f"{path}#{hash(body)}"
            if key not in copied:
                await files.put(path, body)
                copied.add(key)
        await files.put(INDEX_PATH, dumps(index))
        await files.put(STATE_PATH, dumps({"stages": stages}))


__all__ = [
    "INDEX_PATH",
    "SCENARIO_PATH",
    "SessionView",
    "View",
    "cumulative_state",
    "published_in_order",
]
