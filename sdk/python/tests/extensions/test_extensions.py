"""The standard extensions on a real engine: llm:generate and LlmAgent (with a fake model),
workspace and sandbox effects, and MCP tools as effects."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import demo
import pytest

from entelia import FINISH, Agent, EffectContext, effect_ref, state
from entelia.agents.llm import LlmAgent
from entelia.effects import llm, sandbox, workspace
from entelia.effects.llm import FakeModel
from entelia.effects.mcp import McpEffects
from entelia.testing import engine_available, runtime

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
            assert _file(tmp_path, (await rt.client.run(run))["workspace"], "answer.txt") == "five"
            effects = [i["effect"] for i in (await rt.client.invocations(run=run))["items"]]
            assert effects.count("llm:generate") == 3 and "math:add" in effects
        assert len(model.requests) == 3
        assert all(r["model"] == "openai/gpt-oss-20b" for r in model.requests)


def test_model_endpoint_failures_are_classified():
    assert llm._failure(429, "slow down").kind == "unavailable"
    assert llm._failure(401, "").kind == "refused"
    overflow = llm._failure(400, "This model's maximum context length is 8192 tokens")
    assert overflow.kind == "invalid" and overflow.details == {"code": "context_overflow"}


def _file(tmp_path: Path, ws: str, path: str) -> str:
    [found] = list(tmp_path.rglob(f"{ws}/files/{path}"))
    return found.read_text()


class Sequence(Agent):
    """Runs `input.calls` ([[alias, args], ...]) one after another; the result lists each outcome."""

    version = "1.0.0"
    workspace = "write"

    @state(start=True, to=["got", FINISH], uses={})
    def call(self, ctx):
        i = len(ctx.data.setdefault("out", []))
        if i == len(ctx.input["calls"]):
            return ctx.finish(ctx.data["out"])
        alias, args = ctx.input["calls"][i]
        return ctx.emit(getattr(type(self), alias)(**args), label=f"c{i}", to="got")

    @state(to=["call"])
    def got(self, ctx):
        p = ctx.promises(f"c{len(ctx.data['out'])}")
        if not p.all_resolved:
            return ctx.pending()
        ctx.data["out"].append({"value": p[0].value} if p[0].ok else {"error": p[0].error["class"]})
        return ctx.go("call")


def sequence(name: str, **refs: str) -> type[Agent]:
    """A Sequence agent importing `refs` (alias -> effect), each usable once per step."""
    attrs = {"name": name, **{a: effect_ref(e, "*") for a, e in refs.items()}}
    cls = type(name.replace(":", "_"), (Sequence,), attrs)

    def call(self, ctx):  # the same body, declared with this agent's imports
        return Sequence.call(self, ctx)

    cls.call = state(start=True, to=["got", FINISH], uses=dict.fromkeys(refs, 1))(call)
    return cls


Files = sequence("test:files", **{op: f"workspace:{op}" for op in ("read", "list", "write", "edit", "delete")})


async def test_workspace_effects(tmp_path):
    effects = [workspace.read, workspace.list_files, workspace.write, workspace.edit, workspace.delete]
    calls = [
        ["write", {"path": "src/a.py", "text": "x = 1\n"}],
        ["edit", {"path": "src/a.py", "old": "x = 1", "new": "x = 2"}],
        ["edit", {"path": "src/a.py", "old": "x = 1", "new": "x = 2"}],
        ["read", {"path": "src/a.py"}],
        ["list", {"prefix": "src/"}],
        ["delete", {"path": "src/a.py"}],
        ["read", {"path": "src/a.py"}],
    ]
    async with runtime(tmp_path, agents=[Files], effects=effects) as rt:
        out = await rt.result(await rt.start("test:files", {"calls": calls}))
        assert out[1]["value"]["replaced"] == 1 and out[2]["value"].get("already") is True
        assert out[3]["value"]["text"] == "x = 2\n" and out[4]["value"] == ["src/a.py"]
        assert out[5]["value"]["deleted"] is True and out[6] == {"error": "invalid"}


Shell = sequence("test:shell", sh="sandbox:exec")


async def test_the_sandbox_runs_commands_in_the_workspace(tmp_path):
    calls = [["sh", {"command": "echo run >> log.txt; cat log.txt | wc -l"}], ["sh", {"command": "exit 3"}]]
    async with runtime(tmp_path, agents=[Shell], effects=[sandbox.exec_command]) as rt:
        run = await rt.start("test:shell", {"calls": calls})
        out = await rt.result(run)
        assert out[0]["value"]["stdout"].strip() == "1" and out[1]["value"]["exit_code"] == 3
        assert _file(tmp_path, (await rt.client.run(run))["workspace"], "log.txt").count("run") == 1


def test_the_sandbox_runs_a_command_once_per_key(tmp_path):
    from entelia.protocol import Workspace

    ws = Workspace({"method": "path", "path": str(tmp_path), "access": "write"})
    ctx = EffectContext(invocation="r/1.0", effect="sandbox:exec", version="1.0.0", key="r/1.0", run="r", attempt=1, workspace=ws)
    once = sandbox.exec_command(ctx, command="echo run >> log.txt; cat log.txt | wc -l")
    again = sandbox.exec_command(ctx, command="echo run >> log.txt; cat log.txt | wc -l")
    assert once["stdout"].strip() == again["stdout"].strip() == "1"


Calculator = sequence("test:calc", add="calc:add", send="calc:send", boom="calc:boom")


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
            calls = [["add", {"a": 2, "b": 40}], ["send", {"message": "hi"}], ["boom", {}]]
            out = await rt.result(await rt.start("test:calc", {"calls": calls}))
            assert out == [{"value": 42}, {"value": "sent"}, {"error": "failed"}]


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
