"""Two children add in parallel; the parent joins both, asks a person, then scales the sum.

    entelia engine install          # once: the engine binary (or build it: cargo build -p entelia-engine)
    python examples/quickstart.py

The engine keeps the state in `.entelia/` (SQLite and files): stop this script at any point, run
it again, and the run continues from its last committed step.
"""

from __future__ import annotations

import asyncio
import sys

from entelia import FINISH, Agent, All, Runtime, agent_ref, effect, effect_ref, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


class Add(Agent):
    """Adds its two inputs with one effect call."""

    name = "quickstart:add"
    version = "1.0.0"
    plus = effect_ref("math:add", "^1")

    @state(start=True, to=["done"], uses={plus: 1})
    def add(self, ctx):
        return ctx.emit(self.plus(a=ctx.input["a"], b=ctx.input["b"]), label="sum", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        s = ctx.promises("sum")
        if not s.all_resolved:
            return ctx.pending()  # runs again when the sum resolves
        return ctx.finish(s[0].value)


class Total(Agent):
    """Spawns two adders, joins both, asks a person for a factor, and multiplies."""

    name = "quickstart:total"
    version = "1.0.0"
    adder = agent_ref("quickstart:add", "^1")
    ask = effect_ref("human:ask", "^1")

    @state(start=True, to=["gather"], uses={adder: 2})
    def split(self, ctx):
        return ctx.spawn([self.adder(a=1, b=2), self.adder(a=3, b=4)], label="parts", to="gather")

    @state(to=["scale"])
    def gather(self, ctx):
        if not ctx.joinable(All("parts")):
            return ctx.pending()
        return ctx.join(All("parts"), to="scale")

    @state(to=["multiply"], uses={ask: 1})
    def scale(self, ctx):
        ctx.data["sum"] = sum(r.value for r in ctx.results("parts"))
        question = f"The sum is {ctx.data['sum']}. Multiply by?"
        return ctx.emit(self.ask(question=question, schema={"type": "integer"}), label="factor", to="multiply")

    @state(to=[FINISH])
    def multiply(self, ctx):
        f = ctx.promises("factor")
        if not f.all_resolved:
            return ctx.pending()
        return ctx.finish({"total": ctx.data["sum"] * f[0].value})


async def main(folder: str = ".entelia", scale: int | None = None) -> dict:
    async with Runtime(folder, agents=[Add, Total], effects=[add]) as rt:
        runs = {r["id"] for r in (await rt.client.runs())["items"]}
        run = "job1" if "job1" in runs else await rt.start("quickstart:total", run="job1")
        await rt.wait(run)
        for task in await rt.tasks():
            print("asked:", task["question"])
            await rt.answer(run, task["id"], scale if scale is not None else int(input("> ")))
        result = await rt.result(run)
        print("total:", result["total"])
        return result


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:2]))
