"""An agent's decisions (`decide`, `ModelAnswers`).

What must hold
  * a decision is answered by its answerer: the question's default in python mode (`by_default`),
    the agent's model in llm mode, one question at a time and without tools; an unusable model
    answer (not JSON, outside the schema) falls back to the default and is counted;
  * every decision is a journaled effect named `decision`: the question (without the
    instruction) as its arguments and the answer as its result, read back in the run's episodes;
  * a resumed run replays its decisions from the journal: the model is not asked again.
"""

from __future__ import annotations

import asyncio
import json

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, say
from command_framework.runtime import read_episodes, run_agent
from command_framework.testing import MemoryTools

PICK = {"type": "object", "required": ["pick"], "properties": {"pick": {"type": "integer"}}}

PLANNER = (
    """\
    id: planner
    modes: [python, llm]
    writes: [plan]
    tools: [plan.values]
    """,
    """\
    from command_framework.loop import ModelAnswers
    from command_framework.runtime import by_default, decide

    PICK = {"type": "object", "required": ["pick"], "properties": {"pick": {"type": "integer"}}}

    async def run(ctx):
        answer = ModelAnswers(ctx) if ctx.agent_mode == "llm" else by_default
        values = (await ctx.call("plan.values"))["values"]
        first = await decide(
            ctx,
            {"id": "first", "question": "Which first?", "facts": {"values": values},
             "schema": PICK, "default": {"pick": values[0]}, "instruction": "Pick well."},
            answer=answer,
        )
        why = await decide(
            ctx,
            {"id": "why", "question": "Why?", "facts": {}, "schema": {"type": "string"},
             "default": "smallest"},
            answer=answer,
        )
        fallbacks = getattr(answer, "fallbacks", [])
        await ctx.write("plan", {"first": first["pick"], "why": why, "fallbacks": fallbacks})
    """,
)


def tools() -> MemoryTools:
    return MemoryTools(handlers={"plan.values": lambda _a: {"values": [1, 2, 3]}})


def run(make_feature, t, **options) -> dict:
    run_agent(
        make_feature({"planner": PLANNER}), "planner", store=FilesStore(t), tools=t, **options
    )
    return json.loads(t.files["artifacts/planner/plan.json"])["payload"]


def test_python_mode_answers_with_the_defaults_and_journals_them(make_feature):
    t = tools()
    assert run(make_feature, t) == {"first": 1, "why": "smallest", "fallbacks": []}
    (episode,) = asyncio.run(read_episodes(FilesStore(t)))
    decided = episode["decisions"]
    answered = [(d["id"], d["answer"]) for d in decided]
    assert answered == [("first", {"pick": 1}), ("why", "smallest")]
    assert "instruction" not in decided[0]


def test_a_model_answers_and_unusable_answers_fall_back(make_feature):
    model = ScriptedLlm(steps=[say('{"pick": 3}'), say("not json at all")])
    plan = run(make_feature, tools(), agent_mode="llm", model=model)
    assert plan == {"first": 3, "why": "smallest", "fallbacks": ["why"]}


def test_a_resumed_run_replays_its_decisions(make_feature):
    t = tools()
    model = ScriptedLlm(steps=[say('{"pick": 2}'), say('"it is in the middle"')])
    run(make_feature, t, agent_mode="llm", model=model)
    again = ScriptedLlm(steps=[])  # asking it would fail: the decisions come from the journal
    plan = run(make_feature, t, agent_mode="llm", model=again, resume=True)
    assert (plan["first"], plan["why"]) == (2, "it is in the middle")
