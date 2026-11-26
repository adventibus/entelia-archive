"""Running agents: one top-level run, and each agent call within it.

An agent is `async def run(ctx)` (or a plain `def run(ctx)` for synchronous code); `ctx` is its
`Context`. Calling an agent starts a child call: it gets its own context (its own contract, mode,
trace and journal) on the same session, and the call is a coroutine, so the parent may await it
at once or run several together (`asyncio.TaskGroup`). A child's failure is raised where
it is awaited. A synchronous agent runs in a worker thread with a `SyncContext`.

Runs are durable (see `durable`): each finished call is journaled in the session and the status
board (`analysis/status.json`) follows every agent call. `run_agent(..., resume=True)` on the
same session replays what finished and continues the rest (`rerun_from=<agent>`: and runs that
agent and everything after it again); `read_status(store)` tells anyone outside where a session's
run is. The session is the whole run: an application names a session, and everything else
(scenario, parameters, a person's answers, the journal) is in it.

The session keeps, besides the artifacts (`artifacts/<agent>/<type>.json`), which agent wrote
each type (`analysis/artifacts.json`), the cumulative state (`analysis/state.json`) and each
agent's calls (`.trace/<agent>.json`).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from .artifacts import STATE_PATH, trace_path
from .context import INDEX_PATH, Context, SyncContext
from .decisions import AwaitingAnswer
from .durable import STATUS_PATH, StatusBoard, ancestors, calls_from, dumps
from .spec import AGENT_MODES, DEFAULT_MODE, AgentRegistry
from .workspace import install_skills

SCENARIO_PATH = "input/workspace_snapshot.json"
#: The decisions a waiting run needs a person to answer.
QUESTIONS_PATH = "analysis/questions.json"
#: A person's answers to them, put there by the application (`give_answers`).
ANSWERS_PATH = "analysis/answers.json"
#: How long a run's heartbeat keeps others out of its session, and how often it beats.
LEASE_SECONDS, BEAT_SECONDS = 120.0, 30.0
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


class SessionBusy(RuntimeError):
    """Another process is running a run in this session."""


class NothingToResume(RuntimeError):
    """`resume=True` on a session with no run, or with a run of another agent."""


@dataclass
class AgentResult:
    agent: str
    call_id: str
    status: str  # succeeded | failed | replayed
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
    #: A person's answers to decisions, read from the session (`ctx.answers`).
    answers: dict[str, Any] = field(default_factory=dict)
    #: When each waiting question was first asked (epoch seconds), from the earlier attempts.
    asked: dict[str, float] = field(default_factory=dict)
    results: list[AgentResult] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    executor: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(32, thread_name_prefix="agent")
    )

    @property
    def number(self) -> int:
        return self.board.run

    async def save_board(self) -> None:
        self.board.beat = time.time()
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
        earlier = self.board.calls.get(call_id) or {}
        self.board.calls[call_id] = {
            "journal": int(earlier.get("journal") or 0),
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
    ctx.earlier = run.board.calls.get(call_id)
    run.board.calls[call_id] = {
        "journal": run.board.generation,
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
    try:
        await ctx.load_journal()
        await install_skills(ctx, [run.registry.skill(s) for s in spec.skills])
        function = spec.callable()
        if inspect.iscoroutinefunction(function):
            await function(ctx)
        else:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(run.executor, function, SyncContext(ctx, loop))
        await ctx.record_outcome()
    except Exception as exc:
        error = exc
    await run.store.write(trace_path(agent_id), dumps(ctx.calls), "application/json")
    status = "failed" if error else "succeeded"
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
    rerun_from: str | None = None,
    max_depth: int = MAX_DEPTH,
    contracts: Contracts | None = None,
) -> list[AgentResult]:
    """Run one agent (and every agent it calls) in one session; returns each call's result in
    the order they finished. The session holds everything a run is: its scenario, parameters and
    mode, its journal, artifacts and state, and a person's answers (`give_answers`).

    `resume=True` continues the session's last run of this agent: calls that finished replay
    from the journal, with the run's own mode and parameters. `rerun_from=<agent>` (with resume)
    runs that agent's first call and every call that started after it again: what they wrote
    leaves the session's index and state, and the attempt writes a new journal generation.
    `contracts` checks every artifact against its type's contract before it is written.
    A session runs one run at a time (`SessionBusy`). Raises AgentFailed if the top agent fails."""
    if agent_mode not in AGENT_MODES:
        raise ModeNotSupported(f"unknown agent mode {agent_mode!r}; known: {list(AGENT_MODES)}")
    if rerun_from and not resume:
        raise ValueError("rerun_from continues a run: pass resume=True")
    registry = package if isinstance(package, AgentRegistry) else AgentRegistry(package)
    previous = await read_status(store)
    _check_lease(previous)
    index = json.loads(await store.get(INDEX_PATH)) if await store.exists(INDEX_PATH) else {}
    if resume:
        if previous is None or previous.get("agent") != agent_id:
            raise NothingToResume(f"no run of {agent_id} to resume in this session")
        board = StatusBoard.from_dict(previous)
        board.status, board.attempt = "running", board.attempt + 1
        agent_mode, parameters = board.mode, board.parameters
        if rerun_from:
            await _start_rerun(store, board, index, rerun_from)
    else:
        number = int(previous["run"]) + 1 if previous else 1
        board = StatusBoard(
            run=number, agent=agent_id, mode=agent_mode, parameters=dict(parameters or {})
        )
    board.owner, board.beat = uuid.uuid4().hex, time.time()
    if scenario is not None and not resume:
        await store.write(SCENARIO_PATH, dumps(scenario), "application/json")
    elif await store.exists(SCENARIO_PATH):
        scenario = json.loads(await store.get(SCENARIO_PATH))
    asked: dict[str, float] = {}
    if resume and await store.exists(QUESTIONS_PATH):
        for q in json.loads(await store.get(QUESTIONS_PATH)):
            if q.get("asked_at") is not None:
                asked[str(q["key"])] = float(q["asked_at"])
    answers = json.loads(await store.get(ANSWERS_PATH)) if await store.exists(ANSWERS_PATH) else {}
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
        answers=dict(answers),
        asked=asked,
    )
    beating = asyncio.create_task(_heartbeat(run))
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
        beating.cancel()
        await run.save_board()
        run.executor.shutdown(wait=False)
    return run.results


async def give_answers(store: Store, answers: dict[str, Any]) -> None:
    """Put a person's answers to a waiting run's questions into the session (`<agent>:<id>` ->
    answer, added to those given before); the next resume reads them."""
    known = json.loads(await store.get(ANSWERS_PATH)) if await store.exists(ANSWERS_PATH) else {}
    await store.write(ANSWERS_PATH, dumps({**known, **answers}), "application/json")


def _check_lease(previous: dict[str, Any] | None) -> None:
    """Refuse a session whose run is still running in another process (its heartbeat is fresh)."""
    if previous is None or previous.get("status") != "running":
        return
    age = time.time() - float(previous.get("beat") or 0.0)
    if age < LEASE_SECONDS:
        raise SessionBusy(
            f"run {previous.get('run')} of {previous.get('agent')} is running in this session"
            f" (last heartbeat {age:.0f}s ago); a crashed run can be resumed after"
            f" {LEASE_SECONDS:.0f}s"
        )


async def _heartbeat(run: Run) -> None:
    """Keep the lease while the run runs: the status board says it is alive."""
    while True:
        await asyncio.sleep(BEAT_SECONDS)
        await run.save_board()


async def _start_rerun(
    store: Store, board: StatusBoard, index: dict[str, str], rerun_from: str
) -> None:
    """Set the attempt up to run `rerun_from` and everything after it again: a new journal
    generation, the dropped calls off the board, what they wrote off the index and the state."""
    try:
        first, dropped = calls_from(board.calls, rerun_from)
    except KeyError as missing:
        raise NothingToResume(str(missing)) from None
    gone = {p for c in dropped for p in (board.calls[c].get("writes") or {}).values()}
    again = {str(board.calls[c].get("agent")) for c in dropped}
    board.generation += 1
    board.reruns.append(
        {
            "attempt": board.attempt,
            "from_call": first,
            "generation": board.generation,
            "stops": sorted(dropped | set(ancestors(first))),
        }
    )
    board.calls = {c: v for c, v in board.calls.items() if c not in dropped}
    for artifact_type in [t for t, p in index.items() if p in gone]:
        del index[artifact_type]
    await store.write(INDEX_PATH, dumps(index), "application/json")
    if await store.exists(STATE_PATH):
        state = json.loads(await store.get(STATE_PATH))
        stages = {k: v for k, v in (state.get("stages") or {}).items() if k not in again}
        await store.write(STATE_PATH, dumps({**state, "stages": stages}), "application/json")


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
    "ANSWERS_PATH",
    "QUESTIONS_PATH",
    "SCENARIO_PATH",
    "AgentFailed",
    "AgentResult",
    "Contracts",
    "ModeNotSupported",
    "NothingToResume",
    "Run",
    "RunWaiting",
    "SessionBusy",
    "Store",
    "Tools",
    "give_answers",
    "invoke",
    "read_status",
    "results_as_dicts",
    "run_agent",
    "run_agent_async",
]
