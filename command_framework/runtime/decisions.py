"""An agent's decisions: each one asked of an answerer and journaled with its answer.

    answer = await decide(ctx, question)                              # the default
    answer = await decide(ctx, question, answer=ModelAnswers(ctx))    # the agent's model
    answer = await decide(ctx, question, answer=PersonAnswers(ctx))   # a person (the run waits)

A question is `{"id", "question", "facts", "schema", "default"}` (and, for a model, the agent's
`instruction`). The agent forms it from the facts its tools gave and checks the answer itself;
tools never ask. Every decision is a journaled effect named `decision`, with the question as its
arguments (the instruction left out) and the answer as its result: it replays on resume, and the
run's episodes list it (`episodes.decisions_of`).

An answerer is `async (question) -> answer`: `by_default` takes the question's default;
`command_framework.loop.ModelAnswers` asks the agent's model, without tools; `PersonAnswers` asks
a person: the run stops (`waiting`), the questions are written to `analysis/questions.json`, and a
resume given the answers (`run_agent(..., resume=True, answers=...)`, read by the agent as
`ctx.answers`) continues past them. With the run parameter `answer_timeout_s`, a question still
unanswered that long after it was first asked takes its default when the run is resumed.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

#: The journal name of a decision.
DECISION = "decision"
#: The run parameter: seconds a person has to answer before the default is taken (on resume).
ANSWER_TIMEOUT = "answer_timeout_s"

Answerer = Callable[[dict[str, Any]], Awaitable[Any]]


class AwaitingAnswer(RuntimeError):
    """A decision only a person can answer, not answered yet: the run stops and waits."""

    def __init__(self, key: str, agent: str, question: dict[str, Any]) -> None:
        super().__init__(f"waiting for an answer to {key}")
        self.key, self.agent, self.question = key, agent, question

    def pending(self) -> dict[str, Any]:
        """The question as the person sees it: answer it under `key`."""
        return {"key": self.key, "agent": self.agent, **self.question}


class PersonAnswers:
    """`await answers(question)`: the person's answer given to this attempt (`ctx.answers`, by
    `<agent>:<decision id>`); the default once the run's `answer_timeout_s` has passed since the
    question was first asked; else the run stops waiting for it."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    async def __call__(self, question: dict[str, Any]) -> Any:
        key = f"{self.ctx.agent.id}:{question['id']}"
        if key in self.ctx.answers:
            return self.ctx.answers[key]
        timeout = self.ctx.parameters.get(ANSWER_TIMEOUT)
        asked = self.ctx.asked_at(key)
        if timeout is not None and asked is not None and time.time() - asked >= float(timeout):
            return question["default"]
        raise AwaitingAnswer(key, self.ctx.agent.id, question)


async def by_default(question: dict[str, Any]) -> Any:
    """The tool's own default answer."""
    return question["default"]


async def decide(ctx: Any, question: dict[str, Any], *, answer: Answerer | None = None) -> Any:
    """The answerer's answer to one of this agent's questions (its default without one),
    journaled as a `decision`."""
    asked = answer or by_default
    recorded = {k: v for k, v in question.items() if k != "instruction"}

    async def produce() -> dict[str, Any]:
        return {"answer": await asked(question)}

    found, _replayed = await ctx.recorded(DECISION, recorded, produce)
    return found["answer"]


__all__ = [
    "ANSWER_TIMEOUT",
    "DECISION",
    "Answerer",
    "AwaitingAnswer",
    "PersonAnswers",
    "by_default",
    "decide",
]
