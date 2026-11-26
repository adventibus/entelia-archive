"""Agents calling tools and agents: one kind of agent, async calls, one session.

What must hold
  * `await ctx.call("server.tool")` reaches the tools; `await ctx.call("agent.<id>")` runs that
    agent as a child call on the same session and returns what it wrote;
  * children can run together (`asyncio.TaskGroup`); a child's failure is raised where awaited;
  * a synchronous `def run(ctx)` works the same way, with blocking methods;
  * `ctx.input(type)` reads what some agent wrote; the session keeps the index of writers, the
    state and each agent's trace (its own calls, child calls included);
  * everything an agent reads, writes or calls is checked against its agent.yaml;
  * the run's mode is a request each agent takes if it declares it; an unknown mode is refused;
  * an agent cannot call itself (directly or through others);
  * the registry reports unknown agents, call cycles and reads nobody writes;
  * the files store reads and writes in parts.
"""

from __future__ import annotations

import json

import pytest

from command_framework.adapters import FilesStore
from command_framework.adapters import files_store as files_store_module
from command_framework.runtime import (
    AgentFailed,
    AgentRegistry,
    ModeNotSupported,
    NotDeclared,
    run_agent,
)
from command_framework.testing import MemoryTools


def measure(arguments: dict) -> dict:
    return {"value": arguments.get("x", 0) * 10}


def tools() -> MemoryTools:
    return MemoryTools(handlers={"geo.measure": measure})


def payload(t: MemoryTools, agent: str, kind: str) -> dict:
    return json.loads(t.files[f"artifacts/{agent}/{kind}.json"])["payload"]


COUNT = (
    """\
    id: count
    writes: [count]
    tools: [geo.measure]
    """,
    """\
    async def run(ctx):
        n = len(ctx.scenario["objects"])
        got = await ctx.call("geo.measure", x=n, name="an argument called name")
        await ctx.write("count", {"n": n, "scaled": got["value"]})
        await ctx.record_state({"objects": n})
    """,
)
DOUBLE = (
    """\
    id: double
    reads: [count]
    writes: [double]
    """,
    """\
    async def run(ctx):
        count = (await ctx.input("count")).payload
        await ctx.write("double", {"twice": count["scaled"] * 2})
    """,
)
SQUARE = (
    """\
    id: square
    reads: [count]
    writes: [square]
    """,
    """\
    def run(ctx):                                  # synchronous: blocking methods
        count = ctx.input("count").payload
        ctx.write("square", {"squared": count["n"] ** 2})
    """,
)
REPORT = (
    """\
    id: report
    writes: []
    tools: [agent.count, agent.double, agent.square]
    """,
    """\
    import asyncio

    async def run(ctx):
        first = await ctx.call("agent.count")
        assert first["writes"] == {"count": "artifacts/count/count.json"}
        async with asyncio.TaskGroup() as group:   # the two children run together
            group.create_task(ctx.call("agent.double"))
            group.create_task(ctx.call("agent.square"))
    """,
)


def test_an_agent_calls_agents_and_tools_on_one_session(make_feature):
    feature = make_feature({"count": COUNT, "double": DOUBLE, "square": SQUARE, "report": REPORT})
    t = tools()
    results = run_agent(
        feature, "report", store=FilesStore(t), tools=t, scenario={"objects": [1, 2, 3]}
    )
    assert payload(t, "count", "count") == {"n": 3, "scaled": 30}
    assert payload(t, "double", "double") == {"twice": 60}
    assert payload(t, "square", "square") == {"squared": 9}
    assert {r.agent: r.depth for r in results} == {
        "count": 1,
        "double": 1,
        "square": 1,
        "report": 0,
    }
    assert results[-1].agent == "report" and all(r.status == "succeeded" for r in results)
    index = json.loads(t.files["analysis/artifacts.json"])
    assert index == {
        "count": "artifacts/count/count.json",
        "double": "artifacts/double/double.json",
        "square": "artifacts/square/square.json",
    }
    entry = json.loads(t.files["analysis/state.json"])["stages"]["count"]
    assert entry["objects"] == 3  # what the agent added
    assert entry["artifact_types"] == ["count"] and "summary" in entry  # what the runtime recorded
    count_trace = json.loads(t.files[".trace/count.json"])
    assert [c["tool"] for c in count_trace] == ["measure"]
    report_trace = json.loads(t.files[".trace/report.json"])
    assert sorted(c["agent"] for c in report_trace) == ["count", "double", "square"]


FAILING_CHILD = (
    """\
    id: broken
    writes: []
    """,
    """\
    async def run(ctx):
        raise ValueError("no such thing")
    """,
)
CATCHING_PARENT = (
    """\
    id: careful
    writes: [outcome]
    tools: [agent.broken]
    """,
    """\
    from command_framework.runtime import AgentFailed

    async def run(ctx):
        try:
            await ctx.call("agent.broken")
        except AgentFailed as failure:
            await ctx.write("outcome", {"caught": failure.agent_id})
    """,
)


def test_a_childs_failure_is_raised_where_it_is_awaited(make_feature):
    feature = make_feature({"broken": FAILING_CHILD, "careful": CATCHING_PARENT})
    t = tools()
    results = run_agent(feature, "careful", store=FilesStore(t), tools=t, scenario={})
    assert payload(t, "careful", "outcome") == {"caught": "broken"}
    assert [(r.agent, r.status) for r in results] == [
        ("broken", "failed"),
        ("careful", "succeeded"),
    ]
    with pytest.raises(AgentFailed, match="no such thing"):
        run_agent(feature, "broken", store=FilesStore(t), tools=t, scenario={})


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ('await ctx.call("geo.elevation_at")', "did not declare geo.elevation_at"),
        ('await ctx.call("agent.other")', "did not declare agent.other"),
        ('await ctx.input("secret")', "did not declare reading secret"),
        ('await ctx.write("other", {})', "did not declare writing other"),
    ],
)
def test_undeclared_reads_writes_and_calls_are_refused(make_feature, code, message):
    spec = """\
    id: strict
    reads: [count]
    writes: [count]
    tools: [geo.measure]
    """
    feature = make_feature({"strict": (spec, f"async def run(ctx):\n    {code}\n")})
    t = tools()
    with pytest.raises(AgentFailed, match=message) as failed:
        run_agent(feature, "strict", store=FilesStore(t), tools=t, scenario={})
    assert isinstance(failed.value.__cause__, NotDeclared)


MODES = (
    """\
    id: modal
    modes: [python, llm]
    writes: [mode]
    tools: [agent.plain]
    """,
    """\
    async def run(ctx):
        made_by = ctx.model("hi") if ctx.agent_mode == "llm" else "python"
        child = await ctx.call("agent.plain")
        await ctx.write("mode", {"made_by": made_by, "child_mode": child["mode"]})
    """,
)
PLAIN = (
    """\
    id: plain
    writes: []
    """,
    """\
    async def run(ctx):
        assert ctx.agent_mode == "python" and ctx.model is None
    """,
)


def test_each_agent_takes_the_requested_mode_if_it_declares_it(make_feature):
    feature = make_feature({"modal": MODES, "plain": PLAIN})
    t = tools()
    results = run_agent(
        feature, "modal", store=FilesStore(t), tools=t, agent_mode="llm", model=lambda _: "model"
    )
    assert payload(t, "modal", "mode") == {"made_by": "model", "child_mode": "python"}
    assert {r.agent: r.mode for r in results} == {"plain": "python", "modal": "llm"}
    with pytest.raises(ModeNotSupported, match="unknown"):
        run_agent(feature, "modal", store=FilesStore(t), tools=t, agent_mode="magic")


LOOP_A = (
    "id: a\nwrites: []\ntools: [agent.b]\n",
    'async def run(ctx):\n    await ctx.call("agent.b")\n',
)
LOOP_B = (
    "id: b\nwrites: []\ntools: [agent.a]\n",
    'async def run(ctx):\n    await ctx.call("agent.a")\n',
)


def test_an_agent_cannot_call_itself_and_the_registry_reports_cycles(make_feature):
    feature = make_feature({"a": LOOP_A, "b": LOOP_B, "double": DOUBLE})
    t = tools()
    with pytest.raises(AgentFailed, match="already running"):
        run_agent(feature, "a", store=FilesStore(t), tools=t)
    problems = AgentRegistry(feature).problems()
    assert "call cycle: a -> b -> a" in problems
    assert "double reads count, which no agent writes" in problems


def test_the_files_store_writes_and_reads_large_files_in_parts(monkeypatch):
    import asyncio

    monkeypatch.setattr(files_store_module, "WRITE_CHARS", 7)
    monkeypatch.setattr(files_store_module, "READ_CHARS", 5)
    t = MemoryTools()
    store = FilesStore(t)
    text = '{"values": [1, 2, 3], "name": "abc def"}'

    async def round_trip() -> bytes:
        await store.write("artifacts/a.json", text.encode("utf-8"))
        assert await store.exists("artifacts/a.json") and not await store.exists("nope.json")
        return await store.get("artifacts/a.json")

    assert json.loads(asyncio.run(round_trip())) == json.loads(text)
    assert t.files["artifacts/a.json"] == text
    assert [c["tool"] for c in t.calls].count("append_file") == 5
