"""Running agents: one top-level run, and each agent call within it.

An agent is `async def run(ctx)` (or a plain `def run(ctx)` for synchronous code); `ctx` is its
`Context`. Calling an agent is like fork(): the child gets its own context (its own contract,
mode, trace and journal) on the same session, and the call is a coroutine, so the parent may
await it at once or run several together (`asyncio.TaskGroup`). A child's failure is raised where
it is awaited. A synchronous agent runs in a worker thread with a `SyncContext`.

Runs are durable (see `durable`): each finished call is journaled in the session and the status
board (`analysis/status.json`) follows every agent call. `run_agent(..., resume=True)` on the
same session replays what finished and continues the rest; `read_status(store)` tells anyone
outside where a session's run is.

The session keeps, besides the artifacts (`artifacts/<agent>/<type>.json`), which agent wrote
each type (`analysis/artifacts.json`), the cumulative state (`analysis/state.json`) and each
agent's calls (`.trace/<agent>.json`).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from .artifacts import trace_path
from .cache import cache_key, keep, restore
from .context import INDEX_PATH, Context, SyncContext
from .decisions import AwaitingAnswer
from .durable import STATUS_PATH, StatusBoard, dumps
from .spec import AGENT_MODES, DEFAULT_MODE, AgentRegistry
from .workspace import install_skills

SCENARIO_PATH = "input/workspace_snapshot.json"
#: The decisions a waiting run needs a person to answer.
QUESTIONS_PATH = "analysis/questions.json"
MAX_DEPTH = 8


class Tools(Protocol):
    async def call(
        self, server: str, tool: str, arguments: dict[str, Any] | None = None
    ) -> Any: ...


class Store(Protocol):
    async def get(self, path: str) -> bytes: ...

    async def exists(self, path: str) -> bool: ...

    async def write(self, path: str, data: bytes, content_type: str = ...) -> Any: ...

    async def append(self, path: str, data: bytes) -> Any: ...


class Contracts(Protocol):
    """Output contracts: the schema errors of a payload for its artifact type (none when the
    type has no contract). The deployment supplies one, e.g. `adapters.ArtifactContracts`."""

    async def check(self, artifact_type: str, payload: dict[str, Any]) -> list[str]: ...


class ModeNotSupported(ValueError):
    """A run asked for an agent mode the framework does not know."""


class AgentFailed(RuntimeError):
    def __init__(self, agent_id: str, cause: BaseException) -> None:
        super().__init__(f"agent {agent_id} failed: {type(cause).__name__}: {cause}")
        self.agent_id = agent_id


class RunWaiting(RuntimeError):
    """The run stopped for decisions only a person can answer (`questions`, also written to
    `analysis/questions.json`); resume it with their answers."""

    def __init__(self, questions: list[dict[str, Any]]) -> None:
        super().__init__(f"waiting for {len(questions)} answer(s): see {QUESTIONS_PATH}")
        self.questions = questions


@dataclass
class Attached:
    """A session attached to a run, read-only: its artifacts are read when the run's own session
    has none of that type, and its cumulative state is under the run's own."""

    name: str
    store: Store
    index: dict[str, str]


async def attach(name: str, store: Store) -> Attached:
    """An attached session, with the index of the artifacts it holds."""
    index = json.loads(await store.get(INDEX_PATH)) if await store.exists(INDEX_PATH) else {}
    return Attached(name=name, store=store, index=dict(index))


class NothingToResume(RuntimeError):
    """`resume=True` on a session with no run, or with a run of another agent."""


@dataclass
class AgentResult:
    agent: str
    call_id: str
    status: str  # succeeded | cached | failed | replayed
    mode: str
    artifacts: list[str]
    tool_calls: int
    duration_ms: float
    depth: int
    error: str | None = None


@dataclass
class Run:
    """What every call of one top-level run shares: the session, the tools, the request, the
    journal's run number and the status board."""

    registry: AgentRegistry
    store: Store
    tools: Tools
    parameters: dict[str, Any]
    agent_mode: str
    model: Any
    scenario: dict[str, Any]
    index: dict[str, str]
    board: StatusBoard
    resume: bool = False
    max_depth: int = MAX_DEPTH
    contracts: Contracts | None = None
    #: Other sessions this run reads from, read-only, in order (`attach`).
    attached: list[Attached] = field(default_factory=list)
    #: A person's answers to decisions, given to this attempt (`ctx.answers`).
    answers: dict[str, Any] = field(default_factory=dict)
    #: When each waiting question was first asked (epoch seconds), from the earlier attempts.
    asked: dict[str, float] = field(default_factory=dict)
    #: Where agents that opt in (`cache: true`) find and keep results (`runtime.cache`).
    cache: Store | None = None
    results: list[AgentResult] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    executor: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(32, thread_name_prefix="agent")
    )

    @property
    def number(self) -> int:
        return self.board.run

    async def save_board(self) -> None:
        async with self.lock:
            await self.store.write(STATUS_PATH, dumps(self.board.as_dict()), "application/json")

    async def invoke(
        self, agent_id: str, arguments: dict[str, Any], call_id: str, parent: Context | None
    ) -> dict[str, Any]:
        return await invoke(self, agent_id, arguments, call_id, parent)

    async def mark_replayed(
        self, agent_id: str, call_id: str, parent: Context, result: dict[str, Any]
    ) -> None:
        """A child call that finished in an earlier attempt: shown, not run again."""
        depth = len(parent._chain) + 1
        self.board.calls[call_id] = {
            "seq": self.board.seq_of(call_id),
            "agent": agent_id,
            "status": "replayed",
            "mode": result.get("mode", DEFAULT_MODE),
            "depth": depth,
            "parent": parent.call_id,
            "writes": result.get("writes", {}),
        }
        self.results.append(
            AgentResult(
                agent=agent_id,
                call_id=call_id,
                status="replayed",
                mode=str(result.get("mode", DEFAULT_MODE)),
                artifacts=list(result.get("writes", {})),
                tool_calls=0,
                duration_ms=0.0,
                depth=depth,
            )
        )
        await self.save_board()


async def invoke(
    run: Run, agent_id: str, arguments: dict[str, Any], call_id: str, parent: Context | None
) -> dict[str, Any]:
    """Run one agent call to the end; returns what it wrote. Raises AgentFailed on failure."""
    chain = (*parent._chain, parent.agent.id) if parent is not None else ()
    if agent_id in chain:
        raise RecursionError(f"agent {agent_id} is already running: {' -> '.join(chain)}")
    if len(chain) >= run.max_depth:
        raise RecursionError(f"calls nested deeper than {run.max_depth}: {' -> '.join(chain)}")
    spec = run.registry.get(agent_id)
    mode = spec.mode_for(run.agent_mode)
    ctx = Context(run, spec, mode, arguments, call_id, chain)
    run.board.calls[call_id] = {
        "seq": run.board.seq_of(call_id),
        "agent": agent_id,
        "status": "running",
        "mode": mode,
        "depth": len(chain),
        "parent": parent.call_id if parent is not None else None,
        "writes": {},
    }
    await run.save_board()
    started = time.perf_counter()
    error: BaseException | None = None
    cached = False
    try:
        await ctx.load_journal()
        await install_skills(ctx, [run.registry.skill(s) for s in spec.skills])
        key = await cache_key(ctx) if run.cache is not None and spec.cache else None
        cached = key is not None and await restore(run.cache, key, ctx)
        if not cached:
            function = spec.callable()
            if inspect.iscoroutinefunction(function):
                await function(ctx)
            else:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(run.executor, function, SyncContext(ctx, loop))
            if key is not None:
                await keep(run.cache, key, ctx)
        await ctx.record_outcome()
    except Exception as exc:
        error = exc
    await run.store.write(trace_path(agent_id), dumps(ctx.calls), "application/json")
    status = "failed" if error else ("cached" if cached else "succeeded")
    run.board.calls[call_id].update(
        status=status,
        writes=dict(ctx.written),
        error=None if error is None else f"{type(error).__name__}: {error}",
    )
    await run.save_board()
    run.results.append(
        AgentResult(
            agent=agent_id,
            call_id=call_id,
            status=status,
            mode=mode,
            artifacts=list(ctx.written),
            tool_calls=sum(1 for c in ctx.calls if "tool" in c and not c.get("replayed")),
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            depth=len(chain),
            error=None if error is None else f"{type(error).__name__}: {error}",
        )
    )
    if error is not None:
        raise AgentFailed(agent_id, error) from error
    return {"agent": agent_id, "status": status, "mode": mode, "writes": dict(ctx.written)}


async def read_status(store: Store) -> dict[str, Any] | None:
    """The status board of the last run in a session, or None if nothing ran there."""
    if not await store.exists(STATUS_PATH):
        return None
    return json.loads(await store.get(STATUS_PATH))  # type: ignore[no-any-return]


async def run_agent_async(
    package: str | AgentRegistry,
    agent_id: str,
    *,
    store: Store,
    tools: Tools,
    scenario: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
    agent_mode: str = DEFAULT_MODE,
    model: Any = None,
    resume: bool = False,
    max_depth: int = MAX_DEPTH,
    contracts: Contracts | None = None,
    answers: dict[str, Any] | None = None,
    attached: dict[str, Store] | None = None,
    cache: Store | None = None,
) -> list[AgentResult]:
    """Run one agent (and every agent it calls) in one session; returns each call's result in
    the order they finished. With `resume=True`, continue the session's last run of this agent:
    calls that finished replay from the journal, with the run's own mode and parameters. With
    `contracts`, every artifact is checked against its type's contract before it is written.
    With `attached` ({name: store} of other sessions), an artifact the session does not hold is
    read from the first attached session that does (a plan reading a finished analysis).
    With `cache`, agents that declare `cache: true` reuse results kept there (`runtime.cache`).
    Raises AgentFailed if the top agent fails."""
    if agent_mode not in AGENT_MODES:
        raise ModeNotSupported(f"unknown agent mode {agent_mode!r}; known: {list(AGENT_MODES)}")
    registry = package if isinstance(package, AgentRegistry) else AgentRegistry(package)
    previous = await read_status(store)
    if resume:
        if previous is None or previous.get("agent") != agent_id:
            raise NothingToResume(f"no run of {agent_id} to resume in this session")
        board = StatusBoard.from_dict(previous)
        board.status, board.attempt = "running", board.attempt + 1
        agent_mode, parameters = board.mode, board.parameters
    else:
        number = int(previous["run"]) + 1 if previous else 1
        board = StatusBoard(
            run=number, agent=agent_id, mode=agent_mode, parameters=dict(parameters or {})
        )
    if scenario is not None and not resume:
        await store.write(SCENARIO_PATH, dumps(scenario), "application/json")
    elif await store.exists(SCENARIO_PATH):
        scenario = json.loads(await store.get(SCENARIO_PATH))
    index = json.loads(await store.get(INDEX_PATH)) if await store.exists(INDEX_PATH) else {}
    asked: dict[str, float] = {}
    if resume and await store.exists(QUESTIONS_PATH):
        for q in json.loads(await store.get(QUESTIONS_PATH)):
            if q.get("asked_at") is not None:
                asked[str(q["key"])] = float(q["asked_at"])
    run = Run(
        registry=registry,
        store=store,
        tools=tools,
        parameters=dict(parameters or {}),
        agent_mode=agent_mode,
        model=model,
        scenario=dict(scenario or {}),
        index=dict(index),
        board=board,
        resume=resume,
        max_depth=max_depth,
        contracts=contracts,
        answers=dict(answers or {}),
        attached=[await attach(name, s) for name, s in (attached or {}).items()],
        asked=asked,
        cache=cache,
    )
    try:
        await invoke(run, agent_id, {}, agent_id, None)
        board.status = "succeeded"
    except BaseException as failure:
        waiting = _awaiting(failure)
        board.status = "waiting" if waiting else "failed"
        if waiting:
            now = time.time()
            questions = [{**w.pending(), "asked_at": run.asked.get(w.key, now)} for w in waiting]
            await store.write(QUESTIONS_PATH, dumps(questions), "application/json")
            raise RunWaiting(questions) from failure
        raise
    finally:
        await run.save_board()
        run.executor.shutdown(wait=False)
    return run.results


def _awaiting(failure: BaseException) -> list[AwaitingAnswer]:
    """The decisions a failure is waiting on (an agent call ended waiting for a person)."""
    found: list[AwaitingAnswer] = []
    seen: set[int] = set()

    def walk(error: BaseException | None) -> None:
        if error is None or id(error) in seen:
            return
        seen.add(id(error))
        if isinstance(error, AwaitingAnswer):
            found.append(error)
        for inner in getattr(error, "exceptions", ()) or ():
            walk(inner)
        walk(error.__cause__)

    walk(failure)
    return found


def run_agent(package: str | AgentRegistry, agent_id: str, **options: Any) -> list[AgentResult]:
    """`run_agent_async` from synchronous code (a script, a test)."""
    return asyncio.run(run_agent_async(package, agent_id, **options))


def results_as_dicts(results: list[AgentResult]) -> list[dict[str, Any]]:
    return [asdict(r) for r in results]


__all__ = [
    "QUESTIONS_PATH",
    "SCENARIO_PATH",
    "AgentFailed",
    "AgentResult",
    "Attached",
    "Contracts",
    "ModeNotSupported",
    "NothingToResume",
    "Run",
    "RunWaiting",
    "Store",
    "Tools",
    "attach",
    "invoke",
    "read_status",
    "results_as_dicts",
    "run_agent",
    "run_agent_async",
]
