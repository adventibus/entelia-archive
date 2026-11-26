"""Decisions a person answers: the run waits for them and continues when given the answers.

What must hold
  * an agent answering with `PersonAnswers` stops the run when a decision has no answer: the run's
    status is `waiting` and its questions (key, agent, question, schema, default) are in
    `analysis/questions.json`;
  * resumed without the answer, it waits again; resumed with it (`answers`, by key), it continues
    past the decision and finishes, without redoing what finished before;
  * the agent reads the answers as `ctx.answers`, which it cannot change.
"""

from __future__ import annotations

import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.runtime import (
    QUESTIONS_PATH,
    RunWaiting,
    give_answers,
    read_status,
    run_agent,
)
from command_framework.testing import MemoryTools

SCHEMA = {"type": "string"}
PICKER = (
    """\
    id: picker
    writes: [pick]
    tools: [plan.pick]
    """,
    """\
    from command_framework.runtime import PersonAnswers, decide

    async def run(ctx):
        among = (await ctx.call("plan.pick"))["among"]
        question = {"id": "which", "question": "Which one?", "facts": among,
                    "schema": {"type": "string"}, "default": "a"}
        picked = await decide(ctx, question, answer=PersonAnswers(ctx))
        await ctx.write("pick", {"picked": picked})
    """,
)


def pick(_arguments: dict) -> dict:
    return {"among": ["a", "b"]}


def test_a_person_answers_and_the_run_continues(make_feature):
    import asyncio

    t = MemoryTools(handlers={"plan.pick": pick})
    feature = make_feature({"picker": PICKER})
    options = {"store": FilesStore(t), "tools": t}
    with pytest.raises(RunWaiting) as waiting:
        run_agent(feature, "picker", **options)
    (question,) = waiting.value.questions
    assert (question["key"], question["question"], question["default"]) == (
        "picker:which",
        "Which one?",
        "a",
    )
    assert json.loads(t.files[QUESTIONS_PATH]) == [question]
    assert asyncio.run(read_status(FilesStore(t)))["status"] == "waiting"
    with pytest.raises(RunWaiting):
        run_agent(feature, "picker", resume=True, **options)
    asyncio.run(give_answers(options["store"], {"picker:which": "b"}))
    run_agent(feature, "picker", resume=True, **options)
    assert json.loads(t.files["artifacts/picker/pick.json"])["payload"] == {"picked": "b"}
    assert asyncio.run(read_status(FilesStore(t)))["status"] == "succeeded"
    asked = [c for c in t.calls if c["tool"] == "pick"]
    assert len(asked) == 1  # the tool call replayed from the journal on each resume


def test_answers_cannot_be_changed_by_the_agent(make_feature):
    meddler = (
        "id: meddler\nwrites: []\n",
        'async def run(ctx):\n    ctx.answers["x"] = 1\n',
    )
    t = MemoryTools()
    with pytest.raises(Exception, match="does not support item assignment"):
        run_agent(make_feature({"meddler": meddler}), "meddler", store=FilesStore(t), tools=t)
