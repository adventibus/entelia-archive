"""The standard extensions on a real engine: llm:generate and LlmAgent (with a fake model),
workspace and sandbox effects, and MCP tools as effects."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from entelia import Agent, Done, EffectError, state
from entelia.agents.llm import LlmAgent
from entelia.effects import llm, sandbox, workspace
from entelia.effects.llm import FakeModel
from entelia.effects.mcp import McpEffects
from entelia.testing import engine_available, runtime

from ..sdk import demo

pytestmark = pytest.mark.skipif(not engine_available(), reason="build the engine first")
HERE = Path(__file__).parent


class Assistant(LlmAgent):
    name = "test:assistant"
    version = "1.0.0"
    tools = ["math:add", "workspace:write"]
    workspace = "write"
    instructions = "Add numbers with the tool and write the answer to answer.txt."
    skills = {"brevity": "Answer in one word."}


async def test_the_llm_agent_calls_tools_turn_by_turn(tmp_path, monkeypatch):
    def script(messages, tools):
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if turn == 0:
            assert {t["function"]["name"] for t in tools} == {"math__add", "workspace__write"}
            assert "Skill: brevity" in messages[0]["content"]
            return {"tool_calls": [{"name": "math__add", "arguments": {"a": 2, "b": 3}}]}
        if turn == 1:
            assert messages[-1]["role"] == "tool" and messages[-1]["content"] in ("5", "5.0")
            return {
                "tool_calls": [
                    {
                        "name": "workspace__write",
                        "arguments": {"path": "answer.txt", "text": "five"},
                    },
                    {"name": "nope__nothing", "arguments": {}},
                ]
            }
        return {"content": "five"}

    with FakeModel(script) as model:
        monkeypatch.setenv("ENTELIA_LLM_BASE_URL", model.url)
        monkeypatch.setenv("ENTELIA_LLM_API_KEY", "test-key")
        async with runtime(
            tmp_path, agents=[Assistant], effects=[llm.generate, demo.add, workspace.write]
        ) as rt:
            run = await rt.start("test:assistant", {"task": "What is 2 + 3?"})
            result = await rt.result(run)
            assert result["answer"] == "five" and result["turns"] == 3
            assert result["usage"]["total_tokens"] == 45
            ws = (await rt.client.run(run))["workspace"]
            assert await rt.client.file(ws, "answer.txt") == "five"
            effects = [i["effect"] for i in await rt.client.invocations(run)]
            assert effects.count("llm:generate") == 3 and "math:add" in effects
        assert len(model.requests) == 3
        assert all(r["model"] == "openai/gpt-oss-20b" for r in model.requests)


def test_model_endpoint_failures_are_classified():
    assert llm._failure(429, "slow down").kind == "unavailable"
    assert llm._failure(401, "").kind == "refused"
    overflow = llm._failure(400, "This model's maximum context length is 8192 tokens")
    assert overflow.kind == "invalid" and overflow.details == {"code": "context_overflow"}


class Files(Agent):
    name = "test:files"
    version = "1.0.0"
    requires = {f"workspace:{op}": "^1" for op in ("read", "list", "write", "edit", "delete")}
    workspace = "write"
    start = "go"

    @state
    async def go(self, ctx, data):
        await ctx.effect("workspace:write", path="src/a.py", text="x = 1\n")
        first = await ctx.effect("workspace:edit", path="src/a.py", old="x = 1", new="x = 2")
        again = await ctx.effect("workspace:edit", path="src/a.py", old="x = 1", new="x = 2")
        text = (await ctx.effect("workspace:read", path="src/a.py"))["text"]
        listed = await ctx.effect("workspace:list", prefix="src/")
        gone = await ctx.effect("workspace:delete", path="src/a.py")
        try:
            await ctx.effect("workspace:read", path="src/a.py")
            missing = None
        except EffectError as exc:
            missing = exc.kind
        return Done(
            {
                "first": first["replaced"],
                "again": again.get("already"),
                "text": text,
                "listed": listed,
                "deleted": gone["deleted"],
                "missing": missing,
            }
        )


async def test_workspace_effects(tmp_path):
    effects = [
        workspace.read,
        workspace.list_files,
        workspace.write,
        workspace.edit,
        workspace.delete,
    ]
    async with runtime(tmp_path, agents=[Files], effects=effects) as rt:
        result = await rt.result(await rt.start("test:files"))
        assert result == {
            "first": 1,
            "again": True,
            "text": "x = 2\n",
            "listed": ["src/a.py"],
            "deleted": True,
            "missing": "invalid",
        }


class Shell(Agent):
    name = "test:shell"
    version = "1.0.0"
    requires = {"sandbox:exec": "^1"}
    workspace = "write"
    start = "go"

    @state
    async def go(self, ctx, data):
        once = await ctx.effect(
            "sandbox:exec", key="build-1", command="echo run >> log.txt; cat log.txt | wc -l"
        )
        again = await ctx.effect(
            "sandbox:exec", key="build-1", command="echo run >> log.txt; cat log.txt | wc -l"
        )
        failed = await ctx.effect("sandbox:exec", command="exit 3")
        return Done(
            {
                "once": once["stdout"].strip(),
                "again": again["stdout"].strip(),
                "failed": failed["exit_code"],
            }
        )


async def test_the_sandbox_runs_a_command_once_per_key(tmp_path):
    async with runtime(tmp_path, agents=[Shell], effects=[sandbox.exec_command]) as rt:
        run = await rt.start("test:shell")
        assert await rt.result(run) == {"once": "1", "again": "1", "failed": 3}
        ws = (await rt.client.run(run))["workspace"]
        assert (await rt.client.file(ws, "log.txt")).count("run") == 1


class Calculator(Agent):
    name = "test:calc"
    version = "1.0.0"
    requires = {"calc:add": "*", "calc:send": "*", "calc:boom": "*"}
    start = "go"

    @state
    async def go(self, ctx, data):
        total = await ctx.effect("calc:add", a=2, b=40)
        sent = await ctx.effect("calc:send", message="hi")
        try:
            await ctx.effect("calc:boom")
            boom = None
        except EffectError as exc:
            boom = exc.kind
        return Done({"total": total, "sent": sent, "boom": boom})


@pytest.mark.parametrize("transport", ["memory", "stdio"])
async def test_mcp_tools_are_effects(tmp_path, transport):
    from . import calc_server

    config = (
        {"server": calc_server.server}
        if transport == "memory"
        else {"command": sys.executable, "args": [str(HERE / "calc_server.py"), "stdio"]}
    )
    config["trust_annotations"] = True
    async with McpEffects({"calc": config}) as mcp:
        policies = {d.name: d.policy for d in mcp.effects}
        assert policies == {
            "calc:add": "read_only",
            "calc:send": "non_repeatable",
            "calc:boom": "read_only",
        }
        async with runtime(tmp_path, agents=[Calculator], effects=mcp.effects) as rt:
            run = await rt.start("test:calc")
            assert await rt.result(run) == {"total": 42, "sent": "sent", "boom": "failed"}


@pytest.mark.skipif(
    not os.environ.get("ENTELIA_REAL_MODEL"), reason="set ENTELIA_REAL_MODEL and a key"
)
async def test_a_real_model(tmp_path, monkeypatch):
    monkeypatch.setenv("ENTELIA_LLM_MODEL", os.environ["ENTELIA_REAL_MODEL"])

    class Real(LlmAgent):
        name = "test:real"
        version = "1.0.0"
        tools = ["math:add"]
        instructions = "Use the math__add tool to add numbers, then answer with the number only."
        max_turns = 6

    async with runtime(tmp_path, agents=[Real], effects=[llm.generate, demo.add]) as rt:
        result = await rt.result(
            await rt.start("test:real", {"task": "What is 1234 + 4321?"}), timeout=300
        )
        assert "5555" in (result["answer"] or "")
