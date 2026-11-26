"""Durability: a journal of finished calls, and the status board of a run.

Every effect of an agent goes through `ctx` (tool calls, agent calls, model turns), so each one
can be journaled. A call has a stable id: the path of agent calls that led to it plus a counter,
e.g. `notes_digest/agent.digest#2/files.read_file#1`. Code that makes the same calls in the same
order gets the same ids, so a resumed run can tell which calls already finished:

    .journal/run-<n>/<sha of the agent call's id>.jsonl    one line per finished call made by
                                                            that agent call: id, name, arguments
                                                            (and their hash), result
    analysis/status.json                                    the run's status board: the top agent,
                                                            the run number, every agent call with
                                                            its status, mode and what it wrote

Resuming (`run_agent(..., resume=True)` on the same session) re-runs the top agent: a call whose id
is in the journal returns its recorded result instead of running (a finished child agent is not
run again), so the run catches up and continues live where it stopped. A call whose arguments
differ from the journal's means the code changed: the resume stops instead of replaying wrongly.
Failed calls are not journaled; they run again. The journal is also the record a run's episodes
are read from (`episodes`).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

STATUS_PATH = "analysis/status.json"
JOURNAL_DIR = ".journal"


class ReplayMismatch(RuntimeError):
    """A resumed call's arguments differ from the journal's: the code changed since the crash."""


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def journal_path(run_number: int, agent_call_id: str, generation: int = 0) -> str:
    """An agent call's journal file; a rerun of the run writes a new generation (the earlier
    ones stay as they were)."""
    folder = f"run-{run_number}" if not generation else f"run-{run_number}.g{generation}"
    return f"{JOURNAL_DIR}/{folder}/{digest(agent_call_id)[:32]}.jsonl"


def dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True, default=str).encode()


@dataclass
class StatusBoard:
    """The run's status, rewritten into the session at every agent call's start and end.

    Calls: `{call_id: {seq, agent, status, mode, depth, parent, writes, error, journal}}`
    (`journal`: the generation its journal lines are in), where status
    is `running`, `succeeded`, `failed` or `replayed` (finished in an earlier attempt) and `seq`
    is the order in which the call first started (kept across attempts)."""

    run: int
    agent: str
    mode: str
    status: str = "running"
    attempt: int = 1
    calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The run's parameters (what the top agent was given); a resume runs with the same.
    parameters: dict[str, Any] = field(default_factory=dict)
    #: The journal generation this attempt writes (raised by a rerun from an agent), and each
    #: rerun so far: {attempt, from_call}.
    generation: int = 0
    reruns: list[dict[str, Any]] = field(default_factory=list)
    #: Who runs it now and when it last said so (the lease: one process per session).
    owner: str = ""
    beat: float = 0.0

    def seq_of(self, call_id: str) -> int:
        """The call's place in starting order: its earlier one if it ran before, else the next."""
        known = self.calls.get(call_id, {}).get("seq")
        return (
            int(known)
            if known
            else 1 + max((int(c.get("seq", 0)) for c in self.calls.values()), default=0)
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "attempt": self.attempt,
            "agent": self.agent,
            "mode": self.mode,
            "status": self.status,
            "parameters": self.parameters,
            "calls": self.calls,
            "generation": self.generation,
            "reruns": self.reruns,
            "owner": self.owner,
            "beat": self.beat,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusBoard:
        return cls(
            run=int(data["run"]),
            agent=str(data["agent"]),
            mode=str(data["mode"]),
            status=str(data.get("status", "running")),
            attempt=int(data.get("attempt", 1)),
            calls=dict(data.get("calls") or {}),
            parameters=dict(data.get("parameters") or {}),
            generation=int(data.get("generation") or 0),
            reruns=list(data.get("reruns") or []),
            owner=str(data.get("owner") or ""),
            beat=float(data.get("beat") or 0.0),
        )


AGENT_STEP = "/agent."


def ancestors(call_id: str) -> list[str]:
    """The agent calls above a call, top first: `a/agent.b#1/agent.c#2` -> [`a`, `a/agent.b#1`]."""
    found, at = [], call_id.find(AGENT_STEP)
    while at != -1:
        found.append(call_id[:at])
        at = call_id.find(AGENT_STEP, at + 1)
    return found


def calls_from(calls: dict[str, dict[str, Any]], agent: str) -> tuple[str, set[str]]:
    """(the agent's first call, every call that started with it or after it); KeyError when the
    agent did not run."""
    mine = [cid for cid, c in calls.items() if c.get("agent") == agent]
    if not mine:
        raise KeyError(f"agent {agent} did not run in this session's last run")
    first = min(mine, key=lambda cid: int(calls[cid].get("seq") or 0))
    start = int(calls[first].get("seq") or 0)
    return first, {cid for cid, c in calls.items() if int(c.get("seq") or 0) >= start}


def kept_lines(text: str, stops: set[str]) -> list[str]:
    """A journal's lines up to (not including) the first whose call is in `stops`."""
    kept = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if json.loads(line)["id"] in stops:
            break
        kept.append(line)
    return kept


__all__ = [
    "JOURNAL_DIR",
    "STATUS_PATH",
    "ReplayMismatch",
    "StatusBoard",
    "ancestors",
    "calls_from",
    "digest",
    "dumps",
    "journal_path",
    "kept_lines",
]
