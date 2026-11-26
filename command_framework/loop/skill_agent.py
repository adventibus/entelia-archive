"""The general agent: one model-driven agent spawned with a skill.

A skill whose `SKILL.md` declares what it writes (`metadata.writes`) is an agent (see
`runtime.spec`); calling it runs this:

    await ctx.call("agent.notes-brief", goal="Brief the urgent notes of the inbox.")

  * the instruction is this module's general instruction (domain-free) followed by the skill's
    own text; the skill's references stay in the workspace, loadable with the skill tools;
  * the tools are the skill's `allowed-tools`, plus the built-in `session_status`, `read_input`
    and `write_output` (`ctx_tools`);
  * the goal is the call's `goal` argument; any other arguments are given to the model as the
    task's inputs;
  * the call succeeds only when every declared output is written; the model is reminded of the
    missing ones a few times, then the call fails with what is missing.

The model is `ctx.model`: a general model at level 2, a specialized one at level 3. Nothing here
knows the domain: what to do and how is the skill's.
"""

from __future__ import annotations

import json
from typing import Any

from ..runtime.spec import SKILL_FILE
from ..runtime.workspace import SKILLS_FOLDER
from .model_agent import ModelAgent

INSTRUCTION = """\
You are an agent working in a session workspace through tools. Your task is the goal you are
given; the skill below says how to do it. Use the tools for every fact and calculation: never
make up values a tool can give. Read your inputs with `read_input`. Write each of your outputs with
`write_output` as soon as it is ready. When every output is written, answer with a short summary of
what you wrote.
"""
#: How many times the model is reminded of outputs it has not written.
REMINDERS = 2


def skill_text(markdown: str) -> str:
    """The instructions of a SKILL.md: what follows its frontmatter."""
    if markdown.startswith("---"):
        return markdown.split("---", 2)[2].strip()
    return markdown.strip()


def task_prompt(goal: str, given: dict[str, Any], reads: list[str], writes: list[str]) -> str:
    lines = [f"Goal: {goal}"]
    if given:
        lines.append("Given: " + json.dumps(given, ensure_ascii=False, sort_keys=True))
    if reads:
        lines.append("Inputs you can read: " + ", ".join(reads))
    lines.append("Outputs you must write: " + ", ".join(writes))
    return "\n".join(lines)


def missing(ctx: Any) -> list[str]:
    return [w for w in ctx.agent.writes or () if w not in ctx.written]


async def run(ctx: Any) -> None:
    arguments = dict(ctx.arguments)
    goal = str(arguments.pop("goal", "") or "").strip()
    if not goal:
        raise ValueError(f"agent {ctx.agent.id}: a skill agent is called with a goal")
    skill = await ctx.workspace.read_text(f"{SKILLS_FOLDER}/{ctx.agent.id}/{SKILL_FILE}")
    agent = ModelAgent(ctx, instruction=f"{INSTRUCTION}\n# Skill\n\n{skill_text(skill)}")
    reads = [*(ctx.agent.reads or ()), *ctx.agent.optional_reads]
    await agent.ask(task_prompt(goal, arguments, reads, list(ctx.agent.writes or ())))
    for _ in range(REMINDERS):
        if not missing(ctx):
            return
        await agent.ask(
            "You have not written: " + ", ".join(missing(ctx)) + ". Write them with write_output."
        )
    if missing(ctx):
        raise RuntimeError(f"agent {ctx.agent.id} did not write {missing(ctx)}")


__all__ = ["INSTRUCTION", "REMINDERS", "run", "skill_text", "task_prompt"]
