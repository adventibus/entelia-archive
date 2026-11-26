"""Episodes: a finished run read back as one record per agent call, for evaluation and training.

    for episode in await read_episodes(store):     # the session's last run
        episode["agent"], episode["steps"], episode["decisions"]

An episode is what one agent call was given, did and produced, from the status board and the
journal (nothing else is kept for it):

    call_id, agent, mode, parent, status, error   from the status board
    arguments                                     what its caller passed (the run's parameters
                                                  for the top agent)
    steps                                         every journaled effect, in order: tool and agent
                                                  calls, reads, model turns (name, arguments,
                                                  result)
    decisions                                     each question a tool asked, with the answer the
                                                  next call of that tool gave it
    writes                                        artifact type -> path

Only finished effects are journaled, so a failed call's last attempt is not in its steps. A
model's reasoning is never in the journal, so never in an episode.
"""

from __future__ import annotations

import json
from typing import Any

from .decisions import questions_in
from .durable import journal_path
from .runner import Store, read_status


def decisions_of(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each question asked in `steps`, with the answer the next call of the same tool gave."""
    found = []
    for index, step in enumerate(steps):
        for question in questions_in(step.get("result")):
            later = (s for s in steps[index + 1 :] if s["name"] == step["name"])
            answer_step = next(later, None)
            answers = (answer_step or {}).get("arguments", {}).get("answers", {})
            found.append(
                {
                    "tool": step["name"],
                    **question,
                    "answered": question["id"] in answers,
                    "answer": answers.get(question["id"]),
                }
            )
    return found


async def _journal(store: Store, run: int, call_id: str) -> list[dict[str, Any]]:
    path = journal_path(run, call_id)
    if not await store.exists(path):
        return []
    text = (await store.get(path)).decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


async def read_episodes(store: Store) -> list[dict[str, Any]]:
    """The episodes of the session's last run, in the order the calls started."""
    board = await read_status(store)
    if board is None:
        return []
    calls = sorted(board["calls"].items(), key=lambda item: int(item[1].get("seq", 0)))
    journals = {call_id: await _journal(store, int(board["run"]), call_id) for call_id, _ in calls}
    given = {step["id"]: step.get("arguments", {}) for steps in journals.values() for step in steps}
    episodes = []
    for call_id, call in calls:
        steps = [
            {"name": s["name"], "arguments": s.get("arguments", {}), "result": s.get("result")}
            for s in journals[call_id]
        ]
        episodes.append(
            {
                "call_id": call_id,
                "agent": call["agent"],
                "mode": call.get("mode"),
                "parent": call.get("parent"),
                "status": call.get("status"),
                "error": call.get("error"),
                "arguments": (
                    given.get(call_id, {}) if call.get("parent") else board.get("parameters", {})
                ),
                "steps": steps,
                "decisions": decisions_of(steps),
                "writes": call.get("writes", {}),
            }
        )
    return episodes


__all__ = ["decisions_of", "read_episodes"]
