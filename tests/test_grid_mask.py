"""Grid references never reach a model: they leave as tokens and come back as written.

What must hold
  * every grid reference (with or without zone, 2 to 5 digits per axis) in the instruction, the
    prompt, tool arguments and tool results reaches the model as `GRID-nnn`; the same reference
    gets the same token;
  * tokens in the model's answer and tool calls come back as the references they stand for; a
    token never issued stays as it is;
  * the agent and its journal see the real references, the model never does.
"""

from __future__ import annotations

import json

from command_framework.adapters import FilesStore
from command_framework.loop import ScriptedLlm, say
from command_framework.loop.grid_mask import GridMask
from command_framework.runtime import run_agent
from command_framework.testing import MemoryTools


def test_the_mask_round_trips_and_keeps_unknown_tokens():
    mask = GridMask()
    sent = mask.mask("From 52S CH 6376824709 to CH 649392, then 52S CH 6376824709 again.")
    assert sent == "From GRID-001 to GRID-002, then GRID-001 again."
    assert mask.unmask("Hold GRID-002; avoid GRID-009.") == "Hold CH 649392; avoid GRID-009."
    assert mask.mask_value({"at": ["CH 1234 5678"], "n": 3}) == {"at": ["GRID-003"], "n": 3}


AGENT = (
    """\
    id: briefer
    modes: [llm]
    writes: [brief]
    """,
    """\
    from command_framework.loop import ModelAgent

    async def run(ctx):
        agent = ModelAgent(ctx, instruction="Brief the position CH 6376824709.")
        answer = await agent.ask("Where is the ridge at CH 649392?")
        await ctx.write("brief", {"answer": answer})
    """,
)


class Seen(ScriptedLlm):
    """A scripted model that keeps everything it was sent."""

    sent: list[str] = []  # noqa: RUF012

    async def generate_content_async(self, llm_request, stream=False):
        self.sent.append(json.dumps(llm_request.model_dump(mode="json"), ensure_ascii=False))
        async for response in super().generate_content_async(llm_request, stream):
            yield response


def test_the_model_sees_tokens_and_the_agent_sees_references(make_feature):
    model = Seen(steps=[say("The ridge at GRID-002 overlooks GRID-001.")])
    model.sent = []
    t = MemoryTools()
    run_agent(
        make_feature({"briefer": AGENT}),
        "briefer",
        store=FilesStore(t),
        tools=t,
        agent_mode="llm",
        model=model,
    )
    sent = "".join(model.sent)
    assert "CH 649392" not in sent and "6376824709" not in sent
    assert "GRID-001" in sent and "GRID-002" in sent
    brief = json.loads(t.files["artifacts/briefer/brief.json"])["payload"]
    assert brief["answer"] == "The ridge at CH 649392 overlooks CH 6376824709."
    journal = "".join(v for k, v in t.files.items() if k.startswith(".journal/"))
    assert "GRID-00" not in journal  # the journal keeps what the agent saw
