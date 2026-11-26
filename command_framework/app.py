"""The application's interface: runs named by their session, nothing else.

    sessions = Sessions(tools_of)            # tools_of(session) -> the tools bound to it
    await sessions.start("s1", registry, "notes_digest", scenario=..., parameters=...)
    await sessions.status("s1")              # the status board: where the run is
    await sessions.answer("s1", {"digest:tone": "short"})   # a person's answers, into the session
    await sessions.resume("s1", registry, "notes_digest", rerun_from="digest")
    await sessions.episodes("s1")            # each agent call: given, did, decided, produced
    await sessions.fork("s1", "s2", edits={"documents": payload})   # a new session, same context
    await sessions.attach("s3", "s1")        # s1's artifacts, index and state copied into s3

A session holds everything a run is (scenario, parameters, journal, artifacts, state, answers),
so an application keeps only its id. What a deployment supplies is how to reach a session's tools
(`tools_of`: local in-process servers or MCP over HTTP) and, for running, the model and the
contracts. A fork copies every file into an empty session; resuming it continues the run there
and leaves the source as it was. Attaching copies a finished session's artifacts, index and state
into another (what it already holds wins); `analysis/attached.json` says what came from where.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .adapters.files_store import FilesStore
from .runtime import (
    INDEX_PATH,
    STATE_PATH,
    STATUS_PATH,
    AgentRegistry,
    AgentResult,
    give_answers,
    read_episodes,
    read_status,
    run_agent_async,
)
from .runtime.durable import dumps

FORK_PATH = "analysis/fork.json"
ATTACHED_PATH = "analysis/attached.json"


class SessionError(ValueError):
    """A fork into a session that holds a run, or an edit that cannot be made."""


class Sessions:
    """Runs by session id, over `tools_of(session)` (closed after each operation when it has an
    async `aclose`)."""

    def __init__(
        self, tools_of: Callable[[str], Any], *, model: Any = None, contracts_of: Any = None
    ):
        self._tools_of = tools_of
        self._model = model
        #: contracts_of(tools) -> the output contracts of a run (or None).
        self._contracts_of = contracts_of

    async def _with(self, session: str, work: Callable[[Any, FilesStore], Any]) -> Any:
        tools = self._tools_of(session)
        try:
            return await work(tools, FilesStore(tools))
        finally:
            close = getattr(tools, "aclose", None)
            if close is not None:
                await close()

    def _contracts(self, tools: Any) -> Any:
        return self._contracts_of(tools) if self._contracts_of is not None else None

    async def start(
        self, session: str, registry: AgentRegistry | str, agent: str, **options: Any
    ) -> list[AgentResult]:
        """A new run of `agent` in the session (`scenario`, `parameters`, `agent_mode`)."""

        async def work(tools: Any, store: FilesStore) -> list[AgentResult]:
            return await run_agent_async(
                registry,
                agent,
                store=store,
                tools=tools,
                model=self._model,
                contracts=self._contracts(tools),
                **options,
            )

        return await self._with(session, work)  # type: ignore[no-any-return]

    async def resume(
        self, session: str, registry: AgentRegistry | str, agent: str, rerun_from: str | None = None
    ) -> list[AgentResult]:
        """Continue the session's run (from `rerun_from` again, if given)."""

        async def work(tools: Any, store: FilesStore) -> list[AgentResult]:
            return await run_agent_async(
                registry,
                agent,
                store=store,
                tools=tools,
                model=self._model,
                contracts=self._contracts(tools),
                resume=True,
                rerun_from=rerun_from,
            )

        return await self._with(session, work)  # type: ignore[no-any-return]

    async def status(self, session: str) -> dict[str, Any] | None:
        """The session's status board (None when nothing ran there)."""
        return await self._with(session, lambda _t, store: read_status(store))  # type: ignore[no-any-return]

    async def episodes(self, session: str) -> list[dict[str, Any]]:
        """The episodes of the session's last run."""
        return await self._with(session, lambda _t, store: read_episodes(store))  # type: ignore[no-any-return]

    async def answer(self, session: str, answers: dict[str, Any]) -> None:
        """A person's answers to the session's waiting questions; resume to continue."""
        await self._with(session, lambda _t, store: give_answers(store, answers))

    async def edit(self, session: str, edits: dict[str, Any]) -> list[str]:
        """New payloads for artifacts of the session, each checked against its contract."""

        async def work(tools: Any, store: FilesStore) -> list[str]:
            return await edit_artifacts(store, edits, self._contracts(tools))

        return await self._with(session, work)  # type: ignore[no-any-return]

    async def fork(
        self, session: str, into: str, edits: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """A new session `into` with the same context as `session` (then `edits` applied)."""
        source_tools = self._tools_of(session)
        try:

            async def work(tools: Any, target: FilesStore) -> dict[str, Any]:
                record = await copy_session(FilesStore(source_tools), target, origin=session)
                record["edited"] = await edit_artifacts(target, edits or {}, self._contracts(tools))
                await target.write(FORK_PATH, dumps(record), "application/json")
                return record

            return await self._with(into, work)  # type: ignore[no-any-return]
        finally:
            close = getattr(source_tools, "aclose", None)
            if close is not None:
                await close()

    async def attach(self, session: str, other: str) -> list[str]:
        """Copy `other`'s artifacts, index and state into `session`; returns the types brought."""
        source_tools = self._tools_of(other)
        try:
            return await self._with(  # type: ignore[no-any-return]
                session,
                lambda _t, target: attach_session(FilesStore(source_tools), target, other),
            )
        finally:
            close = getattr(source_tools, "aclose", None)
            if close is not None:
                await close()


async def _json(store: Any, path: str, default: Any) -> Any:
    return json.loads(await store.get(path)) if await store.exists(path) else default


async def copy_session(source: Any, target: Any, *, origin: str = "") -> dict[str, Any]:
    """Every file of `source` into the empty session `target`."""
    if not await source.exists(STATUS_PATH):
        raise SessionError("the source session holds no run")
    if await target.exists(STATUS_PATH):
        raise SessionError("the target session already holds a run; fork into an empty one")
    paths = await source.list("")
    for path in paths:
        await target.write(path, await source.get(path))
    return {"origin": origin, "files": len(paths)}


async def edit_artifacts(store: Any, edits: dict[str, Any], contracts: Any = None) -> list[str]:
    """Replace the payload of artifacts in the session (by type), each checked against its
    type's contract first; returns the types edited."""
    index = await _json(store, INDEX_PATH, {})
    for artifact_type, payload in edits.items():
        if artifact_type not in index:
            raise SessionError(f"cannot edit {artifact_type}: the session holds none")
        errors = await contracts.check(artifact_type, payload) if contracts is not None else []
        if errors:
            raise SessionError(f"{artifact_type} breaks its contract: " + "; ".join(errors))
        artifact = json.loads(await store.get(index[artifact_type]))
        await store.write(
            index[artifact_type], dumps({**artifact, "payload": payload}), "application/json"
        )
    return sorted(edits)


async def attach_session(source: Any, target: Any, name: str) -> list[str]:
    """Copy the artifacts, index and state of `source` into `target` (what `target` holds
    wins); returns the artifact types brought in."""
    theirs = await _json(source, INDEX_PATH, {})
    ours = await _json(target, INDEX_PATH, {})
    brought = sorted(t for t in theirs if t not in ours)
    for artifact_type in brought:
        path = theirs[artifact_type]
        await target.write(path, await source.get(path), "application/json")
    await target.write(INDEX_PATH, dumps({**{t: theirs[t] for t in brought}, **ours}))
    state = await _json(target, STATE_PATH, {"stages": {}})
    stages = (await _json(source, STATE_PATH, {})).get("stages") or {}
    state["stages"] = {**stages, **(state.get("stages") or {})}
    await target.write(STATE_PATH, dumps(state), "application/json")
    attached = await _json(target, ATTACHED_PATH, [])
    attached.append({"session": name, "types": brought})
    await target.write(ATTACHED_PATH, dumps(attached), "application/json")
    return brought


__all__ = [
    "ATTACHED_PATH",
    "FORK_PATH",
    "SessionError",
    "Sessions",
    "attach_session",
    "copy_session",
    "edit_artifacts",
]
