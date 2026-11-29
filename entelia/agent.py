"""Writing an agent: a class of `@state` methods, each returning what happens next.

    class Total(Agent):
        name = "demo:total"
        version = "1.0.0"
        requires = {"math:add": "^1"}        # effects this agent may call (version ranges)
        spawns = ["demo:add"]
        start = "split"

        @state
        async def split(self, ctx, data):
            data["sum"] = await ctx.effect("math:add", a=1, b=2)
            return Spawn({"left": ("demo:add", {"a": 1})}, then="wait")

        @state
        async def wait(self, ctx, data):
            return Wait(join=["left"], then="done")

        @state
        async def done(self, ctx, data):
            return Done({"sum": data["sum"]})

A state returns a state name, `Spawn`, `Wait`, `Done` or `Done(result)`; raising is a fault.
Nothing durable lives on `self`: later states see only `data` (and `ctx.woke` in the state a wait
woke). The engine owns every decision; the worker runs one state and reports what it asked for.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, ClassVar

from .protocol import digest


class AgentDefinitionError(TypeError):
    """An agent class or a state's result does not follow the rules."""


class ChildFailed(RuntimeError):
    """Raised by an agent whose required child did not succeed (a join does not promise it)."""


def state(fn):
    """Register a method as a state."""
    fn.__entelia_state__ = True
    return fn


@dataclass(frozen=True)
class Spawn:
    """Start children (`{name: (agent, input)}`) and go to `then`."""

    children: dict[str, tuple[str, dict[str, Any]]]
    then: str


@dataclass(frozen=True)
class Wait:
    """Wait for children (`join`), a person (`answer`) or time (`sleep` seconds), then go to
    `then`. A join may also end at `timeout` or when a message arrives (`messages`)."""

    then: str
    join: list[str] | None = None
    answer: dict[str, Any] | None = None  # {name, question, schema?, default?, timeout?}
    sleep: float | None = None
    on_fault: str | None = None
    timeout: float | None = None
    messages: bool = False


@dataclass(frozen=True)
class Finish:
    """The agent is done, with a result (JSON)."""

    result: Any = None


class _Done(Finish):
    def __call__(self, result: Any = None) -> Finish:
        return Finish(result)

    def __repr__(self) -> str:
        return "Done"


#: `return Done` ends the agent; `return Done(result)` ends it with a result.
Done = _Done()

WORKSPACE_MODES = ("none", "optional", "read", "write")


class Agent:
    """A state machine. Subclasses set `name`, `version` and `start`, and may declare
    `requires`/`optional` (effects by version range), `spawns`, `workspace`, `input_schema`."""

    name: ClassVar[str]
    version: ClassVar[str] = "0.1.0"
    start: ClassVar[str]
    description: ClassVar[str] = ""
    requires: ClassVar[dict[str, str]] = {}
    optional: ClassVar[dict[str, str]] = {}
    spawns: ClassVar[list[str]] = []
    workspace: ClassVar[str] = "optional"
    input_schema: ClassVar[dict[str, Any] | None] = None

    @classmethod
    def states(cls) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for klass in reversed(cls.__mro__):
            for key, value in vars(klass).items():
                if getattr(value, "__entelia_state__", False):
                    found[key] = value
        return found

    @classmethod
    def check(cls) -> None:
        states = cls.states()
        if not getattr(cls, "name", None):
            raise AgentDefinitionError(f"{cls.__name__} has no name")
        if getattr(cls, "start", None) not in states:
            raise AgentDefinitionError(f"{cls.__name__}.start names no state: {cls.start!r}")
        if cls.workspace not in WORKSPACE_MODES:
            raise AgentDefinitionError(f"{cls.__name__}.workspace is one of {WORKSPACE_MODES}")

    @classmethod
    def definition(cls) -> dict[str, Any]:
        """The definition this agent registers (protocol §3.1). The digest covers the declaration;
        a changed declaration under the same version is refused by the engine."""
        cls.check()
        names = list(cls.states())
        declared = {
            "kind": "agent",
            "name": cls.name,
            "version": cls.version,
            "description": cls.description
            or inspect.cleandoc(cls.__dict__.get("__doc__") or "").split("\n\n")[0],
            "states": [cls.start, *[s for s in names if s != cls.start]],
            "start": cls.start,
            "requires": dict(cls.requires),
            "optional": dict(cls.optional),
            "spawns": list(cls.spawns),
            "workspace": cls.workspace,
            "input_schema": cls.input_schema,
        }
        return {**declared, "digest": "sha256:" + digest(declared)}


def outcome_of(agent: type[Agent], result: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """(outcome, spawns) of a state's return value, for `complete` (protocol §6.2)."""
    states = agent.states()

    def known(name: str | None, what: str) -> str | None:
        if name is not None and name not in states:
            raise AgentDefinitionError(f"{agent.__name__}: {what} names no state: {name!r}")
        return name

    if isinstance(result, Finish):
        return {"finish": result.result}, {}
    if isinstance(result, str):
        return {"goto": known(result, "the next state")}, {}
    if isinstance(result, Spawn):
        spawns = {
            name: {"agent": child[0], "input": child[1] if len(child) > 1 else {}}
            for name, child in result.children.items()
        }
        return {"goto": known(result.then, "Spawn.then")}, spawns
    if isinstance(result, Wait):
        chosen = [k for k in ("join", "answer", "sleep") if getattr(result, k) is not None]
        if len(chosen) != 1:
            raise AgentDefinitionError(f"{agent.__name__}: a Wait has one of join/answer/sleep")
        known(result.then, "Wait.then")
        known(result.on_fault, "Wait.on_fault")
        if chosen[0] == "join":
            wait: dict[str, Any] = {
                "join": list(result.join or []),
                "on_fault": result.on_fault,
                "timeout": result.timeout,
                "messages": result.messages,
            }
        elif chosen[0] == "answer":
            if "name" not in (result.answer or {}):
                raise AgentDefinitionError(f"{agent.__name__}: a question has a name")
            wait = {"answer": dict(result.answer or {})}
        else:
            wait = {"sleep": result.sleep}
        return {"wait": wait, "then": result.then}, {}
    raise AgentDefinitionError(f"{agent.__name__}: a state returned {result!r}")


__all__ = [
    "Agent",
    "AgentDefinitionError",
    "ChildFailed",
    "Done",
    "Finish",
    "Spawn",
    "Wait",
    "outcome_of",
    "state",
]
