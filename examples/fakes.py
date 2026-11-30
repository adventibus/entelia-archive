"""Controllable effects for the demos and their tests: each call's outcome comes from a script the
test (or the demo's `main`) sets, and a slow call waits on a gate the test opens, never on a sleep.

    SCRIPT[("fetch", "b", 1)] = "fail"        # source b fails on its first attempt
    SCRIPT[("fetch", "c", 1)] = "gate:c"      # source c waits until open_gate("c"), then ok
    SCRIPT[("fetch", "d", 1)] = "gate:d:fail" # waits, then fails

Gates are threading events, so they work for effects run on the worker's loop or in its threads.
A gated call stops early when the agent cancels it (the engine says so on the next heartbeat).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from entelia import EffectContext, EffectError, effect

SCRIPT: dict[tuple[str, str, int], str] = {}
CALLS: list[tuple[str, str, int]] = []
_gates: dict[str, threading.Event] = {}
_lock = threading.Lock()


def gate(name: str) -> threading.Event:
    with _lock:
        return _gates.setdefault(name, threading.Event())


def open_gate(name: str) -> None:
    gate(name).set()


def reset() -> None:
    SCRIPT.clear()
    CALLS.clear()
    with _lock:
        for g in _gates.values():
            g.set()  # release anything still waiting from an earlier run
        _gates.clear()


async def _play(ctx: EffectContext, kind: str, key: str, attempt: int, value: Any) -> Any:
    CALLS.append((kind, key, attempt))
    how = SCRIPT.get((kind, key, attempt), "ok")
    if how.startswith("gate:"):  # "gate:NAME" (then ok) or "gate:NAME:fail"
        _, name, *then = how.split(":")
        g = gate(name)
        while not g.is_set():
            if ctx.cancelled:
                raise EffectError(f"{kind} {key} was cancelled", "cancelled")
            await asyncio.sleep(0.05)
        how = then[0] if then else "ok"
    if how == "fail":
        raise EffectError(f"{kind} {key} failed (attempt {attempt})", "unavailable", {"key": key})
    return value


@effect("demo:fetch", policy="idempotent", version="1.0.0")
async def fetch(ctx: EffectContext, source: str, attempt: int = 1) -> dict:
    """Fetch one source (scripted: ok, fail, or gated)."""
    return await _play(ctx, "fetch", source, attempt, {"source": source, "attempt": attempt, "value": len(source) * 10})


@effect("demo:job", policy="idempotent", version="1.0.0")
async def job(ctx: EffectContext, name: str, attempt: int = 1) -> int:
    """Run one job (scripted)."""
    return await _play(ctx, "job", name, attempt, sum(map(ord, name)) % 97)


@effect("demo:lookup", policy="read_only", version="1.0.0")
async def lookup(ctx: EffectContext, q: str) -> dict:
    """Look up a term (scripted)."""
    return await _play(ctx, "lookup", q, 1, {"q": q, "answer": f"{q} is a test term"})


@effect("demo:summarize", policy="read_only", version="1.0.0")
async def summarize(ctx: EffectContext, text: str) -> str:
    """Summarize a text (its first five words)."""
    return " ".join(text.split()[:5])


ALL = [fetch, job, lookup, summarize]
