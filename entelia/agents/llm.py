"""`LlmAgent`: a model that works by calling effects as tools (extra `agent-llm`).

    class Researcher(LlmAgent):
        name = "research:assistant"
        version = "1.0.0"
        tools = ["search:query", "workspace:write"]     # effects offered to the model
        instructions = "You research a topic and write notes/summary.md."
        model = "openai/gpt-oss-20b"                     # or $ENTELIA_LLM_MODEL
        max_turns = 12

    run input: {"task": "...", "messages": [...]?}  ->  result: {"answer", "turns", "usage"}

Every model turn and every tool call is a durable step through the engine: `think` asks the model
(`llm:generate`), `act` carries out the tool calls it chose, one effect each, and the loop goes
back to `think`. A crash resumes at the last committed turn; a committed reply or tool result is
never asked again, and each tool call keeps its key across retries (the turn and the call id),
so a non-repeatable tool is not repeated.

Skills are named texts added to the instructions (`skills = {"style": "..."}`); the model's own
reasoning is not kept, only its messages and the tool results.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

from ..agent import Agent, Done, state
from ..effect import EffectError
from ..effects.llm import tool_name

GENERATE = "llm:generate"
MAX_TOOL_RESULT = 20_000


class LlmAgent(Agent):
    start = "think"
    tools: ClassVar[list[str]] = []
    instructions: ClassVar[str] = "You are a careful assistant. Use the tools when they help."
    skills: ClassVar[dict[str, str]] = {}
    model: ClassVar[str | None] = None
    temperature: ClassVar[float | None] = None
    max_turns: ClassVar[int] = 12
    input_schema = {
        "type": "object",
        "properties": {"task": {"type": "string"}, "messages": {"type": "array"}},
    }

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.requires = {
            GENERATE: "^1",
            **{t: "*" for t in cls.tools},
            **dict(cls.__dict__.get("requires", {})),
        }

    # ---- the prompt -------------------------------------------------------------------------
    @classmethod
    def system(cls) -> str:
        parts = [cls.instructions.strip()]
        for name, text in cls.skills.items():
            parts.append(f"## Skill: {name}\n{text.strip()}")
        return "\n\n".join(parts)

    @classmethod
    def offered(cls, specs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """The tools, as the model sees them, from the engine's effect specs."""
        found = []
        for name in cls.tools:
            spec = specs.get(name)
            if spec is None:
                continue  # an optional tool this run does not have
            found.append({"type": "function", "function": {
                "name": tool_name(name), "description": spec.get("description") or name,
                "parameters": spec.get("input_schema") or {"type": "object"}}})  # fmt: skip
        return found

    # ---- the loop ---------------------------------------------------------------------------
    @state
    async def think(self, ctx, data):
        if "messages" not in data:
            given = list(ctx.input.get("messages") or [])
            if ctx.input.get("task"):
                given.append({"role": "user", "content": ctx.input["task"]})
            data["messages"] = [{"role": "system", "content": self.system()}, *given]
            data["turns"] = 0
            data["usage"] = {}
        if data["turns"] >= self.max_turns:
            return Done(
                {
                    "answer": None,
                    "stopped": "max_turns",
                    "turns": data["turns"],
                    "usage": data["usage"],
                }
            )
        arguments: dict[str, Any] = {"messages": data["messages"]}
        tools = self.offered(ctx.specs)
        if tools:
            arguments["tools"] = tools
        if self.model:
            arguments["model"] = self.model
        if self.temperature is not None:
            arguments["temperature"] = self.temperature
        reply = await ctx.effect(GENERATE, call=f"turn-{data['turns']}", **arguments)
        data["turns"] += 1
        for k, v in (reply.get("usage") or {}).items():
            if isinstance(v, int | float):
                data["usage"][k] = data["usage"].get(k, 0) + v
        message: dict[str, Any] = {"role": "assistant", "content": reply.get("content")}
        calls = reply.get("tool_calls") or []
        if calls:
            message["tool_calls"] = [
                {"id": c["id"] or f"t{data['turns']}-{n}", "type": "function",
                 "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}}
                for n, c in enumerate(calls)
            ]  # fmt: skip
            data["messages"].append(message)
            return "act"
        data["messages"].append(message)
        return Done(
            {"answer": reply.get("content"), "turns": data["turns"], "usage": data["usage"]}
        )

    @state
    async def act(self, ctx, data):
        names = {tool_name(t): t for t in self.tools}
        last = data["messages"][-1]
        for call in last.get("tool_calls") or []:
            function = call["function"]
            effect = names.get(function["name"])
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = None
            if effect is None:
                content = json.dumps({"error": f"no tool {function['name']}"})
            elif not isinstance(arguments, dict):
                content = json.dumps({"error": "the arguments are not a JSON object"})
            else:
                try:
                    result = await ctx.effect(
                        effect, call=f"turn-{data['turns']}:{call['id']}", **arguments
                    )
                    content = (
                        result
                        if isinstance(result, str)
                        else json.dumps(result, ensure_ascii=False)
                    )
                except EffectError as exc:
                    if exc.kind in ("blocked", "indeterminate"):
                        raise  # the step cannot go on: an operator resolves the call
                    content = json.dumps({"error": str(exc), "class": exc.kind})
            if len(content) > MAX_TOOL_RESULT:
                content = (
                    content[:MAX_TOOL_RESULT]
                    + f"... ({len(content) - MAX_TOOL_RESULT} more characters)"
                )
            data["messages"].append(
                {"role": "tool", "tool_call_id": call["id"], "content": content}
            )
        return "think"


__all__ = ["GENERATE", "LlmAgent"]
