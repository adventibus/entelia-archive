"""A long-running agent deciding its own steps (LlmAgent with a scripted model): effects and an agent
as tools, a turn timer, waiting without model turns, a late result and a person's message each
taken once, an answer that cancels what still runs, and no busy loop."""

from __future__ import annotations

import json

import agentic
import fakes
import pytest
from support import committed, events, promises, until

from entelia.effects.llm import FakeModel
from entelia.testing import engine_available, runtime

pytestmark = [pytest.mark.skipif(not engine_available(), reason="build the engine first"), pytest.mark.timeout(120)]


def _count(messages: list[dict], needle: str) -> int:
    return sum(json.dumps(m).count(needle) for m in messages)


def _tool_results(messages: list[dict], content: str) -> int:
    return sum(1 for m in messages if m["role"] == "tool" and m["content"] == content)


@pytest.fixture
def model(monkeypatch):
    made: list[FakeModel] = []

    def make(script):
        m = FakeModel(script)
        m.__enter__()
        monkeypatch.setenv("ENTELIA_LLM_BASE_URL", m.url)
        monkeypatch.setenv("ENTELIA_LLM_API_KEY", "fake")
        made.append(m)
        return m

    yield make
    for m in made:
        m.__exit__(None, None, None)


async def test_the_assistant_waits_for_late_results_and_messages_without_model_turns(tmp_path, model):
    fakes.SCRIPT[("lookup", "alpha", 1)] = "gate:alpha"
    m = model(agentic.script)
    async with runtime(tmp_path, agents=agentic.AGENTS, effects=agentic.EFFECTS) as rt:
        run = await rt.start("demo:assistant", {"task": "What are alpha and beta?"}, run="a1")
        await until(lambda: len(m.requests) >= 2)  # turn 1's timer fired; alpha still runs
        second = m.requests[1]["messages"]
        assert _count(second, "beta is a test term") == 1
        assert _count(second, "the result will be given when it arrives") == 1  # alpha's placeholder
        assert _tool_results(second, "durable agents commit every step") == 1  # the summarizer agent's result
        assert any(t["function"]["name"] == "entelia__wait" for t in m.requests[1]["tools"])
        await rt.client.send(run, "please also say what you noted")
        await until(lambda: len(m.requests) >= 3)  # the message woke it; the model waits again
        fakes.open_gate("alpha")
        out = await rt.result(run, timeout=60)
        root_steps = [f for f, _, _ in await committed(rt.client, run)]
    assert out["answer"] == "alpha and beta are test terms; noted: please also say what you noted"
    assert out["turns"] == len(m.requests) == 4  # waiting costs no model turn
    last = m.requests[-1]["messages"]
    assert _count(last, "[late result of tool call") == 1 and _count(last, "alpha is a test term") == 1
    assert _count(last, "please also say what you noted") == 1
    assert _count(last, "beta is a test term") == 1
    assert root_steps.count("waiting") == 2  # it waited twice, each ended by one event


async def test_an_answer_cancels_the_calls_still_running(tmp_path, model):
    """The model answers while a call still runs: the agent cancels it and finishes (it would
    otherwise wait for it forever)."""
    fakes.SCRIPT[("lookup", "alpha", 1)] = "gate:alpha"

    def impatient(messages, tools):
        if not any(m["role"] == "assistant" for m in messages):
            return {"tool_calls": [{"name": "demo__lookup", "arguments": {"q": "alpha"}}]}
        return {"content": "I could not wait"}

    m = model(impatient)
    async with runtime(tmp_path, agents=agentic.AGENTS, effects=agentic.EFFECTS) as rt:
        run = await rt.start("demo:assistant", {"task": "alpha?"}, run="a2")
        out = await rt.result(run, timeout=60)
        assert out["answer"] == "I could not wait" and len(m.requests) == 2
        steps = await committed(rt.client, run)
        assert ("answer", "cancel", "end") in steps and steps[-1][:2] == ("end", "finish")
        [alpha] = [p for p in await promises(rt.client, run, agent=run) if p["effect"] == "demo:lookup"]
        assert alpha["status"] == "cancelled"
        assert await until(lambda: _cancelled_invocation(rt, run, alpha["id"]))


async def _cancelled_invocation(rt, run, pid):
    for i in (await rt.client.invocations(run=run))["items"]:
        if i["id"] == pid and i["status"] in ("after_cancel", "cancelled", "cancel_req"):
            return i["status"]
    return None


async def test_the_assistant_runs_only_after_events(tmp_path, model):
    fakes.SCRIPT[("lookup", "alpha", 1)] = "gate:alpha"
    m = model(agentic.script)
    async with runtime(tmp_path, agents=agentic.AGENTS, effects=agentic.EFFECTS) as rt:
        run = await rt.start("demo:assistant", {"task": "What are alpha and beta?"}, run="a3")
        await until(lambda: len(m.requests) >= 2)
        fakes.open_gate("alpha")
        await rt.result(run, timeout=60)
        evs = await events(rt.client, run)
        mine = [e for e in evs if e["detail"].get("agent") == run]
        pendings = sum(1 for e in mine if e["kind"] == "step.pending")
        ours = {p["id"] for p in await promises(rt.client, run, agent=run)}
        wakes = sum(1 for e in evs if (e["kind"] == "invocation.reported" and e["detail"].get("invocation") in ours)
                    or (e["kind"] == "promise.settled" and e["detail"].get("promise") in ours)
                    or (e["kind"] == "agent.ended" and e["detail"].get("agent", "").startswith(run + "/")))  # fmt: skip
        # a pending run happens only because something resolved: nothing spins
        assert pendings <= wakes
        kids = [a for a in (await rt.client.run(run))["agents"] if a["parent"] == run]
        assert len(kids) == 1 and kids[0]["definition"].startswith("demo:summarizer") and kids[0]["life"] == "done"
        tools = [p for p in await promises(rt.client, run, agent=run) if p["label"] == "tools" and p["kind"] != "timer"]
        assert tools and all(p["joined"] is not None for p in tools)  # every tool result taken
