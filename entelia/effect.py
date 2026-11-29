"""Effects: the outside world an agent reaches through the engine (`ctx.effect`).

    @effect("math:add", policy="read_only")
    async def add(a: float, b: float) -> float:
        return a + b

    @effect("files:write", policy="idempotent", workspace="write")
    def write(ctx: EffectContext, path: str, text: str) -> str:   # blocking: runs in a thread
        ctx.workspace.write(path, text)
        return path

An effect is named `<namespace>:<operation>` and declares its policy, which says what a repeat
means; there is no default, because a wrong one breaks recovery:

    read_only       no side effect: run again freely
    idempotent      running twice is the same as once: a recorded result is reused
    deduplicated    the effect takes the invocation key (`ctx.key`) and deduplicates by it
    non_repeatable  sent at most once: a rerun that finds it sent or unknown is blocked until an
                    operator resolves it

The input schema comes from the signature, the output schema from the return annotation. A
parameter named `ctx` (or annotated `EffectContext`) receives the invocation's context.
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


class EffectBlocked(EffectError):
    """A non-repeatable effect may have run already: the step cannot go on until an operator
    resolves the invocation. The engine faults the step whatever the state does."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "blocked")


@dataclass
class EffectContext:
    """What an effect sees of its invocation."""

    invocation: str
    effect: str
    version: str
    key: str
    run: str
    agent: str
    policy: dict[str, Any]
    workspace: Workspace | None = None
    progress: Callable[[str, float | None], None] = field(
        default=lambda message, fraction=None: None
    )


@dataclass(frozen=True)
class EffectDefinition:
    name: str
    version: str
    policy: str
    timeout: float
    workspace: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    fn: Callable[..., Any]
    context_parameter: str | None

    def definition(self) -> dict[str, Any]:
        """The definition this effect registers (protocol §3.2)."""
        declared = {
            "kind": "effect",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "policy": {"kind": self.policy, "timeout": self.timeout},
            "workspace": self.workspace,
        }
        return {**declared, "digest": "sha256:" + digest(declared)}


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
            description=(description or inspect.getdoc(fn) or "").strip(),
            input_schema=input_schema or found_input,
            output_schema=output,
            fn=fn,
            context_parameter=_context_parameter(fn, hints),
        )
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
    "EffectBlocked",
    "EffectContext",
    "EffectDefinition",
    "EffectError",
    "definition_of",
    "effect",
    "schemas_of",
]
