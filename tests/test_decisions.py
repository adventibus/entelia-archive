"""Answering a tool's decisions (`call_deciding`, `ModelAnswers`).

What must hold
  * a tool's questions are answered and the tool called again with every answer so far, until it
    returns its result; a tool that asks nothing is one plain call;
  * python mode answers with the tool's defaults; a model answers one question at a time, without
    tools, and an unusable answer (not JSON, outside the schema) falls back to the default and is
    counted;
  * an answer the tool rejects is replaced by the default once; a rejected default fails;
  * each round is an ordinary journaled tool call, so the answers are in the agent's trace.
"""

from __future__ import annotations

import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, say
from command_framework.runtime import DECISIONS_NEEDED, AgentFailed, run_agent
from command_framework.testing import MemoryTools

PICK = {"type": "object", "required": ["pick"], "properties": {"pick": {"type": "integer"}}}

PLANNER = (
    """\
    id: planner
    modes: [python, llm]
    writes: [plan]
    tools: [plan.rank, plan.plain]
    """,
    """\
    from command_framework.loop import ModelAnswers
    from command_framework.runtime import by_default, call_deciding

    async def run(ctx):
        answer = ModelAnswers(ctx) if ctx.agent_mode == "llm" else by_default
        ranked = await call_deciding(ctx, "plan.rank", answer=answer, values=[3, 1, 2])
        plain = await call_deciding(ctx, "plan.plain")
        fallbacks = getattr(answer, "fallbacks", [])
        await ctx.write("plan", {**ranked, **plain, "fallbacks": fallbacks})
    """,
)


def rank(arguments: dict) -> dict:
    """Asks which value goes first, then why; rejects a pick that is not one of the values."""
    answers, values = arguments.get("answers", {}), sorted(arguments["values"])
    first = answers.get("first")
    if first is None or first.get("pick") not in values:
        rejected = {"rejected": "not one of the values"} if first is not None else {}
        question = {"question": "Which first?", "facts": {"values": values}, "schema": PICK}
        default = {"pick": values[0] if arguments.get("good_default", True) else 99}
        return {DECISIONS_NEEDED: [{"id": "first", **question, "default": default, **rejected}]}
    if "why" not in answers:
        schema = {"type": "string"}
        question = {"id": "why", "question": "Why?", "facts": {}, "schema": schema}
        return {DECISIONS_NEEDED: [{**question, "default": "smallest"}]}
    return {"first": first["pick"], "why": answers["why"]}


def tools(**rank_options) -> MemoryTools:
    return MemoryTools(
        handlers={
            "plan.rank": lambda a: rank({**a, **rank_options}),
            "plan.plain": lambda _a: {"plain": True},
        }
    )


def run(make_feature, t, **options) -> dict:
    run_agent(
        make_feature({"planner": PLANNER}), "planner", store=FilesStore(t), tools=t, **options
    )
    return json.loads(t.files["artifacts/planner/plan.json"])["payload"]


def test_python_mode_answers_with_the_defaults(make_feature):
    t = tools()
    plan = run(make_feature, t)
    assert plan == {"first": 1, "why": "smallest", "plain": True, "fallbacks": []}
    rounds = [c["arguments"].get("answers", {}) for c in t.calls if c["tool"] == "rank"]
    assert rounds == [{}, {"first": {"pick": 1}}, {"first": {"pick": 1}, "why": "smallest"}]
    assert [c["tool"] for c in t.calls if c["tool"] == "plain"] == ["plain"]
    trace = json.loads(t.files[".trace/planner.json"])
    assert trace[-2]["arguments"]["answers"] == {"first": {"pick": 1}, "why": "smallest"}


def test_a_model_answers_and_unusable_answers_fall_back(make_feature):
    model = ScriptedLlm(steps=[say('{"pick": 3}'), say("not json at all")])
    plan = run(make_feature, tools(), agent_mode="llm", model=model)
    assert plan == {"first": 3, "why": "smallest", "plain": True, "fallbacks": ["why"]}


def test_a_rejected_answer_is_replaced_by_the_default(make_feature):
    model = ScriptedLlm(steps=[say('{"pick": 7}'), say('"it is small"')])
    plan = run(make_feature, tools(), agent_mode="llm", model=model)
    assert (plan["first"], plan["why"]) == (1, "it is small")


def test_a_rejected_default_fails(make_feature):
    with pytest.raises(AgentFailed, match="default for first was rejected"):
        run(make_feature, tools(good_default=False))
