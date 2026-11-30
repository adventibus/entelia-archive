"""Effects: the outside world, reached only through the engine (docs/plans/0.0.5.md §3.3).

    @effect("math:add", policy="read_only", version="1.0.0")
    async def add(a: float, b: float) -> float:
        return a + b

    @effect("pay:charge", policy="non_repeatable", version="1.0.0", reconcile=True)
    async def charge(ctx: EffectContext, amount: int) -> dict:
        return await provider.charge(amount, idempotency_key=ctx.key)

    @charge.reconcile
    async def _(ctx: EffectContext) -> Applied | Absent:
        found = await provider.lookup(ctx.key)
        return Applied(found) if found else Absent()

An agent never calls an effect: its transition emits an invocation, which the engine hands to a
worker serving the effect after the transition commits. The policy says what a repeat means (there
is no default, because a wrong one breaks recovery):

    read_only       no side effect: run again freely
    idempotent      running twice is the same as once
    deduplicated    the effect takes the invocation key (`ctx.key`) and applies each key once
    non_repeatable  run at most once; a lost run is Unknown, never re-run by the engine

The result is written to the object the engine grants (never sent inline) and reported by
reference. The input schema comes from the signature, the output schema from the return annotation.
A parameter named `ctx` (or annotated `EffectContext`) receives the invocation's context.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .protocol import Workspace, digest

POLICIES = ("read_only", "idempotent", "deduplicated", "non_repeatable")
WORKSPACE_NEEDS = ("none", "read", "write")


class EffectError(RuntimeError):
    """An effect failed. `kind` classifies it (`failed`, `invalid`, `unavailable`, `refused`,
    `blocked`, `indeterminate`); an effect raises it to fail with a class of its own."""

    def __init__(self, message: str, kind: str = "failed", details: Any = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.details = details

    def to_json(self) -> dict[str, Any]:
        return {"class": self.kind, "message": str(self), "details": self.details}


@dataclass
class EffectContext:
    """What an effect sees of its invocation."""

    invocation: str
    effect: str
    version: str
    key: str
    run: str
    attempt: int
    args: dict[str, Any] = field(default_factory=dict)
    workspace: Workspace | None = None
    progress: Callable[[str, float | None], None] = field(default=lambda message, fraction=None: None)
    _cancelled: list[bool] = field(default_factory=lambda: [False])

    @property
    def cancelled(self) -> bool:
        """The agent cancelled this invocation (a request: stop if you can)."""
        return self._cancelled[0]

    @property
    def agent(self) -> str:
        return self.invocation.rpartition("/")[0]


@dataclass(frozen=True)
class Applied:
    """A reconcile answer: the key was applied; this is that execution's result (or failure)."""

    result: Any = None
    failed: bool = False


@dataclass(frozen=True)
class Absent:
    """A reconcile answer: the key was never applied, and the provider now refuses it."""


@dataclass(frozen=True)
class EffectDefinition:
    name: str
    version: str
    policy: str
    timeout: float
    workspace: str
    reconcile: bool
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    fn: Callable[..., Any]
    context_parameter: str | None

    def definition(self) -> dict[str, Any]:
        """The canonical definition this effect publishes."""
        return {
            "kind": "effect",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "policy": self.policy,
            "reconcile": self.reconcile,
            "timeout": self.timeout,
            "workspace": self.workspace,
        }

    def digest(self) -> str:
        return "sha256:" + digest(self.definition())


def _context_parameter(fn: Callable[..., Any], hints: dict[str, Any]) -> str | None:
    for name in inspect.signature(fn).parameters:
        if name == "ctx" or hints.get(name) is EffectContext:
            return name
    return None


def schemas_of(fn: Callable[..., Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(input schema, output schema) from a function's signature and annotations."""
    from pydantic import TypeAdapter, create_model

    hints = inspect.get_annotations(fn, eval_str=True)
    skip = _context_parameter(fn, hints)
    fields: dict[str, Any] = {}
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD) or name == skip:
            continue
        default = ... if param.default is param.empty else param.default
        fields[name] = (hints.get(name, Any), default)
    input_schema = create_model(f"{fn.__name__}_input", **fields).model_json_schema()
    input_schema.pop("title", None)
    output_schema = None
    if "return" in hints and hints["return"] not in (None, type(None)):
        try:
            output_schema = TypeAdapter(hints["return"]).json_schema()
        except Exception:
            output_schema = None
    return input_schema, output_schema


def effect(
    name: str,
    *,
    policy: str,
    version: str = "0.1.0",
    workspace: str = "none",
    timeout: float = 60.0,
    description: str | None = None,
    input_schema: dict[str, Any] | None = None,
    reconcile: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Declare a function as an effect; a `Worker` given it serves it."""
    if ":" not in name:
        raise ValueError(f"an effect is named <namespace>:<operation>, not {name!r}")
    if policy not in POLICIES:
        raise ValueError(f"policy is one of {POLICIES} (what a repeat of the call means)")
    if workspace not in WORKSPACE_NEEDS:
        raise ValueError(f"workspace is one of {WORKSPACE_NEEDS}")

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        found_input, output = schemas_of(fn)
        hints = inspect.get_annotations(fn, eval_str=True)
        fn.__entelia_effect__ = EffectDefinition(  # type: ignore[attr-defined]
            name=name,
            version=version,
            policy=policy,
            timeout=timeout,
            workspace=workspace,
            reconcile=reconcile,
            description=(description or inspect.getdoc(fn) or "").strip(),
            input_schema=input_schema or found_input,
            output_schema=output,
            fn=fn,
            context_parameter=_context_parameter(fn, hints),
        )

        def set_reconcile(check: Callable[..., Any]) -> Callable[..., Any]:
            if not reconcile:
                raise ValueError(f"{name}: declare reconcile=True to give it a reconcile hook")
            fn.__entelia_reconcile__ = check  # type: ignore[attr-defined]
            return check

        fn.reconcile = set_reconcile  # type: ignore[attr-defined]
        return fn

    return decorate


def definition_of(fn: Any) -> EffectDefinition:
    if isinstance(fn, EffectDefinition):
        return fn
    found = getattr(fn, "__entelia_effect__", None)
    if found is None:
        raise TypeError(f"{fn!r} is not an effect: decorate it with @effect")
    return found


__all__ = [
    "POLICIES",
    "Absent",
    "Applied",
    "EffectContext",
    "EffectDefinition",
    "EffectError",
    "definition_of",
    "effect",
    "schemas_of",
]
