"""A long-running agent that decides its own next steps: `LlmAgent` with effects and an agent as
tools, a turn timer, a late tool result, and a message from a person in the middle of the run.

The model is a deterministic script (`entelia.effects.llm.FakeModel`): it decides from the
conversation it is sent, as a real model would, so the demo needs no model key.

    turn 1   the model calls lookup(alpha) (slow), lookup(beta) and the summarizer agent
             the turn timer fires before alpha answers: the model gets beta, the summary, and a
             placeholder for alpha
    turn 2   the model has nothing else to do: it calls `entelia__wait` (offered while calls run
             late), and the agent waits — pending, no model turn — for a late result or a message
    turn 3   a person's message arrives: it joins the conversation once; the model waits again
    turn 4   alpha's late result arrives, given once as a message; the model answers

If the model answered while a call still ran, the agent would cancel that call and finish.

    python examples/agentic.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from entelia import FINISH, Agent, Runtime, effect_ref, state
from entelia.agents.llm import LlmAgent
from entelia.effects import llm
from entelia.effects.llm import FakeModel

try:
    from . import fakes
except ImportError:  # run as a script
    import fakes  # type: ignore[no-redef]


class Summarizer(Agent):
    """Summarizes a text (used by the assistant as a tool)."""

    name = "demo:summarizer"
    version = "1.0.0"
    input_schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    summarize = effect_ref("demo:summarize", "^1")

    @state(start=True, to=["done"], uses={summarize: 1})
    def go(self, ctx):
        return ctx.emit(self.summarize(text=ctx.input["text"]), label="s", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        s = ctx.promises("s")
        return ctx.finish(s[0].value) if s.all_resolved else ctx.pending()


class Assistant(LlmAgent):
    """Researches terms with tools and a helper agent."""

    name = "demo:assistant"
    version = "1.0.0"
    tools = ["demo:lookup"]
    agents = ["demo:summarizer"]
    instructions = "Look terms up, summarize, and answer when you know everything."
    turn_timeout = 3
    max_turns = 12


def script(messages: list[dict], tools: list[dict]) -> dict:
    """The model: decides from the conversation (never from a counter, so timing cannot fool it)."""
    said = [m for m in messages if m["role"] == "assistant"]
    text = json.dumps(messages)
    if not said:
        return {"tool_calls": [
            {"name": "demo__lookup", "arguments": {"q": "alpha"}},
            {"name": "demo__lookup", "arguments": {"q": "beta"}},
            {"name": "demo__summarizer", "arguments": {"text": "durable agents commit every step atomically"}},
        ]}  # fmt: skip
    if "[late result of tool call" in text and "alpha is a test term" in text:
        heard = [m["content"] for m in messages if m["role"] == "user" and "also" in str(m["content"])]
        return {"content": "alpha and beta are test terms" + (f"; noted: {heard[0]}" if heard else "")}
    return {"tool_calls": [{"name": "entelia__wait", "arguments": {}}]}


AGENTS = [Assistant, Summarizer]
EFFECTS = [llm.generate, *fakes.ALL]


async def main(folder: str = ".entelia-agentic") -> dict:
    fakes.SCRIPT[("lookup", "alpha", 1)] = "gate:alpha"
    with FakeModel(script) as model:
        os.environ["ENTELIA_LLM_BASE_URL"] = model.url
        os.environ.setdefault("ENTELIA_LLM_API_KEY", "fake")
        async with Runtime(folder, agents=AGENTS, effects=EFFECTS) as rt:
            run = await rt.start("demo:assistant", {"task": "What are alpha and beta?"})
            while len(model.requests) < 2:  # the turn timer fired; alpha is still running
                await asyncio.sleep(0.1)
            await rt.client.send(run, "please also say what you noted")
            while len(model.requests) < 3:  # the message woke the agent; the model waits again
                await asyncio.sleep(0.1)
            fakes.open_gate("alpha")
            result = await rt.result(run, timeout=60)
            print(result)
            return result


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
