"""The model's built-in tools: the parts of `ctx` a model drives directly, as ADK function tools.

    session_status    always: what ran, which artifacts exist, which of its agents are ready
    read_input        when the agent declares reads: an artifact of the session (`ctx.input`)
    write_output      when the agent declares writes: one of its outputs (`ctx.write`)
    run_state         when the agent may read any type: the cumulative state (`ctx.state`)

Each goes through `ctx`, so the agent's contract still decides what may be read or written, and
each effect is journaled and traced like code's. A refused call comes back to the model as
`{"error": ...}` so it can correct itself.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ..runtime.spec import ANY_TYPE

ToolFunction = Callable[..., Awaitable[dict[str, Any]]]


def _refusal(exc: Exception) -> dict[str, Any]:
    return {"error": f"{type(exc).__name__}: {exc}"}


def session_status(ctx: Any) -> ToolFunction:
    async def session_status() -> dict[str, Any]:
        """What has run in this session (each agent call's status and what it wrote), which
        artifact types exist, and for each agent you may call: what it reads and writes, whether
        its reads all exist (ready) and whether its writes already exist (done)."""
        return dict(await ctx.status())

    return session_status


def read_input(ctx: Any) -> ToolFunction:
    readable = [*(ctx.agent.reads or ()), *ctx.agent.optional_reads]

    async def read_input(artifact_type: str) -> dict[str, Any]:
        """Read an artifact of the session by its type: its payload, summary and facts."""
        try:
            artifact = await ctx.input(artifact_type)
        except (PermissionError, KeyError) as exc:
            return _refusal(exc)
        return artifact.model_dump(exclude={"schema_version", "fallback"})

    names = "any type listed by session_status" if ANY_TYPE in readable else ", ".join(readable)
    read_input.__doc__ = f"{read_input.__doc__} Readable types: {names}."
    return read_input


def run_state(ctx: Any) -> ToolFunction:
    async def run_state() -> dict[str, Any]:
        """The run's cumulative state: for each stage that ran (here or in an attached session),
        its summary, structured facts, assumptions and the artifact types it wrote."""
        return dict(await ctx.state())

    return run_state


def write_output(ctx: Any) -> ToolFunction:
    writable = list(ctx.agent.writes or ())

    async def write_output(
        artifact_type: str,
        payload: dict[str, Any],
        summary: str = "",
        assumptions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Write one of your outputs: its type, its payload (a JSON object), a one-paragraph
        summary and the assumptions it rests on. Writing a type again replaces it."""
        try:
            await ctx.write(
                artifact_type, payload, summary=summary, assumptions=list(assumptions or [])
            )
        except (PermissionError, ValueError) as exc:
            return _refusal(exc)
        return {"written": artifact_type}

    write_output.__doc__ = f"{write_output.__doc__} Your output types: {', '.join(writable)}."
    return write_output


def builtin_tools(ctx: Any) -> list[ToolFunction]:
    """The built-in tools for this agent: by what its contract declares."""
    found: list[ToolFunction] = []
    if hasattr(ctx, "status"):
        found.append(session_status(ctx))
    if hasattr(ctx, "input") and (ctx.agent.reads or ctx.agent.optional_reads):
        found.append(read_input(ctx))
    if hasattr(ctx, "write") and ctx.agent.writes:
        found.append(write_output(ctx))
    if hasattr(ctx, "state") and ANY_TYPE in ctx.agent.optional_reads:
        found.append(run_state(ctx))
    return found


__all__ = ["builtin_tools", "read_input", "run_state", "session_status", "write_output"]
