"""The context: the framework's handle for one agent call.

    await ctx.call("files.read_file", path="inbox/a.md")     # an MCP tool
    await ctx.call("agent.digest", max_words=20)              # another agent: a child call
    await ctx.input("documents")                              # data in the session, by type
    await ctx.write("digest", payload, summary=...)           # an output
    await ctx.status()                                        # what ran, what exists, what is ready
    await ctx.workspace.read("skills/<skill>/SKILL.md")       # this call's files (skills installed)
    ctx.attempt                                               # 1, or more after a resume

Everything the agent does to the outside goes through `ctx`: it is checked against the agent's
`agent.yaml`, recorded in its trace, and journaled (see `durable`), so a resumed run replays
finished calls instead of running them again. `recorded()` is that one step, used by `call` for
tools and agents, by `input`, `has_input` and `state` for reads of the session (a resumed run must
see what it saw then, not what the session holds now), and by `ModelAgent` for model turns.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .artifacts import STATE_PATH, Artifact, artifact_path
from .durable import ReplayMismatch, digest, dumps, journal_path, kept_lines
from .spec import AGENT_PREFIX, AgentSpec
from .workspace import SyncWorkspace, Workspace, own_root

if TYPE_CHECKING:
    from .runner import Run

INDEX_PATH = "analysis/artifacts.json"


class NotDeclared(PermissionError):
    """An agent read, wrote or called something its `agent.yaml` does not declare."""


class ContractBroken(ValueError):
    """An artifact does not meet its type's contract; it was not written."""


class Context:
    """The framework's handle for one agent call (async methods)."""

    def __init__(
        self,
        run: Run,
        spec: AgentSpec,
        mode: str,
        arguments: dict[str, Any],
        call_id: str,
        chain: tuple[str, ...],
    ) -> None:
        self._run = run
        self._chain = chain
        self.call_id = call_id
        self.agent = spec
        self.agent_mode = mode
        self.arguments = dict(arguments)
        self.parameters = {**run.parameters, **arguments}
        #: A person's answers to decisions, given to this attempt of the run (`PersonAnswers`).
        self.answers: Mapping[str, Any] = MappingProxyType(dict(run.answers))
        self.calls: list[dict[str, Any]] = []
        self.written: dict[str, str] = {}
        #: The envelope (without payload) of the last artifact written: the agent's state entry.
        self.last_envelope: dict[str, Any] = {}
        self._counters: dict[str, int] = {}
        self._journal: dict[str, dict[str, Any]] = {}
        self._journal_lock = asyncio.Lock()
        #: This call's board entry from an earlier attempt (resume): where its journal is.
        self.earlier: dict[str, Any] | None = None
        #: Files this call works in: the session, or its own sub-space (`workspace: own`).
        self.workspace = Workspace(self, own_root(call_id) if spec.workspace == "own" else "")

    # ---- what the run gives -----------------------------------------------------------------
    @property
    def model(self) -> Any:
        """The model for llm mode, as the deployment configured it (None in python mode)."""
        return self._run.model if self.agent_mode == "llm" else None

    @property
    def scenario(self) -> dict[str, Any]:
        return self._run.scenario

    def asked_at(self, key: str) -> float | None:
        """When a person was first asked the decision `key` in an earlier attempt (epoch
        seconds), or None."""
        return self._run.asked.get(key)

    @property
    def attempt(self) -> int:
        """Which attempt of the run this is: 1, then 2 after the first resume, and so on. Not a
        recorded effect, so code that depends on it can behave differently when resumed."""
        return self._run.board.attempt

    # ---- durability -------------------------------------------------------------------------
    @property
    def _journal_file(self) -> str:
        return journal_path(self._run.number, self.call_id, self._run.board.generation)

    async def load_journal(self) -> None:
        """Read what this agent call finished in an earlier attempt (resume only), from the
        journal generation its board entry names. From an earlier generation (a rerun since), only
        the lines before the first call that runs again are kept, and carried into this one."""
        if not self._run.resume or not self.earlier:
            return
        generation = int(self.earlier.get("journal") or 0)
        path = journal_path(self._run.number, self.call_id, generation)
        if not await self._run.store.exists(path):
            return
        text = (await self._run.store.get(path)).decode("utf-8")
        lines = [line for line in text.splitlines() if line.strip()]
        if generation != self._run.board.generation:
            stops = {
                stop
                for rerun in self._run.board.reruns
                if int(rerun.get("generation") or 0) > generation
                for stop in rerun.get("stops") or []
            }
            lines = kept_lines(text, stops)
            if lines:
                data = "".join(f"{line}\n" for line in lines).encode("utf-8")
                await self._run.store.append(self._journal_file, data)
        for line in lines:
            entry = json.loads(line)
            self._journal[entry["id"]] = entry

    def _next_id(self, name: str) -> str:
        self._counters[name] = self._counters.get(name, 0) + 1
        return f"{self.call_id}/{name}#{self._counters[name]}"

    async def recorded(
        self, name: str, arguments: dict[str, Any], produce: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, bool]:
        """Run one effect once: replay its result if an earlier attempt finished it, else run
        `produce()` and journal the result. Returns (result, replayed)."""
        call_id = self._next_id(name)
        arguments_sha = digest(arguments)
        hit = self._journal.get(call_id)
        if hit is not None:
            if hit["arguments_sha256"] != arguments_sha:
                raise ReplayMismatch(f"{call_id}: arguments differ from the journal's")
            return hit["result"], True
        result = await produce()
        entry = {
            "id": call_id,
            "name": name,
            "arguments": arguments,
            "arguments_sha256": arguments_sha,
            "result": result,
        }
        line = json.dumps(
            entry,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        async with self._journal_lock:
            await self._run.store.append(self._journal_file, (line + "\n").encode("utf-8"))
        return result, False

    # ---- calls: tools and agents ------------------------------------------------------------
    async def call(self, name: str, /, **arguments: Any) -> Any:
        """Call an MCP tool (`server.tool`) or another agent (`agent.<id>`). `name` is
        positional-only, so a tool may have an argument called `name`."""
        if not self.agent.may_call(name):
            raise NotDeclared(f"agent {self.agent.id} did not declare {name}")
        is_agent = name.startswith(AGENT_PREFIX)
        entry: dict[str, Any] = (
            {"agent": name.removeprefix(AGENT_PREFIX), "arguments": arguments}
            if is_agent
            else {"server": name.partition(".")[0], "tool": name.partition(".")[2]}
        )
        if not is_agent:
            entry["arguments"] = arguments
        started = time.perf_counter()
        try:
            if is_agent:
                child = name.removeprefix(AGENT_PREFIX)
                child_id = f"{self.call_id}/{name}#{self._counters.get(name, 0) + 1}"

                async def produce() -> Any:
                    return await self._run.invoke(child, arguments, child_id, self)

                result, replayed = await self.recorded(name, arguments, produce)
                if replayed:
                    await self._run.mark_replayed(child, child_id, self, result)
            else:
                server, _, tool = name.partition(".")

                async def produce() -> Any:
                    return await self._run.tools.call(server, tool, arguments)

                result, replayed = await self.recorded(name, arguments, produce)
            entry["result"] = result
            if replayed:
                entry["replayed"] = True
            return result
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            entry["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
            self.calls.append(entry)

    async def tool(self, server: str, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """`call` with the server and tool apart and the arguments as one dict."""
        return await self.call(f"{server}.{name}", **(arguments or {}))

    # ---- session data -----------------------------------------------------------------------
    def _path_of(self, names: tuple[str, ...]) -> str:
        """`(type,)` -> where the agent that wrote it put it; `(agent, type)` -> that agent's."""
        artifact_type = names[-1]
        if not self.agent.may_read(artifact_type):
            raise NotDeclared(f"agent {self.agent.id} did not declare reading {artifact_type}")
        if len(names) == 2:
            return artifact_path(names[0], artifact_type)
        if artifact_type not in self._run.index:
            raise KeyError(f"no agent has written {artifact_type} in this session yet")
        return self._run.index[artifact_type]

    async def input(self, *names: str) -> Artifact:
        """An artifact in the session: `input("documents")`, or `input("intake", "documents")`
        for one agent's. As it was at this point of the run, also when resumed."""
        path = self._path_of(names)

        async def produce() -> Any:
            return json.loads(await self._run.store.get(path))

        data, _replayed = await self.recorded("input." + "/".join(names), {}, produce)
        return Artifact.model_validate(data)

    async def has_input(self, *names: str) -> bool:
        try:
            path = self._path_of(names)
        except KeyError:
            path = ""

        async def produce() -> bool:
            return bool(path) and bool(await self._run.store.exists(path))

        found, _replayed = await self.recorded("has_input." + "/".join(names), {}, produce)
        return bool(found)

    async def write(self, artifact: Artifact | str, payload: Any = None, **envelope: Any) -> None:
        """Write an output: an `Artifact`, or a type with its payload and envelope fields. With
        output contracts, a payload that breaks its type's contract is refused
        (`ContractBroken`)."""
        if isinstance(artifact, str):
            artifact = Artifact(artifact_type=artifact, payload=payload or {}, **envelope)
        if not self.agent.may_write(artifact.artifact_type):
            raise NotDeclared(
                f"agent {self.agent.id} did not declare writing {artifact.artifact_type}"
            )
        if self._run.contracts is not None:
            errors = await self._run.contracts.check(artifact.artifact_type, artifact.payload)
            if errors:
                raise ContractBroken(
                    f"{artifact.artifact_type} does not meet its contract: " + "; ".join(errors)
                )
        path = artifact_path(self.agent.id, artifact.artifact_type)
        await self._run.store.write(path, dumps(artifact.model_dump()), "application/json")
        self.written[artifact.artifact_type] = path
        self.last_envelope = artifact.model_dump(exclude={"payload", "artifact_type"})
        async with self._run.lock:
            self._run.index[artifact.artifact_type] = path
            await self._run.store.write(INDEX_PATH, dumps(self._run.index), "application/json")

    async def _current_state(self) -> dict[str, Any]:
        if not await self._run.store.exists(STATE_PATH):
            return {"stages": {}}
        return json.loads(await self._run.store.get(STATE_PATH))  # type: ignore[no-any-return]

    async def state(self) -> dict[str, Any]:
        """The run's cumulative state, as it was at this point of the run."""
        value, _replayed = await self.recorded("state", {}, self._current_state)
        return dict(value)

    async def record_state(self, entry: dict[str, Any]) -> None:
        """Add to this agent's entry in the cumulative state (names and counts, small). The
        runtime itself records what the agent wrote when it succeeds."""
        async with self._run.lock:
            state = await self._current_state()
            stages = state.setdefault("stages", {})
            stages[self.agent.id] = {**stages.get(self.agent.id, {}), **entry}
            await self._run.store.write(STATE_PATH, dumps(state), "application/json")

    async def record_outcome(self) -> None:
        """The runtime's state entry for a successful call that wrote something: the artifact
        types and the envelope of what it wrote (summary, structured facts, assumptions,
        confidence) and its phase. Later stages read it through `state()`."""
        if not self.written:
            return
        envelope = self.last_envelope
        entry: dict[str, Any] = {
            "artifact_types": list(self.written),
            "assumptions": envelope.get("assumptions", []),
            "confidence": envelope.get("confidence"),
            "summary": envelope.get("summary", {}),
            "structured_facts": envelope.get("structured_facts", {}),
        }
        if self.agent.phase:
            entry["phase"] = self.agent.phase
        await self.record_state(entry)

    # ---- status -----------------------------------------------------------------------------
    async def status(self) -> dict[str, Any]:
        """What this agent can know about the run before its next step:

        `run`: the status board (every agent call so far: status, mode, what it wrote);
        `artifacts`: which artifact types exist in the session;
        `agents`: for each agent this one may call, what it reads and writes, whether its reads
        are all there (`ready`) and whether what it writes already exists (`done`)."""
        board = self._run.board.as_dict()
        existing = set(self._run.index)
        agents = {}
        for child in self.agent.agents_called():
            spec = self._run.registry.get(child)
            agents[child] = {
                "description": spec.description,
                "reads": list(spec.reads or ()),
                "writes": list(spec.writes or ()),
                "ready": all(r in existing for r in spec.reads or ()),
                "done": bool(spec.writes) and all(w in existing for w in spec.writes or ()),
            }
        return {"run": board, "artifacts": sorted(existing), "agents": agents}


class SyncContext:
    """The same handle for a synchronous `def run(ctx)`: each method blocks until done. It runs
    in a worker thread; the work itself happens on the run's event loop."""

    def __init__(self, ctx: Context, loop: asyncio.AbstractEventLoop) -> None:
        self._ctx = ctx
        self._loop = loop
        self.workspace = SyncWorkspace(ctx.workspace, self._wait)

    def _wait(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def __getattr__(self, name: str) -> Any:  # agent, agent_mode, model, parameters, ...
        return getattr(self._ctx, name)

    def call(self, name: str, /, **arguments: Any) -> Any:
        return self._wait(self._ctx.call(name, **arguments))

    def tool(self, server: str, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return self._wait(self._ctx.tool(server, name, arguments))

    def input(self, *names: str) -> Artifact:
        return self._wait(self._ctx.input(*names))  # type: ignore[no-any-return]

    def has_input(self, *names: str) -> bool:
        return self._wait(self._ctx.has_input(*names))  # type: ignore[no-any-return]

    def write(self, artifact: Artifact | str, payload: Any = None, **envelope: Any) -> None:
        self._wait(self._ctx.write(artifact, payload, **envelope))

    def state(self) -> dict[str, Any]:
        return self._wait(self._ctx.state())  # type: ignore[no-any-return]

    def record_state(self, entry: dict[str, Any]) -> None:
        self._wait(self._ctx.record_state(entry))

    def status(self) -> dict[str, Any]:
        return self._wait(self._ctx.status())  # type: ignore[no-any-return]


__all__ = [
    "INDEX_PATH",
    "Context",
    "ContractBroken",
    "NotDeclared",
    "ReplayMismatch",
    "SyncContext",
]
