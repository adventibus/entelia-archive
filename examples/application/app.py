"""An application on entelia: the conventions a whole system shares, given to the runtime from
the configuration (`application:` in entelia.yaml), so that `entelia run`, `entelia serve` and
the console all build the same runtime.

    Application(settings, base)
      runtime_options()   the artifact envelope (every artifact carries the system's `origin`)
                          and the state agents read (`ctx.state()`: the steps done so far)
      register(registrar) the system's agents: `intake` hands a note to `stamp`

A larger system gives its envelope, its session layout views, its state and
its agents and tool servers the same way.
"""

from __future__ import annotations

from typing import Any

from entelia import Agent, Done, Spawn, Wait, state
from entelia.sdk.contracts import Artifact


class Stamped(Artifact):
    """The system's envelope: every artifact says which system made it."""

    origin: str = ""


async def steps_done(tree: list[Any], read: Any, spec_of: Any) -> dict[str, Any]:
    """The system's state: the agents that finished, in id order."""
    return {"done": sorted(r.name or r.id for r in tree if r.status == "succeeded")}


class Intake(Agent):
    start = "hand"

    @state
    async def hand(self, ctx, data):
        return Spawn({"stamp": ("app:stamp", {"note": ctx.input["note"]})}, then="wait")

    @state
    async def wait(self, ctx, data):
        return Wait(join=["stamp"], then="report")

    @state
    async def report(self, ctx, data):
        stamped = await ctx.read("stamped", by="stamp")
        seen = await ctx.state()
        await ctx.write("intake_report", {"note": stamped.payload["note"], "seen": seen})
        return Done


class Stamp(Agent):
    start = "go"

    @state
    async def go(self, ctx, data):
        origin = ctx.service("app.origin")
        await ctx.write("stamped", {"note": ctx.input["note"].upper()}, origin=origin)
        return Done


class Application:
    def __init__(self, settings: dict[str, Any], base: Any = None) -> None:
        unknown = sorted(set(settings) - {"origin"})
        if unknown:
            raise ValueError(f"unknown settings {unknown}")
        self.origin = str(settings.get("origin") or "example")

    def runtime_options(self) -> dict[str, Any]:
        return {"envelope": Stamped, "state": steps_done}

    def register(self, registrar: Any) -> None:
        registrar.provide("app.origin", self.origin)
        registrar.agents.register("app:intake", Intake, spawns=["app:stamp"], reads=["stamped"],
                                  writes=["intake_report"])  # fmt: skip
        registrar.agents.register("app:stamp", Stamp, writes=["stamped"])
