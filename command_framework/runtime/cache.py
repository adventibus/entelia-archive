"""A cache of agent results across sessions, for agents that opt in (`cache: true`).

    run_agent_async(..., cache=store)        # any store; the stack keeps one session for it

An agent that declares `cache: true` is looked up before it runs. The key covers what decides its
result: the agent's own files (its folder: agent.yaml, agent.py, helpers there), its mode, its call
arguments and the run's parameters, the scenario, the payload of every input it declares that
exists, and its `cache_version`. A hit writes the cached artifacts through `ctx.write` (contracts
still apply) and the agent does not run; a successful run stores what it wrote.

What the key cannot see: code outside the agent's folder and the tools it calls. When either
changes in a way that changes results, raise the agent's `cache_version`.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from .artifacts import Artifact
from .durable import digest, dumps

if TYPE_CHECKING:
    from .context import Context

CACHE_DIR = "cache"


def folder_digest(spec: Any) -> str:
    """The sha256 of every file in the agent's folder (paths and contents), caches left out."""
    sha = hashlib.sha256()
    for path in sorted(p for p in spec.folder.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        sha.update(path.relative_to(spec.folder).as_posix().encode())
        sha.update(path.read_bytes())
    return sha.hexdigest()


async def cache_key(ctx: Context) -> str:
    """What decides this call's result (see the module)."""
    inputs = {}
    for artifact_type in [*(ctx.agent.reads or ()), *ctx.agent.optional_reads]:
        try:
            store, path = ctx._path_of((artifact_type,))
        except KeyError:
            continue
        if await store.exists(path):
            inputs[artifact_type] = digest(json.loads(await store.get(path)).get("payload"))
    return digest(
        {
            "agent": ctx.agent.id,
            "code": folder_digest(ctx.agent),
            "version": ctx.agent.cache_version,
            "mode": ctx.agent_mode,
            "parameters": ctx.parameters,
            "scenario": digest(ctx.scenario),
            "inputs": inputs,
        }
    )


def entry_path(key: str) -> str:
    return f"{CACHE_DIR}/{key[:2]}/{key}.json"


async def restore(cache: Any, key: str, ctx: Context) -> bool:
    """Write the cached artifacts of `key` through `ctx`; False on a miss."""
    path = entry_path(key)
    if not await cache.exists(path):
        return False
    for artifact in json.loads(await cache.get(path))["artifacts"]:
        await ctx.write(Artifact.model_validate(artifact))
    return True


async def keep(cache: Any, key: str, ctx: Context) -> None:
    """Store what the call wrote under `key`."""
    artifacts = [json.loads(await ctx._run.store.get(p)) for p in ctx.written.values()]
    entry = {"agent": ctx.agent.id, "artifacts": artifacts}
    await cache.write(entry_path(key), dumps(entry), "application/json")


__all__ = ["CACHE_DIR", "cache_key", "entry_path", "folder_digest", "keep", "restore"]
