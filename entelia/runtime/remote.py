"""Remote agents: agent types whose code runs in workers that speak the execution protocol
(docs/protocol.md). The engine keeps every rule; a worker runs one state's code.

    hub = RemoteHub(runtime)
    hub.hello(declaration)      a worker opens a session and registers the types and tools it
                                serves (durable: kept in the store and restored at start)
    hub.poll(session, op, wait) a task: one leased step of a type the session serves
    hub.run(...)                what `Runtime._run_step` does for a remote type: build the
                                attempt's context here, hand the task out, wait for its outcome

The attempt's `StepContext` stays in the engine; the worker reaches it through the attempt's
endpoints (effects, artifacts, files, reads), so the effect manager, the journal, the workspace
rules and the publication of artifacts are the engine's alone. A tool the worker declares is
executed by the worker: the engine's `WorkerProvider` turns the effect manager's send into an
`execute` instruction answered by the worker's report. Every changing request carries an
operation id; repeating one returns what it returned.

A session that stops beating expires: the attempts it held are cancelled (nothing commits) and
their steps are leased again later. A step of a type no live session serves is not leased.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..kernel.effects import EffectError, EffectPolicy
from ..kernel.process import Fault, Lease, Record, Transition
from ..sdk.effect import EffectDefinition
from .check import CLOSED, LIFECYCLES
from .check import check as check_manifest
from .refusal import ProtocolError
from .servers import Servers

PROTOCOL = "1"
PROTOCOLS = (PROTOCOL,)
#: seconds between a worker's beats; a session that misses three expires (ENTELIA_HEARTBEAT)
HEARTBEAT = float(os.environ.get("ENTELIA_HEARTBEAT") or 5.0)
#: seconds a step waits for a session to take it before its lease is given back
PICKUP = 30.0
#: the store setting that keeps registrations across restarts
REGISTRY_SETTING = "registry.remote"
#: the store setting that keeps the lifecycle of each `type@version` (absent: active)
LIFECYCLE_SETTING = "registry.lifecycle"
PROVIDER = "worker"
_current_intent: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "entelia_remote_intent", default=None
)


@dataclass
class Session:
    id: str
    worker_id: str
    language: str
    sdk: str
    serves: set[str]
    beat: float
    held: dict[str, Attempt] = field(default_factory=dict)
    polls: dict[str, str] = field(default_factory=dict)  # operation id -> attempt id


@dataclass
class Intent:
    id: str
    task: asyncio.Task[Any]
    channel: asyncio.Queue[dict[str, Any]]
    executions: dict[str, asyncio.Future[Any]] = field(default_factory=dict)


@dataclass
class Attempt:
    id: str
    record: Record
    lease: Lease
    ctx: Any
    root_input: dict[str, Any]
    states: tuple[str, ...]
    credential: str
    done: asyncio.Future[Transition | Fault]
    created: float
    session: str | None = None
    intents: dict[str, Intent] = field(default_factory=dict)
    responses: dict[str, Any] = field(default_factory=dict)


def attempt_id(agent_id: str, epoch: int) -> str:
    return f"{agent_id}@{epoch}"


def _definition(declared: dict[str, Any], worker: dict[str, Any]) -> Any:
    from .registry import AgentDefinition

    name = str(declared["type"])
    states = [str(s) for s in declared.get("states") or []]
    if not states:
        raise ProtocolError(f"agent type {name} declares no states")
    return AgentDefinition(
        name=name,
        cls=None,
        entry=f"remote:{worker.get('language', '?')}",
        version=str(declared.get("version") or "0"),
        description=str(declared.get("description") or ""),
        input_schema=declared.get("input"),
        tools=tuple(str(t) for t in declared.get("tools") or ()),
        spawns=tuple(str(t) for t in declared.get("spawns") or ()),
        reads=None if declared.get("reads") is None else tuple(declared["reads"]),
        optional_reads=tuple(declared.get("optional_reads") or ()),
        writes=None if declared.get("writes") is None else tuple(declared["writes"]),
        attach=str(declared.get("attach") or "none"),
        meta={
            "remote": True,
            "states": states,
            "start": str(declared.get("start") or states[0]),
            "language": str(worker.get("language") or ""),
        },
        code=str(declared.get("digest") or ""),
    )


def _tool(declared: dict[str, Any]) -> EffectDefinition:
    return EffectDefinition(
        name=str(declared["name"]),
        description=str(declared.get("description") or ""),
        input_schema=declared.get("input_schema") or {"type": "object"},
        output_schema=declared.get("output_schema"),
        policy=EffectPolicy.of(declared.get("policy")),
        provider=PROVIDER,
        operation=str(declared["name"]),
        version=str(declared.get("version") or ""),
    )


class WorkerProvider:
    """The engine's provider for tools that workers execute: a send becomes an `execute`
    instruction to the worker running the attempt, answered by its report."""

    def __init__(self, hub: RemoteHub) -> None:
        self.hub = hub

    async def invoke(self, operation: str, arguments: dict[str, Any], context: Any) -> Any:
        intent: Intent | None = _current_intent.get()
        if intent is None:
            raise EffectError(
                "unavailable", "no worker is running this call", effect=operation, sent=False
            )
        execution = uuid.uuid4().hex[:12]
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        intent.executions[execution] = future
        await intent.channel.put(
            {
                "execute": {
                    "execution": execution,
                    "effect": operation,
                    "arguments": arguments,
                    "key": getattr(context, "key", None),
                    "attempt": getattr(context, "attempt", 1),
                    "deadline": getattr(context, "deadline", None),
                    "scope": getattr(context, "scope", {}),
                }
            }
        )
        try:
            return await future
        finally:
            intent.executions.pop(execution, None)


class RemoteHub:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.sessions: dict[str, Session] = {}
        self.attempts: dict[str, Attempt] = {}
        self.pending: list[Attempt] = []
        self.changed = asyncio.Condition()
        self.declarations: dict[str, dict[str, Any]] = {}
        self.lifecycles: dict[str, str] = {}
        #: MCP servers registered through the API (`servers.py`)
        self.servers = Servers(runtime)
        self._watch: asyncio.Task[None] | None = None
        self.clock = time.monotonic

    # ---- registration and sessions ------------------------------------------------------------
    async def restore(self) -> None:
        """Registrations kept in the store: runs keep their pins while no worker is connected."""
        saved = await self.runtime.store.setting(REGISTRY_SETTING) or {}
        self.lifecycles = dict(await self.runtime.store.setting(LIFECYCLE_SETTING) or {})
        self.runtime.warnings.extend(await self.servers.restore())
        for declaration in saved.values():
            self._register(declaration["agent"], declaration.get("tools") or [], declaration)
        if self._watch is None:
            self._watch = asyncio.create_task(self._expire_loop())

    async def close(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            self._watch = None
        for attempt in list(self.attempts.values()):
            self._abandon(attempt, "the engine is stopping")

    def _register(self, agent: dict[str, Any], tools: list[dict[str, Any]], worker: Any) -> Any:
        definition = _definition(agent, worker)
        effects = [_tool(t) for t in tools if t["name"] in definition.tools]
        # the provider of worker-executed tools exists once a worker has registered a type
        self.runtime.registry.providers.setdefault(PROVIDER, WorkerProvider(self))
        self.runtime.registry.register_remote(definition, effects)
        return definition

    async def hello(self, declaration: dict[str, Any]) -> dict[str, Any]:
        offered = [str(p) for p in declaration.get("protocol") or []]
        common = [p for p in offered if p in PROTOCOLS]
        if not common:
            raise ProtocolError(
                f"no common protocol version: the worker speaks {offered}, the engine "
                f"{list(PROTOCOLS)}",
                status=409,
            )
        worker = {
            "worker_id": str(declaration.get("worker_id") or uuid.uuid4().hex[:8]),
            "language": str(declaration.get("language") or ""),
            "sdk": f"{declaration.get('sdk', '')} {declaration.get('sdk_version', '')}".strip(),
        }
        tools = list(declaration.get("tools") or [])
        serves: set[str] = set()
        refused = []
        saved = dict(await self.runtime.store.setting(REGISTRY_SETTING) or {})
        for agent in declaration.get("serves") or []:
            name = str(agent.get("type"))
            known = self.declarations.get(name) or saved.get(name)
            if (
                known is not None
                and str(known["agent"].get("version")) == str(agent.get("version"))
                and known["agent"].get("digest") != agent.get("digest")
            ):
                refused.append(
                    {"type": name, "why": "the same version is registered with another digest"}
                )
                continue
            try:
                self._register(agent, tools, worker)
            except (KeyError, ProtocolError) as exc:
                refused.append({"type": name, "why": str(exc)})
                continue
            record = {"agent": agent, "tools": [t for t in tools], **worker}
            self.declarations[name] = record
            saved[name] = record
            serves.add(name)
        await self.runtime.store.set_setting(REGISTRY_SETTING, saved)
        session = Session(
            id=secrets.token_hex(12),
            worker_id=worker["worker_id"],
            language=worker["language"],
            sdk=worker["sdk"],
            serves=serves,
            beat=self.clock(),
        )
        self.sessions[session.id] = session
        self.runtime.notify()
        return {
            "session_id": session.id,
            "protocol": common[0],
            "heartbeat": HEARTBEAT,
            "serves": sorted(serves),
            "refused": refused,
        }

    def session(self, session_id: str) -> Session:
        found = self.sessions.get(session_id)
        if found is None:
            raise ProtocolError("no such session (expired or closed): open a new one", 404)
        return found

    def beat(self, session_id: str) -> dict[str, Any]:
        session = self.session(session_id)
        session.beat = self.clock()
        return {
            "ok": True,
            "leases": [
                {"agent_id": a.record.id, "lease_epoch": a.lease.epoch}
                for a in session.held.values()
            ],
        }

    def close_session(self, session_id: str) -> None:
        session = self.sessions.pop(session_id, None)
        if session is not None:
            for attempt in list(session.held.values()):
                self._abandon(attempt, "its worker closed the session")

    def serving(self, type_name: str) -> bool:
        return any(type_name in s.serves for s in self.sessions.values())

    # ---- lifecycle and check (docs/protocol.md §13, §14) ---------------------------------------
    def lifecycle(self, name: str, version: str) -> str:
        return str(self.lifecycles.get(f"{name}@{version}") or "active")

    def closed(self, definition: Any) -> str | None:
        """Why this type takes no new runs (draining, retired), or None."""
        state = self.lifecycle(definition.name, definition.version)
        if state in CLOSED:
            return f"{definition.name} {definition.version} is {state}: it takes no new runs"
        return None

    async def set_lifecycle(self, name: str, state: str, version: str | None = None) -> dict:
        if state not in LIFECYCLES:
            raise ProtocolError(f"a lifecycle is one of {list(LIFECYCLES)}")
        definition = self.runtime.registry.agents.get(name)
        if definition is None:
            raise ProtocolError(f"no agent type {name} is registered", 404)
        version = version or definition.version
        self.lifecycles[f"{name}@{version}"] = state
        await self.runtime.store.set_setting(LIFECYCLE_SETTING, dict(self.lifecycles))
        self.runtime.notify()
        return {"type": name, "version": version, "lifecycle": state}

    def check(self, manifest: dict[str, Any]) -> dict[str, Any]:
        agents = {name: {"version": d.version} for name, d in self.runtime.registry.agents.items()}
        live = {name for name, d in self.runtime.registry.agents.items() if self.runnable(d)}
        servers = {
            name: str(getattr(p, "server_version", "") or "")
            for name, p in self.runtime.registry.providers.items()
            if hasattr(p, "server_version") and name not in self.runtime.registry.unreachable
        }
        return check_manifest(
            manifest,
            protocols=PROTOCOLS,
            agents=agents,
            live=live,
            lifecycle=self.lifecycles,
            mcp=servers,
        )

    def runnable(self, definition: Any) -> bool:
        """A local type always runs; a remote one while a live session serves it."""
        return not definition.meta.get("remote") or self.serving(definition.name)

    def can_run(self, record: Record) -> bool:
        """Whether a step of this record can start now: a local agent always; a remote one when
        a live session serves its type; none whose pinned version is retired."""
        pinned = record.definition
        if self.lifecycle(str(pinned.get("name") or record.agent), str(pinned.get("version"))) == (
            "retired"
        ):
            return False
        definition = self.runtime.registry.agents.get(record.definition.get("name") or "")
        definition = definition or self.runtime.registry.agents.get(record.agent)
        if definition is None or not definition.meta.get("remote"):
            return True
        return self.serving(definition.name)

    async def _expire_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT / 2)
            now = self.clock()
            for session in list(self.sessions.values()):
                if now - session.beat > HEARTBEAT * 3:
                    self.sessions.pop(session.id, None)
                    for attempt in list(session.held.values()):
                        self._abandon(attempt, "its worker stopped beating")
            for attempt in list(self.pending):
                if now - attempt.created > PICKUP:
                    self._abandon(attempt, "no worker took the step")
            for attempt in list(self.attempts.values()):
                if attempt.session is not None and attempt.session not in self.sessions:
                    self._abandon(attempt, "its worker's session ended")

    def _abandon(self, attempt: Attempt, why: str) -> None:
        """Nothing of the attempt commits: the executor cancels it and gives the lease back."""
        if attempt in self.pending:
            self.pending.remove(attempt)
        for executor in getattr(self.runtime, "executors", []):
            executor.cancel(attempt.record.id, why)
        for executor in list(getattr(self.runtime, "_temporary", [])):
            executor.cancel(attempt.record.id, why)
        if not attempt.done.done():
            attempt.done.cancel()

    # ---- tasks --------------------------------------------------------------------------------
    async def run(
        self, ctx: Any, record: Record, lease: Lease, root_input: dict[str, Any], definition: Any
    ) -> Transition | Fault:
        loop = asyncio.get_running_loop()
        attempt = Attempt(
            id=attempt_id(record.id, lease.epoch),
            record=record,
            lease=lease,
            ctx=ctx,
            root_input=root_input,
            states=tuple(definition.meta.get("states") or ()),
            credential=secrets.token_hex(16),
            done=loop.create_future(),
            created=self.clock(),
        )
        self.attempts[attempt.id] = attempt
        self.pending.append(attempt)
        async with self.changed:
            self.changed.notify_all()
        try:
            return await attempt.done
        finally:
            self.attempts.pop(attempt.id, None)
            if attempt in self.pending:
                self.pending.remove(attempt)
            for session in self.sessions.values():
                session.held.pop(attempt.id, None)
            for intent in attempt.intents.values():
                if not intent.task.done():
                    intent.task.cancel()

    def _take(self, session: Session) -> Attempt | None:
        # a poll still open from a worker that died (its client gone, its session expired)
        # must not take a step: nobody would run it
        if self.sessions.get(session.id) is not session:
            return None
        for attempt in self.pending:
            if attempt.record.agent in session.serves or (
                attempt.record.definition.get("name") in session.serves
            ):
                self.pending.remove(attempt)
                attempt.session = session.id
                session.held[attempt.id] = attempt
                return attempt
        return None

    async def poll(self, session_id: str, operation: str, wait: float) -> dict[str, Any] | None:
        session = self.session(session_id)
        session.beat = self.clock()
        given = session.polls.get(operation)
        if given is not None:  # a repeated poll: the same task while it is still this session's
            held = session.held.get(given)
            return self.task(held) if held is not None and not held.done.done() else None
        deadline = self.clock() + max(0.0, min(wait, 60.0))
        while True:
            if self.sessions.get(session.id) is not session:
                return None  # the session ended while this poll waited
            attempt = self._take(session)
            if attempt is not None:
                session.polls[operation] = attempt.id
                if len(session.polls) > 256:
                    session.polls.pop(next(iter(session.polls)))
                return self.task(attempt)
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None
            async with self.changed:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=remaining)
                except TimeoutError:
                    return None

    def task(self, attempt: Attempt) -> dict[str, Any]:
        record, ctx = attempt.record, attempt.ctx
        return {
            "attempt_id": attempt.id,
            "credential": attempt.credential,
            "agent_id": record.id,
            "root_id": record.id.split("/")[0],
            "name": record.name,
            "type": record.definition.get("name") or record.agent,
            "version": record.definition.get("version"),
            "state": record.state,
            "step": record.step,
            "lease_epoch": attempt.lease.epoch,
            "lease_expires": attempt.lease.expires,
            "input": record.input,
            "parameters": {**attempt.root_input, **record.input},
            "data": record.data,
            "wake": record.wake or {},
            "mailbox": [m["message"] for m in record.mailbox],
            "children": dict(record.children),
            "key_prefix": record.key(),
            "staging": record.staging(attempt.lease.epoch),
            "workspace": ctx.scope(),
            "tools": sorted(record.bindings),
            "schema_version": record.schema_version,
        }

    # ---- inside an attempt ---------------------------------------------------------------------
    def attempt(self, attempt_id_: str, credential: str | None) -> Attempt:
        found = self.attempts.get(attempt_id_)
        if found is None or found.done.done():
            raise ProtocolError("no such attempt (it ended, or its lease was lost)", 410)
        if not credential or not secrets.compare_digest(credential, found.credential):
            raise ProtocolError("this attempt's credential is required", 403)
        return found

    async def _await_call(self, intent: Intent) -> dict[str, Any]:
        """The next thing the worker must hear about the call: an execution to make, or the
        call's end (its result, or its error)."""
        getter = asyncio.ensure_future(intent.channel.get())
        try:
            done, _ = await asyncio.wait({intent.task, getter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not getter.done():
                getter.cancel()
        if getter in done and not getter.cancelled():
            return getter.result()
        try:
            return {"result": intent.task.result()}
        except EffectError as exc:
            return {"error": {"class": exc.cls, "message": exc.message, "code": exc.code}}
        except Exception as exc:  # not the effect's: the state sees it as a failed call
            return {"error": {"class": "failed", "message": f"{type(exc).__name__}: {exc}"}}

    async def effect(
        self, attempt: Attempt, operation: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        if operation in attempt.responses:
            return attempt.responses[operation]
        effect = str(request.get("effect") or "")
        arguments = dict(request.get("arguments") or {})
        intent_id = uuid.uuid4().hex[:12]
        channel: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def call() -> Any:
            return await attempt.ctx.invoke(
                effect,
                arguments,
                call_name=request.get("call_name"),
                idempotency_key=request.get("idempotency_key"),
            )

        intent = Intent(intent_id, asyncio.get_running_loop().create_task(_noop()), channel)
        token = _current_intent.set(intent)
        try:
            intent.task = asyncio.get_running_loop().create_task(call())
        finally:
            _current_intent.reset(token)
        attempt.intents[intent_id] = intent
        answer = {"intent": intent_id, **await self._await_call(intent)}
        attempt.responses[operation] = answer
        return answer

    async def report(
        self, attempt: Attempt, operation: str, intent_id: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        if operation in attempt.responses:
            return attempt.responses[operation]
        intent = attempt.intents.get(intent_id)
        if intent is None:
            raise ProtocolError(f"no call {intent_id} in this attempt", 404)
        execution = str(request.get("execution") or "")
        future = intent.executions.get(execution)
        if future is None or future.done():
            raise ProtocolError(f"no execution {execution} waiting in call {intent_id}", 409)
        if request.get("outcome") == "completed":
            future.set_result(request.get("result"))
        else:
            error = request.get("error") or {}
            cls = str(error.get("class") or "failed")
            if request.get("outcome") == "unknown":
                cls = "indeterminate"
            future.set_exception(
                EffectError(
                    cls,
                    str(error.get("message") or "the worker reported a failure"),
                    effect=str(request.get("effect") or ""),
                    code=error.get("code"),
                    sent=bool(error.get("sent", True)),
                )
            )
        answer = {"intent": intent_id, **await self._await_call(intent)}
        attempt.responses[operation] = answer
        return answer

    def complete(self, attempt: Attempt, operation: str, request: dict[str, Any]) -> dict[str, Any]:
        if operation in attempt.responses:
            return attempt.responses[operation]
        outcome = self._outcome(attempt, request)
        if not attempt.done.done():
            attempt.done.set_result(outcome)
        answer = {"accepted": True}
        attempt.responses[operation] = answer
        return answer

    def _outcome(self, attempt: Attempt, request: dict[str, Any]) -> Transition | Fault:
        effects = attempt.ctx.effects
        crossings = list(effects.crossings)
        if "fault" in request:
            return Fault(str(request["fault"])[:2000], crossings=crossings)
        states = set(attempt.states)

        def known(name: Any, what: str) -> str | None:
            if name is None:
                return None
            if str(name) not in states:
                raise ProtocolError(f"{what} names no state of this agent type: {name!r}")
            return str(name)

        try:
            data = request.get("data")
            if not isinstance(data, dict):
                raise ProtocolError("data must be an object")
            spawns = {
                str(n): (str(c["agent"]), dict(c.get("input") or {}))
                for n, c in (request.get("spawns") or {}).items()
            }
            common = {
                "data": data,
                "signals": [(str(t), s) for t, s in request.get("signals") or []],
                "published": dict(effects.published),
                "signals_seen": int(request.get("signals_seen") or 0),
                "notes": dict(request.get("notes") or {}),
                "schema_version": effects.schema_version,
                "crossings": crossings,
            }
            if request.get("done"):
                return Transition(done=True, **common)
            if request.get("wait") is not None:
                known(request.get("then"), "then")
                wait = dict(request["wait"])
                if wait.get("kind") == "join":
                    known(wait.get("on_fault"), "on_fault")
                return Transition(wait=wait, then=request.get("then"), spawns=spawns, **common)
            state = known(request.get("state"), "the next state")
            if state is None:
                raise ProtocolError("an outcome has one of: state, wait, done, fault")
            return Transition(
                state=state, spawns=spawns, attach=dict(request.get("attach") or {}), **common
            )
        except (ProtocolError, KeyError, TypeError, ValueError) as exc:
            return Fault(f"the worker's outcome is not valid: {exc}", crossings=crossings)


async def _noop() -> None:
    return None


def remote_definition_problems(definition: Any) -> list[str]:
    """What a remote definition lacks to run (used when listing the registry)."""
    return [] if definition.meta.get("states") else [f"{definition.name}: no states declared"]


__all__ = [
    "HEARTBEAT",
    "PROTOCOL",
    "PROVIDER",
    "ProtocolError",
    "RemoteHub",
    "WorkerProvider",
    "attempt_id",
    "remote_definition_problems",
]
