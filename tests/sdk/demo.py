"""Agents and effects the SDK tests run, in this process or in worker processes
(`entelia worker --agents tests.sdk.demo --effects tests.sdk.demo`)."""

from __future__ import annotations

import os
from pathlib import Path

from entelia import Agent, Done, EffectContext, EffectError, Spawn, Wait, effect, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


@effect("files:note", policy="idempotent", version="1.0.0", workspace="write")
def note(ctx: EffectContext, path: str, text: str) -> str:
    """Write a file in the run's workspace."""
    ctx.workspace.write(path, text)
    return path


@effect("demo:fail", policy="read_only", version="1.0.0")
def fail(why: str) -> str:
    raise EffectError(why, "rejected", {"why": why})


@effect("demo:count", policy="idempotent", version="1.0.0")
def count(ctx: EffectContext, name: str) -> int:
    """Count calls in a file named by $DEMO_COUNTS (to see what ran twice)."""
    path = Path(os.environ["DEMO_COUNTS"]) / name
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    return n


@effect("demo:key", policy="deduplicated", version="1.0.0")
def key(ctx: EffectContext) -> str:
    return ctx.key


class Add(Agent):
    name = "demo:add"
    version = "1.0.0"
    requires = {"math:add": "^1"}
    start = "add"

    @state
    async def add(self, ctx, data):
        value = await ctx.effect("math:add", a=ctx.input["a"], b=ctx.input["b"])
        await ctx.publish("sum", {"value": value})
        return Done(value)


class Total(Agent):
    name = "demo:total"
    version = "1.0.0"
    spawns = ["demo:add"]
    start = "split"

    @state
    async def split(self, ctx, data):
        return Spawn(
            {"left": ("demo:add", {"a": 1, "b": 2}), "right": ("demo:add", {"a": 3, "b": 4})},
            then="join",
        )

    @state
    async def join(self, ctx, data):
        return Wait(join=["left", "right"], then="ask")

    @state
    async def ask(self, ctx, data):
        data["left"] = (await ctx.read("sum", by="left")).payload["value"]
        kids = {k["name"]: k["result"] for k in await ctx.children()}
        data["right"] = kids["right"]
        return Wait(
            answer={"name": "scale", "question": "Multiply by?", "schema": {"type": "integer"}},
            then="finish",
        )

    @state
    async def finish(self, ctx, data):
        return Done({"total": (data["left"] + data["right"]) * ctx.woke["answer"]})


class Writer(Agent):
    name = "demo:writer"
    version = "1.0.0"
    requires = {"files:note": "^1"}
    workspace = "write"
    start = "write"

    @state
    async def write(self, ctx, data):
        return Done(await ctx.effect("files:note", path="notes/a.txt", text=ctx.input["text"]))


class Careful(Agent):
    name = "demo:careful"
    version = "1.0.0"
    requires = {"demo:fail": "^1"}
    start = "try_it"

    @state
    async def try_it(self, ctx, data):
        try:
            await ctx.effect("demo:fail", why="no stock")
        except EffectError as exc:
            return Done({"kind": exc.kind, "message": str(exc)})
        return Done("unexpected")


class Counter(Agent):
    """Calls demo:count, then (with $DEMO_HANG set) hangs: a killed worker's step reruns elsewhere."""

    name = "demo:counter"
    version = "1.0.0"
    requires = {"demo:count": "^1"}
    start = "go"

    @state
    async def go(self, ctx, data):
        n = await ctx.effect("demo:count", name=ctx.run_id)
        if os.environ.get("DEMO_HANG"):
            Path(os.environ["DEMO_COUNTS"], ctx.run_id + ".hanging").write_text("1")
            import asyncio

            await asyncio.sleep(3600)
        return Done(n)


class Keys(Agent):
    name = "demo:keys"
    version = "1.0.0"
    requires = {"demo:key": "^1"}
    start = "go"

    @state
    async def go(self, ctx, data):
        first = await ctx.effect("demo:key")
        named = await ctx.effect("demo:key", key="order-7")
        return Done([first, named])
