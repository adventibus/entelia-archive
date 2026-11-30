"""What the demo tests read from the engine: the whole timeline and promise list (following
pages), and waiting for a condition."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

EXAMPLES = Path(__file__).resolve().parents[1]


async def events(client, run: str) -> list[dict[str, Any]]:
    out, cursor = [], 0
    while True:
        page = await client.steps(run, cursor=cursor, limit=500)
        out += page["items"]
        if not page.get("next"):
            return out
        cursor = int(page["next"])


async def committed(client, run: str, agent: str | None = None) -> list[tuple[str, str, str]]:
    """(from, action, to) of every commit of an agent (the root by default), in order."""
    agent = agent or run
    return [(e["detail"]["from"], e["detail"]["action"], e["detail"]["to"])
            for e in await events(client, run)
            if e["kind"] == "step.committed" and e["detail"]["agent"] == agent]  # fmt: skip


async def promises(client, run: str, **filters: Any) -> list[dict[str, Any]]:
    out, cursor = [], None
    while True:
        page = await client.promises(run, cursor=cursor, limit=1000, **filters)
        out += page["items"]
        if not page.get("next"):
            return out
        cursor = page["next"]


async def until(check, timeout: float = 30, every: float = 0.1):
    """The first truthy value of `check()` (sync or async), or a TimeoutError."""
    deadline = time.monotonic() + timeout
    while True:
        got = check()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        await asyncio.sleep(every)
