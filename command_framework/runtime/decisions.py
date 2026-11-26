"""Answering a tool's decisions: call, answer what it asks, call again, until it gives a result.

A tool with decision points ends a call with questions instead of a result:

    {"decisions_needed": [{"id", "question", "facts", "schema", "default", "rejected"?}]}

`call_deciding` is `ctx.call` for such a tool: it answers each question with an answerer and
calls again with all answers so far, until the tool returns its result.

    result = await call_deciding(ctx, "plan.courses", area="north")                  # defaults
    result = await call_deciding(ctx, "plan.courses", answer=ModelAnswers(ctx), area="north")

An answerer is `async (question) -> answer`: `by_default` takes the tool's default (what it would
take with no one to ask); `command_framework.loop.ModelAnswers` asks the agent's model, without
tools; `PersonAnswers` asks a person: the run stops (`waiting`), the questions are written to
`analysis/questions.json`, and a resume given the answers (`run_agent(..., resume=True,
answers=...)`, read by the agent as `ctx.answers`) continues past them. An answer the tool rejects
is replaced by the default once; a rejected default fails.
Every call, with its answers, is journaled and traced like any `ctx.call`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: The key of a tool result that asks instead of answering (see the server kit's `decisions`).
DECISIONS_NEEDED = "decisions_needed"
#: More rounds than this means the tool keeps asking: a loop, not a calculation.
MAX_ROUNDS = 64

Answerer = Callable[[dict[str, Any]], Awaitable[Any]]


class DecisionFailed(RuntimeError):
    """A tool kept rejecting answers, or kept asking."""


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
    `<agent>:<decision id>`), else the run stops waiting for it."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    async def __call__(self, question: dict[str, Any]) -> Any:
        key = f"{self.ctx.agent.id}:{question['id']}"
        if key in self.ctx.answers:
            return self.ctx.answers[key]
        raise AwaitingAnswer(key, self.ctx.agent.id, question)


async def by_default(question: dict[str, Any]) -> Any:
    """The tool's own default answer."""
    return question["default"]


def questions_in(result: Any) -> list[dict[str, Any]]:
    """The questions a tool result asks (none for a result)."""
    if isinstance(result, dict) and isinstance(result.get(DECISIONS_NEEDED), list):
        return list(result[DECISIONS_NEEDED])
    return []


async def call_deciding(
    ctx: Any, name: str, /, *, answer: Answerer = by_default, **arguments: Any
) -> Any:
    """`ctx.call(name, **arguments)`, answering the tool's decisions until it gives a result."""
    answers: dict[str, Any] = dict(arguments.pop("answers", None) or {})
    for _ in range(MAX_ROUNDS):
        given = {"answers": dict(answers)} if answers else {}  # each round keeps its own answers
        result = await ctx.call(name, **arguments, **given)
        asked = questions_in(result)
        if not asked:
            return result
        for question in asked:
            key = question["id"]
            if not question.get("rejected"):
                answers[key] = await answer(question)
            elif answers.get(key) != question["default"]:
                answers[key] = question["default"]
            else:
                raise DecisionFailed(f"{name}: the default for {key} was rejected too")
    raise DecisionFailed(f"{name} asked more than {MAX_ROUNDS} rounds of decisions")


__all__ = [
    "DECISIONS_NEEDED",
    "Answerer",
    "AwaitingAnswer",
    "DecisionFailed",
    "PersonAnswers",
    "by_default",
    "call_deciding",
    "questions_in",
]
