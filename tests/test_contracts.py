"""Output contracts: what an agent writes meets its type's contract, or is not written.

What must hold
  * with contracts, a payload that breaks its type's contract is refused before it is written,
    and the agent call fails saying why;
  * a payload that meets it is written; a type without a contract is not checked;
  * a model writing through `write_output` gets the refusal back and can write again;
  * the contracts come from the `artifacts` tools (`ArtifactContracts`), the types read once.
"""

from __future__ import annotations

import json

import pytest

from command_framework.adapters import ArtifactContracts, FilesStore
from command_framework.loop import ScriptedLlm, call, say
from command_framework.runtime import AgentFailed, run_agent
from command_framework.testing import MemoryTools

COUNTER = (
    """\
    id: counter
    modes: [python, llm]
    writes: [count, note]
    """,
    """\
    from command_framework.loop import ModelAgent

    async def run(ctx):
        if ctx.agent_mode == "llm":
            await ModelAgent(ctx, instruction="Count.").ask("Count and write it.")
            return
        await ctx.write("note", {"anything": True})
        await ctx.write("count", ctx.parameters["count"])
    """,
)


def tools() -> MemoryTools:
    """The `artifacts` tools for one type, `count`, whose payload needs an integer `n`."""

    def validate(arguments: dict) -> dict:
        value = arguments["value"]
        errors = [] if isinstance(value.get("n"), int) else ["n: must be an integer"]
        return {"ok": not errors, "type": arguments["type"], "errors": errors}

    return MemoryTools(
        handlers={
            "artifacts.types_list": lambda _a: {"types": [{"name": "count"}]},
            "artifacts.validate": validate,
        }
    )


def run(make_feature, t, **options):
    feature = make_feature({"counter": COUNTER})
    return run_agent(
        feature, "counter", store=FilesStore(t), tools=t, contracts=ArtifactContracts(t), **options
    )


def test_a_broken_payload_is_refused_and_not_written(make_feature):
    t = tools()
    with pytest.raises(AgentFailed, match="count does not meet its contract: n: must be"):
        run(make_feature, t, parameters={"count": {"n": "three"}})
    assert "artifacts/counter/count.json" not in t.files
    assert "artifacts/counter/note.json" in t.files  # no contract, not checked


def test_a_payload_that_meets_it_is_written_and_types_are_read_once(make_feature):
    t = tools()
    run(make_feature, t, parameters={"count": {"n": 3}})
    assert json.loads(t.files["artifacts/counter/count.json"])["payload"] == {"n": 3}
    assert [c["tool"] for c in t.calls if c["server"] == "artifacts"] == ["types_list", "validate"]


def test_a_model_gets_the_refusal_back_and_writes_again(make_feature):
    steps = [
        call("write_output", artifact_type="count", payload={"n": "3"}),
        call("write_output", artifact_type="count", payload={"n": 3}),
        say("Written."),
    ]
    answers: list[dict] = []

    def step(request) -> dict:
        """The next step after as many tool answers as the conversation holds."""
        answers[:] = [
            p.function_response.response
            for c in request.contents
            for p in c.parts or []
            if p.function_response is not None
        ]
        return steps[len(answers)]

    t = tools()
    run(make_feature, t, agent_mode="llm", model=ScriptedLlm(step_fn=step))
    assert json.loads(t.files["artifacts/counter/count.json"])["payload"] == {"n": 3}
    assert "does not meet its contract" in answers[0]["error"]


def test_without_contracts_nothing_is_checked(make_feature):
    t = MemoryTools()
    feature = make_feature({"counter": COUNTER})
    run_agent(feature, "counter", store=FilesStore(t), tools=t, parameters={"count": {"n": "x"}})
    assert json.loads(t.files["artifacts/counter/count.json"])["payload"] == {"n": "x"}
