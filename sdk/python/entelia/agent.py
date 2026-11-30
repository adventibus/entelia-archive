"""Declaring an agent (docs/plans/0.0.5.md §1, §3): a graph of states. A state's decorator declares
only what it MAY do — the states it may go to and the effects and agents it may start — and its body
decides, returning exactly one transition (or pending):

    class Research(Agent):
        name = "research"
        version = "1.0.0"
        web = effect_ref("search:web", "^1")
        reviewer = agent_ref("reviewer", "^1")

        @state(start=True, to=["gather", FINISH], uses={web: 8})
        def plan(self, ctx):
            if not ctx.input.get("queries"):
                return ctx.finish([])
            return ctx.emit([self.web(q=q) for q in ctx.input["queries"]], label="search", to="gather")

The class compiles to a canonical definition (`Research.definition()`) the engine compiles again
and checks; the SDK makes no decision the engine owns.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, ClassVar

from .protocol import canonical, digest as hex_digest

FINISH = "finish"
FAIL = "fail"


class AgentDefinitionError(TypeError):
    """An agent class does not follow the rules."""


@dataclass(frozen=True)
class Call:
    """One invocation of an effect import, as an item of `ctx.emit`."""

    alias: str
    args: dict[str, Any]

    def item(self) -> dict[str, Any]:
        return {"kind": "effect", "import": self.alias, "args": self.args}


@dataclass(frozen=True)
class Timer:
    """A timer, as an item of `ctx.emit` (its promise resolves ok when it fires)."""

    seconds: float

    def item(self) -> dict[str, Any]:
        s = self.seconds
        return {"kind": "timer", "seconds": int(s) if float(s).is_integer() else s}


def timer(seconds: float) -> Timer:
    return Timer(seconds)


@dataclass(frozen=True)
class Child:
    """One child of an agent import, as an item of `ctx.spawn`."""

    alias: str
    input: dict[str, Any]

    def item(self) -> dict[str, Any]:
        return {"import": self.alias, "input": self.input}


class _Ref:
    kind = ""

    def __init__(self, name: str, range: str = "*") -> None:
        self.name = name
        self.range = range
        self.alias: str | None = None

    def __set_name__(self, owner: type, alias: str) -> None:
        self.alias = alias

    def spec(self) -> dict[str, str]:
        return {self.kind: self.name, "range": self.range}


class EffectRef(_Ref):
    """An effect the agent imports; calling it describes an invocation for `ctx.emit`."""

    kind = "effect"

    def __call__(self, **args: Any) -> Call:
        return Call(self.alias or self.name, args)


class AgentRef(_Ref):
    """An agent the agent imports; calling it describes a child for `ctx.spawn`."""

    kind = "agent"

    def __call__(self, **input: Any) -> Child:
        return Child(self.alias or self.name, input)


def effect_ref(name: str, range: str = "*") -> EffectRef:
    return EffectRef(name, range)


def agent_ref(name: str, range: str = "*") -> AgentRef:
    return AgentRef(name, range)


@dataclass
class StateDecl:
    to: list[str]
    uses: dict[Any, int] = field(default_factory=dict)
    start: bool = False


def state(*, to: list[str] | tuple[str, ...], uses: dict[Any, int] | None = None, start: bool = False):
    """Declare a method as a state: `to` the states it may go to (and FINISH, FAIL), `uses` the
    imports it may start with a maximum per transition."""

    def mark(fn):
        fn.__entelia_state__ = StateDecl(list(to), dict(uses or {}), start)
        return fn

    return mark


WORKSPACE_ACCESS = ("none", "read", "write")


class Agent:
    """A graph of states. Subclasses set `name`, `version`, import attributes and `@state` methods."""

    name: ClassVar[str]
    version: ClassVar[str] = "0.1.0"
    description: ClassVar[str] = ""
    workspace: ClassVar[str] = "none"
    input_schema: ClassVar[dict[str, Any] | None] = None

    @classmethod
    def _states(cls) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for klass in reversed(cls.__mro__):
            for key, value in vars(klass).items():
                if getattr(value, "__entelia_state__", None) is not None:
                    found[key] = value
        return found

    @classmethod
    def _imports(cls) -> dict[str, _Ref]:
        found: dict[str, _Ref] = {}
        for klass in reversed(cls.__mro__):
            for key, value in vars(klass).items():
                if isinstance(value, _Ref):
                    found[key] = value
        return found

    @classmethod
    def _start(cls) -> str:
        starts = [n for n, f in cls._states().items() if f.__entelia_state__.start]
        if len(starts) != 1:
            raise AgentDefinitionError(f"{cls.__name__}: exactly one state is the start (found {starts})")
        return starts[0]

    @classmethod
    def _alias(cls, key: Any) -> str:
        if isinstance(key, _Ref):
            if key.alias is None:
                raise AgentDefinitionError(f"{cls.__name__}: {key.name} is not a class attribute")
            return key.alias
        return str(key)

    @classmethod
    def _check(cls) -> None:
        """Local checks, with clear messages (the engine compiles the definition again)."""
        if not getattr(cls, "name", None):
            raise AgentDefinitionError(f"{cls.__name__} has no name")
        if cls.workspace not in WORKSPACE_ACCESS:
            raise AgentDefinitionError(f"{cls.__name__}.workspace is one of {WORKSPACE_ACCESS}")
        states = cls._states()
        if not states:
            raise AgentDefinitionError(f"{cls.__name__} has no @state")
        cls._start()
        imports = cls._imports()
        for s, fn in states.items():
            if s in (FINISH, FAIL) or s.startswith("_") or hasattr(Agent, s):
                raise AgentDefinitionError(f"{cls.__name__}: {s!r} is reserved, not a state name")
            d = fn.__entelia_state__
            for t in d.to:
                if t not in states and t not in (FINISH, FAIL):
                    raise AgentDefinitionError(f"{cls.__name__}.{s}: to {t!r} is not a state, FINISH or FAIL")
            if not d.to:
                raise AgentDefinitionError(f"{cls.__name__}.{s}: a state goes somewhere (to=[...])")
            for k, n in d.uses.items():
                if cls._alias(k) not in imports:
                    raise AgentDefinitionError(f"{cls.__name__}.{s}: uses {cls._alias(k)!r}, which is not an import")
                if not isinstance(n, int) or n < 1:
                    raise AgentDefinitionError(f"{cls.__name__}.{s}: the maximum for {cls._alias(k)!r} is at least 1")

    @classmethod
    def definition(cls) -> dict[str, Any]:
        """The canonical definition (the same bytes from every SDK)."""
        cls._check()
        doc = inspect.cleandoc(cls.__dict__.get("__doc__") or "").split("\n\n")[0]
        d: dict[str, Any] = {
            "kind": "agent",
            "name": cls.name,
            "version": cls.version,
            "description": cls.description or doc,
            "workspace": cls.workspace,
            "input_schema": cls.input_schema,
            "imports": {a: r.spec() for a, r in sorted(cls._imports().items())},
            "start": cls._start(),
            "states": {
                s: {"to": list(fn.__entelia_state__.to),
                    "uses": {cls._alias(k): n for k, n in fn.__entelia_state__.uses.items()}}  # fmt: skip
                for s, fn in cls._states().items()
            },
        }
        return d

    @classmethod
    def digest(cls) -> str:
        return "sha256:" + hex_digest(cls.definition())

    @classmethod
    def canonical(cls) -> bytes:
        return canonical(cls.definition())


__all__ = [
    "FAIL",
    "FINISH",
    "Agent",
    "AgentDefinitionError",
    "AgentRef",
    "Call",
    "Child",
    "EffectRef",
    "Timer",
    "agent_ref",
    "effect_ref",
    "state",
    "timer",
]
