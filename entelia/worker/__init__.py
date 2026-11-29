"""The Python SDK's worker: runs agent code for an engine over the execution protocol
(docs/protocol.md). The agent API is the same as in-process (`Agent`, `@state`, `Spawn`,
`Wait`, `Done`, `ctx.call`, `ctx.write`, `ctx.read`, `ctx.files`); every decision is the
engine's: the worker only runs one state's code and reports what it asked for.

    worker = Worker("http://engine:8080", agents={"survey": Survey}, tools=[measure])
    await worker.run()

    entelia worker --url http://engine:8080 --config worker.yaml

`worker.yaml` names agents and tool modules the way entelia.yaml does:

    agents:
      survey: {entry: examples.survey.agents:Survey, spawns: [inspect], reads: [finding],
               writes: [survey_report]}
    tools: [examples.survey.tools]

A tool the agents call is executed here when this worker declares it (a `@tool` function of the
listed modules); the engine decides whether it is called at all and journals what happened.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import inspect
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..kernel.effects import EffectError
from ..kernel.process import Fault, Record, Transition
from ..ports.effects import EffectContext
from ..providers.effect.python import PythonProvider
from ..sdk.agent import StepEffects, run_state, states_of
from ..sdk.contracts import Artifact
from ..sdk.effect import definition_of

PROTOCOL = "1"
SDK = "entelia-python"
CREDENTIAL = "X-Entelia-Credential"
log = logging.getLogger("entelia.worker")


@dataclass
class AgentType:
    """An agent type this worker serves: its class and its declaration."""

    name: str
    cls: type
    version: str = "0"
    tools: list[str] = field(default_factory=list)
    spawns: list[str] = field(default_factory=list)
    reads: list[str] | None = None
    writes: list[str] | None = None
    optional_reads: list[str] = field(default_factory=list)
    input: dict[str, Any] | None = None
    attach: str = "none"
    description: str = ""

    def declaration(self) -> dict[str, Any]:
        states = sorted(states_of(self.cls))
        start = getattr(self.cls, "start", None) or (states[0] if states else None)
        body = {
            "type": self.name,
            "version": self.version,
            "states": [start, *[s for s in states if s != start]] if start else states,
            "start": start,
            "tools": self.tools,
            "spawns": self.spawns,
            "reads": self.reads,
            "writes": self.writes,
            "optional_reads": self.optional_reads,
            "input": self.input,
            "attach": self.attach,
            "description": self.description or (inspect.getdoc(self.cls) or ""),
        }
        body["digest"] = _digest(self.cls, body)
        return body


def _digest(cls: type, declaration: dict[str, Any]) -> str:
    """Changes when the agent's code or declaration changes."""
    digest = hashlib.sha256()
    module = sys.modules.get(cls.__module__)
    try:
        digest.update(inspect.getsource(module).encode() if module else b"")
    except (OSError, TypeError):
        digest.update(cls.__qualname__.encode())
    digest.update(json.dumps(declaration, sort_keys=True, default=str).encode())
    return "sha256:" + digest.hexdigest()[:32]


class ProtocolFailure(RuntimeError):
    """The engine refused a request (its answer says why)."""


class _Http:
    """Requests to the engine, repeated on transport errors with the same body (operation ids
    make that safe)."""

    def __init__(self, url: str, token: str | None, client: Any = None) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = client or httpx.AsyncClient(base_url=url.rstrip("/"), timeout=90)
        self.client.headers.update(headers)

    async def request(
        self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(5):
            try:
                return await self.client.request(method, path, json=body, headers=headers)
            except httpx.TransportError as exc:
                last = exc
                await asyncio.sleep(min(0.2 * 2**attempt, 2.0))
        raise ProtocolFailure(f"the engine did not answer {method} {path}: {last}")

    async def json(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
        response = await self.request(method, path, body, **kw)
        if response.status_code >= 400:
            raise ProtocolFailure(f"{method} {path}: {response.status_code} {response.text[:300]}")
        return response.json() if response.content else None

    async def close(self) -> None:
        await self.client.aclose()


def _op() -> str:
    return uuid.uuid4().hex


class RemoteFiles:
    """`ctx.files` over the protocol: the engine applies the workspace rules."""

    def __init__(self, ctx: RemoteContext) -> None:
        self._ctx = ctx

    async def _files(self, op: str, **body: Any) -> Any:
        response = await self._ctx._post_raw("files", {"op": op, **body})
        if response.status_code == 404:
            raise FileNotFoundError(body.get("path"))
        if response.status_code == 403:
            raise PermissionError(response.json().get("error"))
        if response.status_code >= 400:
            raise OSError(response.json().get("error") or response.text)
        return response.json()

    @staticmethod
    def _b64(data: bytes | str) -> str:
        raw = data.encode() if isinstance(data, str) else data
        return base64.b64encode(raw).decode()

    async def read(self, path: str) -> bytes:
        return base64.b64decode((await self._files("read", path=path))["data"])

    async def read_text(self, path: str) -> str:
        return (await self.read(path)).decode()

    async def exists(self, path: str) -> bool:
        return bool((await self._files("exists", path=path))["exists"])

    async def create(self, path: str, data: bytes | str) -> bool:
        return bool((await self._files("create", path=path, data=self._b64(data)))["created"])

    async def write(self, path: str, data: bytes | str) -> None:
        await self._files("write", path=path, data=self._b64(data))

    async def digest(self, path: str) -> str | None:
        return (await self._files("digest", path=path))["digest"]

    async def edit(self, path: str, data: bytes | str, *, expected: str | None) -> str:
        body = {"path": path, "data": self._b64(data), "expected": expected}
        return (await self._files("edit", **body))["digest"]

    async def list(self, prefix: str) -> list[str]:
        return list((await self._files("list", prefix=prefix))["paths"])


class RemoteContext:
    """The context a state gets in a worker: the same API as in-process; every rule-bearing
    call goes to the engine's attempt."""

    def __init__(self, worker: Worker, task: dict[str, Any], record: Record) -> None:
        self._worker = worker
        self._task = task
        self.record = record
        self.effects = StepEffects()
        self.files = RemoteFiles(self)
        self.parameters = dict(task.get("parameters") or {})
        self._path = f"/v1/attempts/{task['attempt_id']}"
        self._headers = {CREDENTIAL: task["credential"]}

    # what the step starts with
    @property
    def id(self) -> str:
        return self.record.id

    @property
    def name(self) -> str:
        return self.record.name or self.record.id

    @property
    def children(self) -> dict[str, str]:
        return dict(self.record.children)

    @property
    def input(self) -> dict[str, Any]:
        return self.record.input

    @property
    def step(self) -> int:
        return self.record.step

    @property
    def state_name(self) -> str:
        return self.record.state

    @property
    def woke(self) -> dict[str, Any]:
        return self.record.wake or {}

    @property
    def signals(self) -> list[Any]:
        self.effects.signals_seen = len(self.record.mailbox)
        return [m["message"] for m in self.record.mailbox]

    @property
    def staging(self) -> str:
        return str(self._task["staging"])

    def effect_key(self, name: str) -> str:
        return f"{self._task['key_prefix']}/{name}"

    def scope(self) -> dict[str, Any]:
        return dict(self._task.get("workspace") or {})

    def service(self, name: str) -> Any:
        return self._worker.services.get(name)

    def extension(self, name: str) -> dict[str, Any]:
        return {}

    # requests to the attempt
    async def _post_raw(self, what: str, body: dict[str, Any]) -> httpx.Response:
        return await self._worker.http.request(
            "POST", f"{self._path}/{what}", body, headers=self._headers
        )

    async def _post(self, what: str, body: dict[str, Any]) -> Any:
        return await self._worker.http.json(
            "POST", f"{self._path}/{what}", body, headers=self._headers
        )

    async def _get(self, what: str, params: str = "") -> httpx.Response:
        return await self._worker.http.request(
            "GET", f"{self._path}/{what}{params}", headers=self._headers
        )

    # tools
    async def call(
        self,
        effect: str,
        /,
        *,
        call_name: str | None = None,
        idempotency_key: str | None = None,
        **arguments: Any,
    ) -> Any:
        return await self.invoke(
            effect, arguments, call_name=call_name, idempotency_key=idempotency_key
        )

    async def invoke(
        self,
        effect: str,
        arguments: dict[str, Any],
        *,
        call_name: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        if call_name is not None and idempotency_key is not None:
            raise ValueError("give call_name or idempotency_key, not both")
        answer = await self._post(
            "effects",
            {
                "operation": _op(),
                "effect": effect,
                "arguments": arguments,
                "call_name": call_name,
                "idempotency_key": idempotency_key,
            },
        )
        while "execute" in answer:
            execution = answer["execute"]
            report = await self._worker.execute(execution)
            answer = await self._post(
                f"effects/{answer['intent']}/report",
                {"operation": _op(), "execution": execution["execution"], **report},
            )
        if "error" in answer:
            error = answer["error"]
            raise EffectError(
                str(error.get("class") or "failed"),
                str(error.get("message") or ""),
                effect=effect,
                code=error.get("code"),
            )
        return answer.get("result")

    def tools(self) -> list[str]:
        return sorted(self._task.get("tools") or [])

    def tool_spec(self, effect: str) -> dict[str, Any] | None:
        found = self._worker.tool_definitions.get(effect)
        if found is None or effect not in self.tools():
            return None
        return {
            "name": found.name,
            "description": found.description,
            "input_schema": found.input_schema,
            "output_schema": found.output_schema,
        }

    # artifacts
    async def write(self, artifact: Artifact | str, payload: Any = None, **envelope: Any) -> str:
        if isinstance(artifact, Artifact):
            body = artifact.model_dump()
        else:
            body = {"artifact_type": artifact, "payload": payload or {}, **envelope}
        response = await self._post_raw("artifacts", {"operation": _op(), **body})
        if response.status_code >= 400:
            raise RuntimeError(response.json().get("error") or response.text)
        path = response.json()["path"]
        self.effects.published[body["artifact_type"]] = {"path": path}
        return path

    async def read(self, kind: str, by: str | None = None) -> Artifact:
        response = await self._get(f"artifacts/{kind}", f"?by={by}" if by else "")
        if response.status_code == 404:
            raise LookupError(response.json().get("error") or kind)
        if response.status_code >= 400:
            raise RuntimeError(response.json().get("error") or response.text)
        return Artifact.model_validate(response.json())

    async def has(self, kind: str, by: str | None = None) -> bool:
        query = f"?has=1&by={by}" if by else "?has=1"
        response = await self._get(f"artifacts/{kind}", query)
        return bool(response.json().get("has"))

    async def state(self) -> dict[str, Any]:
        return (await self._get("state")).json()

    async def children_view(self) -> list[dict[str, Any]]:
        return (await self._get("children")).json()

    # what the state asks for besides its return value
    def note(self, **entry: Any) -> None:
        self.effects.notes.update(entry)

    def signal(self, target: str, signal: Any) -> None:
        self.effects.signals.append((target, signal))

    def discard(self) -> None:
        return None


def _record(task: dict[str, Any]) -> Record:
    return Record(
        id=task["agent_id"],
        agent=task["type"],
        state=task["state"],
        name=task.get("name"),
        input=dict(task.get("input") or {}),
        step=int(task["step"]),
        data=dict(task.get("data") or {}),
        wake=task.get("wake") or None,
        mailbox=[{"message": m} for m in task.get("mailbox") or []],
        children=dict(task.get("children") or {}),
        schema_version=int(task.get("schema_version") or 1),
        definition={"name": task["type"], "version": task.get("version")},
    )


def outcome_of(outcome: Transition | Fault) -> dict[str, Any]:
    """The request the worker sends: what the state asked for (the engine validates it)."""
    if isinstance(outcome, Fault):
        return {"fault": outcome.error}
    body: dict[str, Any] = {
        "data": outcome.data,
        "signals": [[t, s] for t, s in outcome.signals],
        "notes": outcome.notes,
        "signals_seen": outcome.signals_seen,
        "spawns": {n: {"agent": a, "input": i} for n, (a, i) in outcome.spawns.items()},
        "attach": outcome.attach,
    }
    if outcome.done:
        body["done"] = True
    elif outcome.wait is not None:
        body.update(wait=outcome.wait, then=outcome.then)
    else:
        body["state"] = outcome.state
    return body


class Worker:
    def __init__(
        self,
        url: str,
        *,
        agents: dict[str, type | AgentType],
        tools: list[Any] = (),  # type: ignore[assignment]
        token: str | None = None,
        worker_id: str | None = None,
        concurrency: int = 4,
        services: dict[str, Any] | None = None,
        http: Any = None,
    ) -> None:
        self.http = _Http(url, token or os.environ.get("ENTELIA_TOKEN"), http)
        self.agents = {
            name: spec if isinstance(spec, AgentType) else AgentType(name, spec)
            for name, spec in agents.items()
        }
        self.provider = PythonProvider()
        self.tool_definitions = {}
        for fn in tools:
            definition = definition_of(fn)
            self.provider.add(definition, fn)
            self.tool_definitions[definition.name] = definition
        self.worker_id = worker_id or f"py-{uuid.uuid4().hex[:8]}"
        self.concurrency = concurrency
        self.services = dict(services or {})
        self.session: str | None = None
        self.heartbeat = 5.0
        self.ran = 0

    def hello_body(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "language": "python",
            "sdk": SDK,
            "sdk_version": _version(),
            "protocol": [PROTOCOL],
            "serves": [a.declaration() for a in self.agents.values()],
            "tools": [
                {
                    "name": d.name,
                    "description": d.description,
                    "input_schema": d.input_schema,
                    "output_schema": d.output_schema,
                    "policy": d.policy.as_dict(),
                    "version": d.version,
                }
                for d in self.tool_definitions.values()
            ],
        }

    async def hello(self) -> dict[str, Any]:
        answer = await self.http.json("POST", "/v1/sessions", self.hello_body())
        self.session = answer["session_id"]
        self.heartbeat = float(answer.get("heartbeat") or 5)
        for refused in answer.get("refused") or []:
            log.warning("the engine refused %s: %s", refused.get("type"), refused.get("why"))
        return answer

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat)
            try:
                response = await self.http.request("POST", f"/v1/sessions/{self.session}/beat")
                if response.status_code == 404:  # expired, or the engine restarted: a new one
                    await self.hello()
            except ProtocolFailure as exc:  # the engine is away: keep trying
                log.warning("beat: %s", exc)

    async def run(self, stop: asyncio.Event | None = None, *, ready: Any = None) -> None:
        """Serve until `stop` is set (or forever); `ready(hello answer)` once registered."""
        stop = stop or asyncio.Event()
        answer = await self.hello()
        if ready is not None:
            ready(answer)
        beat = asyncio.create_task(self._beat())
        loops = [asyncio.create_task(self._loop(stop)) for _ in range(self.concurrency)]
        try:
            await stop.wait()
        finally:
            for task in [beat, *loops]:
                task.cancel()
            await asyncio.gather(beat, *loops, return_exceptions=True)
            if self.session is not None:
                await self.http.request("DELETE", f"/v1/sessions/{self.session}")
            await self.http.close()

    async def _loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                operation = _op()
                response = await self.http.request(
                    "POST",
                    f"/v1/sessions/{self.session}/poll",
                    {"operation": operation, "wait": 20},
                )
                if response.status_code == 404:  # expired, or the engine restarted
                    await self.hello()
                    continue
                if response.status_code == 204:
                    continue
                if response.status_code >= 400:
                    await asyncio.sleep(1)
                    continue
                await self.run_task(response.json())
            except ProtocolFailure as exc:  # the engine is away: the attempt is its to settle
                log.warning("%s", exc)
                await asyncio.sleep(1)

    async def run_task(self, task: dict[str, Any]) -> None:
        spec = self.agents.get(task["type"])
        record = _record(task)
        ctx = RemoteContext(self, task, record)
        if spec is None:
            outcome: Transition | Fault = Fault(f"this worker does not serve {task['type']}")
        else:
            outcome = await run_state(spec.cls, record, ctx)
        response = await ctx._post_raw("complete", {"operation": _op(), **outcome_of(outcome)})
        if response.status_code >= 400:
            log.warning("%s: the outcome was not taken: %s", task["agent_id"], response.text)
        self.ran += 1

    async def execute(self, instruction: dict[str, Any]) -> dict[str, Any]:
        """Run a tool the engine authorized; the report the engine journals."""
        context = EffectContext(
            root="",
            agent="",
            step=0,
            state="",
            workspace=str((instruction.get("scope") or {}).get("workspace") or ""),
            key=instruction.get("key"),
            deadline=instruction.get("deadline"),
            attempt=int(instruction.get("attempt") or 1),
            scope=dict(instruction.get("scope") or {}),
        )
        try:
            result = await self.provider.invoke(
                instruction["effect"], dict(instruction.get("arguments") or {}), context
            )
        except EffectError as exc:
            outcome = "unknown" if exc.cls == "indeterminate" else "failed"
            return {
                "outcome": outcome,
                "error": {
                    "class": exc.cls,
                    "message": exc.message,
                    "code": exc.code,
                    "sent": exc.sent,
                },
            }
        except Exception as exc:
            return {"outcome": "failed", "error": {"class": "failed", "message": str(exc)}}
        return {"outcome": "completed", "result": result}


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("entelia")
    except Exception:
        return ""


def _load(entry: str) -> Any:
    module, _, attr = entry.partition(":")
    return getattr(importlib.import_module(module), attr)


def load_config(config: str | Path | dict[str, Any]) -> tuple[dict[str, AgentType], list[Any]]:
    """The agents and tools a worker configuration names."""
    import yaml

    if not isinstance(config, dict):
        config = yaml.safe_load(Path(config).read_text()) or {}
    agents = {}
    for name, declared in (config.get("agents") or {}).items():
        agents[name] = AgentType(
            name=name,
            cls=_load(str(declared["entry"])),
            version=str(declared.get("version", "0")),
            tools=list(declared.get("tools") or []),
            spawns=list(declared.get("spawns") or []),
            reads=declared.get("reads"),
            writes=declared.get("writes"),
            optional_reads=list(declared.get("optional_reads") or []),
            input=declared.get("input"),
            attach=str(declared.get("attach") or "none"),
        )
    tools = []
    for module_name in config.get("tools") or []:
        module = importlib.import_module(str(module_name))
        tools += [
            fn
            for fn in vars(module).values()
            if callable(fn) and getattr(fn, "__entelia_effect__", None) is not None
        ]
    return agents, tools


__all__ = [
    "PROTOCOL",
    "AgentType",
    "ProtocolFailure",
    "RemoteContext",
    "Worker",
    "load_config",
    "outcome_of",
]
