"""A model answering a tool's decisions: the answerer for `call_deciding` in llm mode.

    answers = ModelAnswers(ctx)
    result = await call_deciding(ctx, "plan.courses", answer=answers, area="north")
    answers.fallbacks        # ids answered with the default: the model's answer was unusable

The model gets one question at a time, without tools: the question, its facts and the answer's
JSON Schema; it answers with JSON. A question that carries its asker's `instruction` is answered
under that instruction instead of the general one. An answer that is not JSON or does not match
the schema is replaced by the question's default and the decision id is kept in `fallbacks`.
"""

from __future__ import annotations

import json
from typing import Any

import jsonschema

from .model_agent import ModelAgent

INSTRUCTION = """\
You answer one decision at a time. Decide from the facts given, and answer with JSON only, matching
the schema given.
"""


def decision_prompt(question: dict[str, Any]) -> str:
    parts = [str(question["question"])]
    if question.get("facts"):
        facts = json.dumps(question["facts"], ensure_ascii=False, sort_keys=True)
        parts.append("Facts:\n" + facts)
    schema = json.dumps(question["schema"], ensure_ascii=False, sort_keys=True)
    parts.append("Answer schema:\n" + schema)
    return "\n\n".join(parts)


class ModelAnswers:
    """`await answers(question)`: the agent's model's answer, or the default when unusable."""

    def __init__(self, ctx: Any, instruction: str = INSTRUCTION) -> None:
        self.ctx = ctx
        self.instruction = instruction
        self.fallbacks: list[str] = []

    async def __call__(self, question: dict[str, Any]) -> Any:
        instruction = str(question.get("instruction") or "") or self.instruction
        agent = ModelAgent(
            self.ctx, instruction=instruction, tools=[], builtins=False, name="decide"
        )
        try:
            answer = await agent.ask_json(decision_prompt(question))
            jsonschema.validate(answer, question["schema"])
        except (ValueError, jsonschema.ValidationError):
            self.fallbacks.append(str(question["id"]))
            return question["default"]
        return answer


__all__ = ["INSTRUCTION", "ModelAnswers", "decision_prompt"]
