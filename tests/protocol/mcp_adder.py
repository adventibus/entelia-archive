"""An agent for the MCP conformance test: it calls a registered server's tool."""

from __future__ import annotations

from entelia import Agent, Done, state


class Adder(Agent):
    start = "go"

    @state
    async def go(self, ctx, data):
        total = await ctx.call("calc.add", a=ctx.input["a"], b=ctx.input["b"])
        await ctx.write("sum", {"value": total})
        return Done
