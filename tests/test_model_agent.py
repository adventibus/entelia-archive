"""A model-driven step defined in Python: `ModelAgent` inside `run(ctx)` in llm mode.

What must hold
  * the model is `ctx.model`; its tools are the agent's declared tools, MCP tools and agents
    alike, each called through `ctx.call`, so each call lands in the agent's trace and an agent
    the model calls runs as a child call;
  * the final answer comes back as text, or parsed JSON;
  * a tool the agent did not declare cannot be given to the model;
  * a failing call returns an error to the model instead of stopping the step;
  * llm mode without a model fails clearly;
  * the transcript keeps the prompt, the model's calls and its texts.
"""

from __future__ import annotations

import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.loop import ModelAgent, ScriptedLlm, call, say
from command_framework.runtime import AgentFailed, run_agent
from command_framework.testing import MemoryTools

SITES = (
    """\
    id: sites
    modes: [python, llm]
    writes: [count]
    tools: [geo.measure, geo.broken, agent.counter]
    """,
    """\
    import json

    from command_framework.loop import ModelAgent

    async def run(ctx):
        if ctx.agent_mode == "llm":
            agent = ModelAgent(ctx, instruction="Measure, count, then answer with JSON.")
            answer = await agent.ask_json("How big is it?")
            await ctx.workspace.write("transcript.json", json.dumps(agent.transcript))
            await ctx.write("count", answer)
            return
        await ctx.write("count", {"value": 20})
    """,
)
COUNTER = (
    """\
    id: counter
    writes: [tally]
    """,
    """\
    async def run(ctx):
        await ctx.write("tally", {"sites": ctx.arguments.get("sites", 0)})
    """,
)


def tools() -> MemoryTools:
    def broken(_arguments: dict) -> dict:
        raise RuntimeError("no map here")

    return MemoryTools(
        handlers={"geo.measure": lambda a: {"value": a.get("x", 0) * 10}, "geo.broken": broken}
    )


def test_the_model_drives_tools_and_agents(make_feature):
    feature = make_feature({"sites": SITES, "counter": COUNTER})
    model = ScriptedLlm(
        steps=[
            call("geo__broken", arguments={}),
            call("geo__measure", arguments={"x": 2}),
            call("agent__counter", arguments={"sites": 3}),
            say('```json\n{"value": 20}\n```'),
        ]
    )
    t = tools()
    results = run_agent(
        feature, "sites", store=FilesStore(t), tools=t, scenario={}, agent_mode="llm", model=model
    )
    assert json.loads(t.files["artifacts/sites/count.json"])["payload"] == {"value": 20}
    assert json.loads(t.files["artifacts/counter/tally.json"])["payload"] == {"sites": 3}
    trace = json.loads(t.files[".trace/sites.json"])
    assert [c.get("tool") or c.get("agent") for c in trace] == ["broken", "measure", "counter"]
    assert "error" in trace[0]  # the failure went back to the model, the step went on
    assert {r.agent: r.depth for r in results} == {"counter": 1, "sites": 0}
    # python mode gives the same artifact without a model
    plain = tools()
    run_agent(feature, "sites", store=FilesStore(plain), tools=plain, scenario={})
    assert json.loads(plain.files["artifacts/sites/count.json"])["payload"] == {"value": 20}


def test_llm_mode_without_a_model_fails_clearly(make_feature):
    feature = make_feature({"sites": SITES, "counter": COUNTER})
    t = tools()
    with pytest.raises(AgentFailed, match="needs a model"):
        run_agent(feature, "sites", store=FilesStore(t), tools=t, agent_mode="llm")


class _Ctx:
    """The parts of a context ModelAgent uses, for direct tests."""

    def __init__(self, agent, model, t: MemoryTools) -> None:
        self.agent, self.model, self._tools, self.calls = agent, model, t, []

    async def call(self, name: str, **arguments):
        server, _, tool = name.partition(".")
        self.calls.append(name)
        return await self._tools.call(server, tool, arguments)


def _spec(make_feature):
    from command_framework.runtime import AgentRegistry

    return AgentRegistry(make_feature({"sites": SITES, "counter": COUNTER})).get("sites")


def test_undeclared_tools_cannot_be_given_to_the_model(make_feature):
    ctx = _Ctx(_spec(make_feature), ScriptedLlm(), tools())
    with pytest.raises(ValueError, match="not declared"):
        ModelAgent(ctx, instruction="x", tools=["geo.elevation_at"])
    assert ModelAgent(ctx, instruction="x", tools=["geo.measure"]).tools == ("geo.measure",)


def test_the_transcript_keeps_prompt_calls_and_answer(make_feature):
    import asyncio

    model = ScriptedLlm(steps=[call("geo__measure", arguments={"x": 1}), say("ten")])
    ctx = _Ctx(_spec(make_feature), model, tools())
    agent = ModelAgent(ctx, instruction="Measure.")
    assert asyncio.run(agent.ask("How big?")) == "ten"
    assert agent.transcript == [
        {"role": "user", "text": "How big?"},
        {"role": "model", "tool": "geo__measure", "arguments": {"arguments": {"x": 1}}},
        {"role": "model", "text": "ten"},
    ]
    assert ctx.calls == ["geo.measure"]


def test_a_models_reasoning_is_neither_the_answer_nor_stored(make_feature):
    """Reasoning models (gpt-oss, ...) send a thought part before the answer: the answer is
    parsed without it, and neither the transcript nor the run's journal keeps it."""
    feature = make_feature({"sites": SITES, "counter": COUNTER})
    secret = "private reasoning that must not be kept"
    model = ScriptedLlm(steps=[say('{"value": 7}', thought=secret)])
    t = tools()
    run_agent(
        feature, "sites", store=FilesStore(t), tools=t, scenario={}, agent_mode="llm", model=model
    )
    assert json.loads(t.files["artifacts/sites/count.json"])["payload"] == {"value": 7}
    assert not [path for path, text in t.files.items() if secret in str(text)]
