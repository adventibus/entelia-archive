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
    DECISIONS_NEEDED,
    QUESTIONS_PATH,
    RunWaiting,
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
    from command_framework.runtime import PersonAnswers, call_deciding

    async def run(ctx):
        found = await call_deciding(ctx, "plan.pick", answer=PersonAnswers(ctx), among=["a", "b"])
        await ctx.write("pick", found)
    """,
)


def pick(arguments: dict) -> dict:
    answer = arguments.get("answers", {}).get("which")
    if answer is None:
        question = {"id": "which", "question": "Which one?", "facts": arguments["among"]}
        return {DECISIONS_NEEDED: [{**question, "schema": SCHEMA, "default": "a"}]}
    return {"picked": answer}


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
    run_agent(feature, "picker", resume=True, answers={"picker:which": "b"}, **options)
    assert json.loads(t.files["artifacts/picker/pick.json"])["payload"] == {"picked": "b"}
    assert asyncio.run(read_status(FilesStore(t)))["status"] == "succeeded"
    asked = [c for c in t.calls if c["tool"] == "pick"]
    assert len(asked) == 2  # the first ask replayed from the journal on each resume


def test_answers_cannot_be_changed_by_the_agent(make_feature):
    meddler = (
        "id: meddler\nwrites: []\n",
        'async def run(ctx):\n    ctx.answers["x"] = 1\n',
    )
    t = MemoryTools()
    with pytest.raises(Exception, match="does not support item assignment"):
        run_agent(make_feature({"meddler": meddler}), "meddler", store=FilesStore(t), tools=t)
