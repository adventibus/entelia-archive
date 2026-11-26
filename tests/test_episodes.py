"""Episodes: a finished run read back from the status board and the journal, one per agent call.

What must hold
  * one episode per agent call, in starting order, with its mode, parent, status and writes;
  * its arguments: the run's parameters for the top agent, what the caller passed for a child;
  * its steps: every finished effect in order, with arguments and result; a model turn shows the
    instruction once in full (then by hash) and the prompt it started from;
  * its decisions: each question a tool asked, with the answer given back to it;
  * a model's reasoning is in no episode.
"""

from __future__ import annotations

import asyncio

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, say
from command_framework.runtime import DECISIONS_NEEDED, read_episodes, run_agent
from command_framework.testing import MemoryTools

SCHEMA = {"type": "string"}
BOSS = (
    """\
    id: boss
    tools: [agent.picker]
    writes: []
    """,
    """\
    async def run(ctx):
        await ctx.call("agent.picker", among=ctx.parameters["among"])
    """,
)
PICKER = (
    """\
    id: picker
    modes: [llm]
    writes: [pick]
    tools: [plan.pick]
    """,
    """\
    from command_framework.loop import ModelAnswers
    from command_framework.runtime import call_deciding

    async def run(ctx):
        found = await call_deciding(
            ctx, "plan.pick", answer=ModelAnswers(ctx), among=ctx.arguments["among"]
        )
        await ctx.write("pick", found)
    """,
)


def pick(arguments: dict) -> dict:
    answer = arguments.get("answers", {}).get("which")
    if answer is None:
        question = {"id": "which", "question": "Which one?", "facts": arguments["among"]}
        return {DECISIONS_NEEDED: [{**question, "schema": SCHEMA, "default": "a"}]}
    return {"picked": answer}


def test_a_run_reads_back_as_episodes(make_feature):
    secret = "private reasoning"
    t = MemoryTools(handlers={"plan.pick": pick})
    feature = make_feature({"boss": BOSS, "picker": PICKER})
    model = ScriptedLlm(steps=[say('"b"', thought=secret)])
    run_agent(
        feature,
        "boss",
        store=FilesStore(t),
        tools=t,
        parameters={"among": ["a", "b"]},
        agent_mode="llm",
        model=model,
    )
    boss, picker = asyncio.run(read_episodes(FilesStore(t)))
    assert (boss["agent"], boss["parent"], boss["arguments"]) == (
        "boss",
        None,
        {"among": ["a", "b"]},
    )
    assert [s["name"] for s in boss["steps"]] == ["agent.picker"]
    assert (picker["agent"], picker["parent"], picker["mode"]) == ("picker", "boss", "llm")
    assert picker["arguments"] == {"among": ["a", "b"]}
    assert [s["name"] for s in picker["steps"]] == ["plan.pick", "model", "plan.pick"]
    turn = picker["steps"][1]["arguments"]
    assert turn["instruction"].startswith("You answer one decision at a time.")
    assert turn["prompt"].startswith("Which one?")
    assert picker["decisions"] == [
        {
            "tool": "plan.pick",
            "id": "which",
            "question": "Which one?",
            "facts": ["a", "b"],
            "schema": SCHEMA,
            "default": "a",
            "answered": True,
            "answer": "b",
        }
    ]
    assert picker["writes"] == {"pick": "artifacts/picker/pick.json"}
    assert secret not in str([boss, picker])
