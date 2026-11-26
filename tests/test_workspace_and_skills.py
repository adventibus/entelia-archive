"""Workspaces and skills: each agent call's files, and the skills installed into them.

What must hold
  * agents and skills are leaf folders found at any depth; ids are unique folder names;
  * an agent's declared skills are installed into its workspace (`skills/<name>/`) when its call
    starts, as files it can read (and a model can load with ADK's skill tools);
  * `workspace: shared` works at the session root; `workspace: own` gives each call its own
    sub-space, so two calls of one agent keep their files apart;
  * paths cannot leave the workspace; a skill name is lowercase kebab-case;
  * the registry reports an unknown skill and a skill tool its agent does not declare.
"""

from __future__ import annotations

import json
import sys
import textwrap

import pytest

from command_framework.adapters import FilesStore
from command_framework.runtime import AgentFailed, AgentRegistry, own_root, run_agent
from command_framework.testing import MemoryTools

SKILL = """\
---
name: tidy-words
description: Keep words tidy.
allowed-tools: files.read_file
---
Use short words.
"""

WRITER = (
    """\
    id: writer
    writes: [note]
    tools: [files.read_file]
    skills: [tidy-words]
    workspace: own
    """,
    """\
    async def run(ctx):
        rule = await ctx.workspace.read_text("skills/tidy-words/SKILL.md")
        await ctx.workspace.write("draft.md", f"draft {ctx.arguments['n']}")
        await ctx.write("note", {"skill_says": rule.split("---")[-1].strip(),
                                 "root": ctx.workspace.root})
    """,
)
BOSS = (
    """\
    id: boss
    writes: [seen]
    tools: [agent.writer]
    """,
    """\
    async def run(ctx):
        await ctx.call("agent.writer", n=1)
        await ctx.call("agent.writer", n=2)
        await ctx.workspace.write("summary.md", "both done")
        listed = await ctx.workspace.list("work/")
        await ctx.write("seen", {"files": listed})
    """,
)


def feature(tmp_path, monkeypatch, agents, skills) -> str:
    name = f"ws_feature_{abs(hash(tmp_path)) % 10**8}"
    root = tmp_path / "pkg" / name
    group = root / "agents" / "group"
    group.mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "agents" / "__init__.py").write_text("")
    (group / "__init__.py").write_text("")
    for agent_id, (spec, code) in agents.items():
        folder = group / agent_id
        folder.mkdir()
        (folder / "__init__.py").write_text("")
        (folder / "agent.yaml").write_text(textwrap.dedent(spec))
        (folder / "agent.py").write_text(textwrap.dedent(code))
    for skill_id, text in skills.items():
        folder = root / "skills" / skill_id
        (folder / "references").mkdir(parents=True)
        (folder / "SKILL.md").write_text(text)
        (folder / "references" / "words.txt").write_text("short\n")
    monkeypatch.syspath_prepend(str(tmp_path / "pkg"))
    for module in [m for m in sys.modules if m.startswith(name)]:
        del sys.modules[module]
    return name


def test_skills_are_installed_and_own_workspaces_stay_apart(tmp_path, monkeypatch):
    name = feature(tmp_path, monkeypatch, {"writer": WRITER, "boss": BOSS}, {"tidy-words": SKILL})
    registry = AgentRegistry(name)
    assert registry.ids() == ["boss", "writer"] and registry.skill_ids() == ["tidy-words"]
    assert registry.skill("tidy-words").allowed_tools == ("files.read_file",)
    assert registry.problems() == []
    t = MemoryTools()
    run_agent(registry, "boss", store=FilesStore(t), tools=t)
    first, second = own_root("boss/agent.writer#1"), own_root("boss/agent.writer#2")
    assert t.files[first + "draft.md"] == "draft 1" and t.files[second + "draft.md"] == "draft 2"
    assert t.files[first + "skills/tidy-words/references/words.txt"] == "short\n"
    assert json.loads(t.files["artifacts/writer/note.json"])["payload"] == {
        "skill_says": "Use short words.",
        "root": second,
    }
    assert t.files["summary.md"] == "both done"  # the boss shares the session root
    seen = json.loads(t.files["artifacts/boss/seen.json"])["payload"]["files"]
    assert first.removesuffix("/") + "/draft.md" in seen


def test_paths_cannot_leave_the_workspace(tmp_path, monkeypatch):
    escape = (
        "id: escape\nwrites: []\n",
        'async def run(ctx):\n    await ctx.workspace.write("../../etc/x", "no")\n',
    )
    name = feature(tmp_path, monkeypatch, {"escape": escape}, {})
    t = MemoryTools()
    with pytest.raises(AgentFailed, match="not a path inside the workspace"):
        run_agent(name, "escape", store=FilesStore(t), tools=t)


def test_the_registry_checks_skills(tmp_path, monkeypatch):
    lacking = ("id: lacking\nwrites: []\ntools: []\nskills: [tidy-words, missing]\n", "")
    name = feature(tmp_path, monkeypatch, {"lacking": lacking}, {"tidy-words": SKILL})
    assert AgentRegistry(name).problems() == [
        "lacking uses skill tidy-words, which needs files.read_file",
        "lacking uses unknown skill missing",
    ]


def test_a_skill_name_is_kebab_case(tmp_path, monkeypatch):
    bad = SKILL.replace("name: tidy-words", "name: Tidy_Words")
    name = feature(tmp_path, monkeypatch, {}, {"Tidy_Words": bad})
    with pytest.raises(ValueError, match="kebab-case"):
        AgentRegistry(name).skill_ids()
