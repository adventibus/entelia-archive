"""Two children add in parallel; the parent waits for both, asks a person, then scales the sum.

    entelia engine install          # once: the engine binary (or build it: cargo build -p entelia-engine)
    python examples/quickstart.py

The engine keeps the state in `.entelia/` (SQLite and files): stop this script at any point, run
it again, and the run continues from its last committed step.
"""

from __future__ import annotations

import asyncio
import sys

from entelia import Agent, Done, Runtime, Spawn, Wait, effect, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


class Add(Agent):
    name = "quickstart:add"
    version = "1.0.0"
    requires = {"math:add": "^1"}
    start = "add"

    @state
    async def add(self, ctx, data):
        return Done(await ctx.effect("math:add", a=ctx.input["a"], b=ctx.input["b"]))


class Total(Agent):
    name = "quickstart:total"
    version = "1.0.0"
    spawns = ["quickstart:add"]
    start = "split"

    @state
    async def split(self, ctx, data):
        children = {
            "left": ("quickstart:add", {"a": 1, "b": 2}),
            "right": ("quickstart:add", {"a": 3, "b": 4}),
        }
        return Spawn(children, then="join")

    @state
    async def join(self, ctx, data):
        return Wait(join=["left", "right"], then="ask")

    @state
    async def ask(self, ctx, data):
        data["sum"] = sum(child["result"] for child in await ctx.children())
        question = {
            "name": "scale",
            "question": f"The sum is {data['sum']}. Multiply by?",
            "schema": {"type": "integer"},
        }
        return Wait(answer=question, then="finish")

    @state
    async def finish(self, ctx, data):
        return Done({"total": data["sum"] * ctx.woke["answer"]})


async def main(folder: str = ".entelia", scale: int | None = None) -> dict:
    async with Runtime(folder, agents=[Add, Total], effects=[add]) as rt:
        runs = {r["id"] for r in await rt.client.runs()}
        run = "job1" if "job1" in runs else await rt.start("quickstart:total", run="job1")
        await rt.wait(run)
        for question in await rt.questions(run):
            print("asked:", question["question"])
            await rt.answer(
                question["question_id"], scale if scale is not None else int(input("> "))
            )
        result = await rt.result(run)
        print("total:", result["total"])
        return result


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
