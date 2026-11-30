"""A model that works with tools: `LlmAgent` adds numbers with `math:add` and writes its answer
to the run's workspace with `workspace:write`. Every model turn and tool call is a durable step.

    ENTELIA_LLM_API_KEY=... entelia worker --path examples --agents assistant \
        --effects assistant --effects entelia.effects.llm --effects entelia.effects.workspace
    entelia run assistant:calc --input '{"task": "What is 1234 + 4321? Write it to answer.txt."}' --wait

The model is $ENTELIA_LLM_MODEL (default openai/gpt-oss-20b on OpenRouter).
"""

from __future__ import annotations

from entelia import effect
from entelia.agents.llm import LlmAgent


@effect("math:add", policy="read_only", version="1.0.0")
def add(a: float, b: float) -> float:
    """Add two numbers exactly."""
    return a + b


class Calculator(LlmAgent):
    name = "assistant:calc"
    version = "1.0.0"
    tools = ["math:add", "workspace:write"]
    workspace = "write"
    instructions = (
        "You solve arithmetic with the math__add tool (never in your head), then write the final "
        "number to the file the user names with workspace__write, then answer in one short sentence."
    )
    max_turns = 8
