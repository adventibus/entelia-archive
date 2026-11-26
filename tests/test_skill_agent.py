"""The general agent spawned with a skill: no agent code per task, the skill and the goal only.

What must hold
  * a skill whose metadata declares what it writes is an agent: model-driven, with the skill's
    tools and contract, the skill installed in its workspace; a skill without one is not;
  * it is called like any agent, with the goal as input; the model's instruction is the general
    instruction plus the skill's text, its prompt the goal, the other arguments and the contract;
  * the model reads inputs, calls the skill's tools and writes the outputs through `ctx`, so the
    contract holds: a type it may not write is refused back to the model, not written;
  * missing outputs are asked for again; still missing, the call fails and says which;
  * a call without a goal fails clearly.
"""

from __future__ import annotations

import json
import sys
import textwrap

import pytest

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, call, say
from command_framework.loop.skill_agent import INSTRUCTION
from command_framework.runtime import AgentFailed, AgentRegistry, run_agent
from command_framework.testing import MemoryTools

BRIEF = """\
---
name: terrain-brief
description: Brief the terrain of an area.
allowed-tools: geo.measure
metadata:
  reads: [area]
  writes: [brief]
---
Measure the area, then write the brief with its size.
"""
STYLE = """\
---
name: plain-style
description: Write plainly.
---
Use plain words.
"""
BOSS = (
    """\
    id: boss
    writes: [area]
    tools: [agent.terrain-brief]
    """,
    """\
    async def run(ctx):
        await ctx.write("area", {"name": "north"})
        await ctx.call("agent.terrain-brief", **ctx.parameters)
    """,
)


def feature(tmp_path, monkeypatch) -> str:
    name = f"skill_feature_{abs(hash(tmp_path)) % 10**8}"
    root = tmp_path / "pkg" / name
    boss = root / "agents" / "boss"
    boss.mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "agents" / "__init__.py").write_text("")
    (boss / "__init__.py").write_text("")
    (boss / "agent.yaml").write_text(textwrap.dedent(BOSS[0]))
    (boss / "agent.py").write_text(textwrap.dedent(BOSS[1]))
    for skill_id, text in {"terrain-brief": BRIEF, "plain-style": STYLE}.items():
        (root / "skills" / skill_id).mkdir(parents=True)
        (root / "skills" / skill_id / "SKILL.md").write_text(text)
    monkeypatch.syspath_prepend(str(tmp_path / "pkg"))
    for module in [m for m in sys.modules if m.startswith(name)]:
        del sys.modules[module]
    return name


class Recording(ScriptedLlm):
    """A scripted model that keeps each request's instruction and last user text."""

    seen: list[dict[str, str]] = []  # noqa: RUF012

    async def generate_content_async(self, llm_request, stream=False):
        texts = [
            p.text
            for c in llm_request.contents
            if c.role == "user"
            for p in c.parts or []
            if p.text
        ]
        self.seen.append(
            {
                "instruction": str(llm_request.config.system_instruction or ""),
                "user": texts[-1] if texts else "",
            }
        )
        async for response in super().generate_content_async(llm_request, stream):
            yield response


def tools() -> MemoryTools:
    return MemoryTools(handlers={"geo.measure": lambda a: {"km2": 12}})


def run(name, model, **parameters):
    t = tools()
    run_agent(
        name,
        "boss",
        store=FilesStore(t),
        tools=t,
        scenario={},
        parameters=parameters,
        model=model,
    )
    return t


def test_a_skill_with_a_contract_is_an_agent(tmp_path, monkeypatch):
    registry = AgentRegistry(feature(tmp_path, monkeypatch))
    assert registry.ids() == ["boss", "terrain-brief"]
    assert registry.skill_ids() == ["plain-style", "terrain-brief"]
    spec = registry.get("terrain-brief")
    assert (spec.modes, spec.tools, spec.reads, spec.writes, spec.skills) == (
        ("llm",),
        ("geo.measure",),
        ("area",),
        ("brief",),
        ("terrain-brief",),
    )
    assert registry.problems() == []


def test_the_model_does_the_task_from_the_skill_and_the_goal(tmp_path, monkeypatch):
    model = Recording(
        steps=[
            call("read_input", artifact_type="area"),
            call("geo__measure", arguments={"area": "north"}),
            call("write_output", artifact_type="brief", payload={"km2": 12}, summary="12 km2"),
            say("Wrote the brief."),
        ]
    )
    model.seen = []
    t = run(feature(tmp_path, monkeypatch), model, goal="Brief the north area.", depth="short")
    artifact = json.loads(t.files["artifacts/terrain-brief/brief.json"])
    assert (artifact["payload"], artifact["summary"]) == ({"km2": 12}, "12 km2")
    first = model.seen[0]
    assert first["instruction"].startswith(INSTRUCTION.split("\n")[0])
    assert "Measure the area, then write the brief" in first["instruction"]
    assert "---" not in first["instruction"]  # the frontmatter is not instruction
    assert first["user"] == (
        "Goal: Brief the north area.\n"
        'Given: {"depth": "short"}\n'
        "Inputs you can read: area\n"
        "Outputs you must write: brief"
    )
    trace = json.loads(t.files[".trace/terrain-brief.json"])
    assert [c.get("tool") for c in trace] == ["measure"]
    assert t.files["skills/terrain-brief/SKILL.md"] == BRIEF


def test_the_contract_holds_and_missing_outputs_are_asked_for(tmp_path, monkeypatch):
    model = Recording(
        steps=[
            call("write_output", artifact_type="secret", payload={}),
            say("Done."),
            call("write_output", artifact_type="brief", payload={"km2": 1}),
            say("Now done."),
        ]
    )
    model.seen = []
    t = run(feature(tmp_path, monkeypatch), model, goal="Brief it.")
    assert "artifacts/terrain-brief/secret.json" not in t.files
    assert json.loads(t.files["artifacts/terrain-brief/brief.json"])["payload"] == {"km2": 1}
    assert model.seen[2]["user"] == "You have not written: brief. Write them with write_output."


def test_a_task_never_written_fails_and_says_what_is_missing(tmp_path, monkeypatch):
    with pytest.raises(AgentFailed, match=r"did not write \['brief'\]"):
        run(feature(tmp_path, monkeypatch), ScriptedLlm(steps=[]), goal="Brief it.")


def test_a_skill_agent_needs_a_goal(tmp_path, monkeypatch):
    with pytest.raises(AgentFailed, match="called with a goal"):
        run(feature(tmp_path, monkeypatch), ScriptedLlm())
