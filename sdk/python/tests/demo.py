"""Agents and effects the SDK tests run, in this process or in worker processes
(`entelia worker --agents demo --effects demo`)."""

from __future__ import annotations

import os
from pathlib import Path

from entelia import FAIL, FINISH, Agent, All, EffectContext, EffectError, First, agent_ref, effect, effect_ref, state, timer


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
    raise EffectError(why, "refused", {"why": why})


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
    """Adds its two inputs with one effect call."""

    name = "demo:add"
    version = "1.0.0"
    plus = effect_ref("math:add", "^1")

    @state(start=True, to=["done"], uses={plus: 1})
    def add(self, ctx):
        return ctx.emit(self.plus(a=ctx.input["a"], b=ctx.input["b"]), label="sum", to="done")

    @state(to=[FINISH, FAIL])
    def done(self, ctx):
        s = ctx.promises("sum")
        if not s.all_resolved:
            return ctx.pending()
        return ctx.finish(s[0].value) if s[0].ok else ctx.fail(s[0].error)


class Total(Agent):
    """Spawns two adders, joins both, asks for a factor, and multiplies."""

    name = "demo:total"
    version = "1.0.0"
    adder = agent_ref("demo:add", "^1")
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
        return ctx.emit(self.ask(question="Multiply by?", schema={"type": "integer"}), label="factor", to="multiply")

    @state(to=[FINISH])
    def multiply(self, ctx):
        f = ctx.promises("factor")
        if not f.all_resolved:
            return ctx.pending()
        return ctx.finish({"total": ctx.data["sum"] * f[0].value})


class Writer(Agent):
    name = "demo:writer"
    version = "1.0.0"
    workspace = "write"
    write = effect_ref("files:note", "^1")

    @state(start=True, to=["done"], uses={write: 1})
    def go(self, ctx):
        return ctx.emit(self.write(path="notes/a.txt", text=ctx.input["text"]), label="w", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        w = ctx.promises("w")
        return ctx.finish(w[0].value) if w.all_resolved else ctx.pending()


class Careful(Agent):
    """An effect error reaches the agent as a failed promise with its class."""

    name = "demo:careful"
    version = "1.0.0"
    bad = effect_ref("demo:fail", "^1")

    @state(start=True, to=["check"], uses={bad: 1})
    def try_it(self, ctx):
        return ctx.emit(self.bad(why="no stock"), label="try", to="check")

    @state(to=[FINISH])
    def check(self, ctx):
        t = ctx.promises("try")
        if not t.all_resolved:
            return ctx.pending()
        return ctx.finish({"status": t[0].status, "error": t[0].error})


class Race(Agent):
    """First of three adders wins; a timer bounds the wait; the losers are cancelled."""

    name = "demo:race"
    version = "1.0.0"
    plus = effect_ref("math:add", "^1")

    @state(start=True, to=["arm"], uses={plus: 3})
    def go(self, ctx):
        return ctx.emit([self.plus(a=i, b=i) for i in range(3)], label="tries", to="arm")

    @state(to=["wait"])
    def arm(self, ctx):
        return ctx.emit(timer(30), label="deadline", to="wait")

    @state(to=["take", "late"])
    def wait(self, ctx):
        if ctx.joinable(First("tries")):
            return ctx.join(First("tries"), to="take")
        if ctx.joinable(All("deadline")):
            return ctx.join(All("deadline"), to="late")
        return ctx.pending()

    @state(to=[FINISH])
    def take(self, ctx):
        return ctx.finish({"first": [r.value for r in ctx.results("tries")]})

    @state(to=[FAIL])
    def late(self, ctx):
        return ctx.fail("too late")


class Counter(Agent):
    """Calls demo:count, then (with $DEMO_HANG set) hangs: a killed worker's step reruns elsewhere."""

    name = "demo:counter"
    version = "1.0.0"
    counter = effect_ref("demo:count", "^1")

    @state(start=True, to=["done"], uses={counter: 1})
    def go(self, ctx):
        return ctx.emit(self.counter(name=ctx.run), label="n", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        n = ctx.promises("n")
        if not n.all_resolved:
            return ctx.pending()
        if os.environ.get("DEMO_HANG"):
            Path(os.environ["DEMO_COUNTS"], ctx.run + ".hanging").write_text("1")
            import time

            time.sleep(3600)
        return ctx.finish(n[0].value)


class Keys(Agent):
    name = "demo:keys"
    version = "1.0.0"
    k = effect_ref("demo:key", "^1")

    @state(start=True, to=["done"], uses={k: 2})
    def go(self, ctx):
        return ctx.emit([self.k(), self.k()], label="keys", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        ks = ctx.promises("keys")
        return ctx.finish(ks.values()) if ks.all_resolved else ctx.pending()
