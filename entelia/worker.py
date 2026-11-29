"""A worker: one process that runs agent states and serves effects for an engine.

    worker = Worker("http://127.0.0.1:8080", agents=[Total], effects=[add])
    async with worker:
        ...                                  # or: await worker.run()

    entelia worker --url http://engine:8080 --agents mypkg.agents --effects mypkg.effects

The worker opens a session (registering its definitions), keeps it alive, long-polls the engine
for agent tasks, runs one state per task and reports the outcome. When it serves effects it also
listens on a data-plane address (HTTP, or a Unix socket with `ipc=`) where agent workers send
invocations whose tokens the engine signed.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import logging
import os
import socket
import tempfile
import time
import traceback
import uuid
from collections.abc import Iterable
from typing import Any

import httpx
import jsonschema

from . import __version__
from .agent import Agent, AgentDefinitionError, outcome_of
from .context import Context
from .dataplane import serve_http, serve_unix
from .effect import EffectContext, EffectDefinition, EffectError, definition_of
from .protocol import (
    PROTOCOL,
    SDK,
    SESSION,
    TokenError,
    Workspace,
    digest,
    operation,
    put_object,
    verify_token,
)

log = logging.getLogger("entelia.worker")


class WorkerError(RuntimeError):
    """The engine refused the worker (protocol, authorization, definitions)."""


class Worker:
    def __init__(
        self,
        url: str,
        *,
        agents: Iterable[type[Agent]] = (),
        effects: Iterable[Any] = (),
        token: str | None = None,
        worker_id: str | None = None,
        concurrency: int = 4,
        listen: str = "127.0.0.1:0",
        advertise: str | None = None,
        ipc: str | bool | None = None,
        poll_wait: float = 20.0,
        unavailable_wait: float = 10.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.agents: dict[tuple[str, str], type[Agent]] = {}
        for cls in agents:
            cls.check()
            self.agents[(cls.name, cls.version)] = cls
        self.effects: dict[tuple[str, str], EffectDefinition] = {}
        for fn in effects:
            d = definition_of(fn)
            self.effects[(d.name, d.version)] = d
        self.token = token if token is not None else os.environ.get("ENTELIA_TOKEN") or None
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.concurrency = concurrency
        self.listen = listen
        self.advertise = advertise
        self.ipc = ipc
        self.poll_wait = poll_wait
        self.unavailable_wait = unavailable_wait
        self.session: str | None = None
        self.invocation_key: str | None = None
        self.heartbeat = 5.0
        self.hello: dict[str, Any] = {}
        self.http: httpx.AsyncClient = None  # type: ignore[assignment]
        self._tasks: list[asyncio.Task] = []
        self._server: asyncio.Server | None = None
        self._connectivity: dict[str, Any] | None = None
        self._running_invocations: dict[str, asyncio.Future] = {}
        self._socket_dir: str | None = None
        self.steps = 0

    # ---- lifecycle ------------------------------------------------------------------------
    async def __aenter__(self) -> Worker:
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        headers = {"authorization": f"Bearer {self.token}"} if self.token else {}
        self.http = httpx.AsyncClient(
            base_url=self.url, headers=headers, timeout=self.poll_wait + 30
        )
        if self.effects:
            await self._serve_effects()
        await self._open_session()
        self._tasks.append(asyncio.create_task(self._beat_loop(), name="entelia-beat"))
        if self.agents:
            for n in range(self.concurrency):
                self._tasks.append(asyncio.create_task(self._poll_loop(), name=f"entelia-poll-{n}"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks = []
        if self.session and self.http is not None:
            with contextlib.suppress(httpx.HTTPError):
                await self.http.delete(f"/v2/sessions/{self.session}")
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        if self.http is not None:
            await self.http.aclose()

    async def run(self) -> None:
        """Serve until cancelled."""
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    # ---- the session ----------------------------------------------------------------------
    def definitions(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "agents": [cls.definition() for cls in self.agents.values()],
            "effects": [d.definition() for d in self.effects.values()],
        }

    async def _open_session(self) -> None:
        body = {
            "worker_id": self.worker_id,
            "language": "python",
            "sdk": SDK,
            "sdk_version": __version__,
            "protocol": [PROTOCOL],
            "host": socket.gethostname(),
            "connectivity": self._connectivity,
            **self.definitions(),
        }
        got = await self.http.post("/v2/sessions", json=body)
        if got.status_code >= 400:
            raise WorkerError(f"the engine refused the session: {got.status_code} {got.text}")
        self.hello = got.json()
        if self.hello.get("refused"):
            raise WorkerError(f"the engine refused definitions: {self.hello['refused']}")
        self.session = self.hello["session_id"]
        self.invocation_key = self.hello.get("invocation_key")
        self.heartbeat = float(self.hello.get("heartbeat") or 5.0)

    async def _beat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat)
            try:
                got = await self.http.post(f"/v2/sessions/{self.session}/beat")
                if got.status_code == 404:
                    log.warning("the session expired; opening a new one")
                    await self._open_session()
            except httpx.HTTPError as exc:
                log.warning("heartbeat failed: %s", exc)

    # ---- agents ---------------------------------------------------------------------------
    async def _poll_loop(self) -> None:
        while True:
            try:
                got = await self.http.post(
                    f"/v2/sessions/{self.session}/poll",
                    json={"operation": operation(), "wait": self.poll_wait},
                )
            except httpx.HTTPError as exc:
                log.warning("poll failed: %s", exc)
                await asyncio.sleep(1)
                continue
            if got.status_code == 200:
                await self.run_task(got.json())
            elif got.status_code != 204:
                await asyncio.sleep(0.5)

    async def run_task(self, task: dict[str, Any]) -> None:
        cls = self.agents.get((task["type"], task["version"]))
        ctx = Context(self, task)
        data = copy.deepcopy(task.get("data") or {})
        spawns: dict[str, Any] = {}
        if cls is None:
            outcome: dict[str, Any] = {
                "fault": f"this worker has no {task['type']} {task['version']}"
            }
        else:
            outcome, spawns = await self._run_state(cls, ctx, data)
        body = {
            "operation": operation(),
            "data": data,
            "outcome": outcome,
            "spawns": spawns,
            "signals": [list(s) for s in ctx.signals],
            "signals_seen": ctx.signals_seen,
            "notes": ctx.notes,
        }
        for attempt in range(5):
            try:
                got = await ctx._http.post(
                    f"/v2/attempts/{task['attempt_id']}/complete",
                    json=body,
                    headers={"x-entelia-credential": task["credential"]},
                )
                if got.status_code >= 400:
                    log.warning(
                        "the engine did not accept the step of %s: %s", ctx.agent_id, got.text
                    )
                self.steps += 1
                return
            except httpx.HTTPError as exc:
                log.warning("complete failed (%s), retrying", exc)
                await asyncio.sleep(0.2 * (attempt + 1))

    @staticmethod
    async def _run_state(cls: type[Agent], ctx: Context, data: dict[str, Any]):
        handler = cls.states().get(ctx.state)
        if handler is None:
            return {"fault": f"{cls.__name__} has no state {ctx.state!r}"}, {}
        try:
            result = handler(cls(), ctx, data)
            if inspect.isawaitable(result):
                result = await result
            return outcome_of(cls, result)
        except AgentDefinitionError as exc:
            return {"fault": f"{type(exc).__name__}: {exc}"}, {}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            text = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            return {"fault": text[:2000]}, {}

    # ---- effects --------------------------------------------------------------------------
    async def _serve_effects(self) -> None:
        if self.ipc:
            path = self.ipc if isinstance(self.ipc, str) else None
            if path is None:
                self._socket_dir = tempfile.mkdtemp(prefix="entelia-")
                path = os.path.join(self._socket_dir, "effects.sock")
            self._server = await serve_unix(self._handle, path)
            self._connectivity = {"kind": "ipc", "path": path, "host": socket.gethostname()}
            return
        host, _, port = self.listen.rpartition(":")
        self._server = await serve_http(self._handle, host or "127.0.0.1", int(port or 0))
        bound = self._server.sockets[0].getsockname()[1]
        url = self.advertise or f"http://{host or '127.0.0.1'}:{bound}"
        self._connectivity = {"kind": "http", "url": url}

    async def _handle(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        if method != "POST" or path.rstrip("/") != "/invoke":
            return 404, {"error": {"class": "invalid", "message": f"no route {method} {path}"}}
        try:
            claims = verify_token(self.invocation_key or "", str(body.get("token", "")))
        except (TokenError, ValueError) as exc:
            return 403, {"error": {"class": "refused", "message": str(exc)}}
        arguments = body.get("arguments") or {}
        if claims.get("digest") != digest(arguments):
            return 403, {
                "error": {
                    "class": "refused",
                    "message": "the arguments are not the ones authorized",
                }
            }
        definition = self.effects.get((claims["effect"], claims["version"]))
        if definition is None:
            return 404, {
                "error": {
                    "class": "refused",
                    "message": f"{claims['effect']} {claims['version']} is not served here",
                }
            }
        inv = claims["inv"]
        running = self._running_invocations.get(inv)
        if running is None:
            running = asyncio.ensure_future(self._invoke(definition, claims, arguments))
            self._running_invocations[inv] = running
            running.add_done_callback(lambda _f: self._running_invocations.pop(inv, None))
        return await asyncio.shield(running)

    async def _invoke(self, d: EffectDefinition, claims: dict[str, Any], arguments: dict[str, Any]):
        inv = claims["inv"]
        try:
            jsonschema.validate(arguments, d.input_schema)
        except jsonschema.ValidationError as exc:
            error = {"class": "invalid", "message": exc.message}
            await self._report(inv, {"outcome": "failed", "error": error})
            return 422, {"error": error}
        workspace = Workspace(claims["grant"]) if claims.get("grant") else None
        loop = asyncio.get_running_loop()

        def progress(message: str, fraction: float | None = None) -> None:
            body = {"operation": operation(), "message": message, "fraction": fraction}
            asyncio.run_coroutine_threadsafe(self._progress(inv, body), loop)

        ctx = EffectContext(
            invocation=inv, effect=d.name, version=d.version, key=claims.get("key", ""),
            run=claims.get("run", ""), agent=claims.get("agent", ""), policy=claims.get("policy") or {},
            workspace=workspace, progress=progress,
        )  # fmt: skip
        kwargs = dict(arguments)
        if d.context_parameter:
            kwargs[d.context_parameter] = ctx
        try:
            if inspect.iscoroutinefunction(d.fn):
                result = await asyncio.wait_for(d.fn(**kwargs), d.timeout)
            else:
                result = await asyncio.wait_for(asyncio.to_thread(d.fn, **kwargs), d.timeout)
        except EffectError as exc:
            error = exc.to_json()
            outcome = "unknown" if exc.kind == "indeterminate" else "failed"
            await self._report(inv, {"outcome": outcome, "error": error})
            return 422, {"error": error}
        except TimeoutError:
            error = {"class": "timeout", "message": f"{d.name} took longer than {d.timeout}s"}
            # it may have done part of its work: unknown, not failed
            await self._report(inv, {"outcome": "unknown", "error": error})
            return 504, {"error": error}
        except Exception as exc:
            error = {"class": "failed", "message": f"{type(exc).__name__}: {exc}"}
            await self._report(inv, {"outcome": "failed", "error": error})
            return 422, {"error": error}
        try:
            data = json.dumps({"result": result}, ensure_ascii=False).encode()
            await asyncio.to_thread(put_object, claims["result"], data)
        except Exception as exc:
            error = {"class": "indeterminate", "message": f"the result could not be stored: {exc}"}
            await self._report(inv, {"outcome": "unknown", "error": error})
            return 503, {"error": error}
        sha = hashlib.sha256(data).hexdigest()
        reference = f"results/{claims['run']}/{inv}.json"
        if not await self._report(
            inv, {"outcome": "completed", "result_ref": reference, "sha256": sha}
        ):
            return 503, {
                "error": {"class": "indeterminate", "message": "the engine did not take the report"}
            }
        return 200, {"result": result, "result_ref": reference, "sha256": sha}

    async def _report(self, inv: str, body: dict[str, Any]) -> bool:
        """Commit an invocation's outcome in the engine; the agent sees nothing before this."""
        body = {"operation": operation(), **body}
        deadline = time.monotonic() + 30
        while True:
            try:
                got = await self.http.post(
                    f"/v2/invocations/{inv}/report",
                    json=body,
                    headers={SESSION: self.session or ""},
                )
                if got.status_code < 400:
                    return True
                log.warning("the engine refused the report of %s: %s", inv, got.text)
                return False
            except httpx.HTTPError as exc:
                if time.monotonic() > deadline:
                    log.error("could not report %s: %s", inv, exc)
                    return False
                await asyncio.sleep(0.5)

    async def _progress(self, inv: str, body: dict[str, Any]) -> None:
        with contextlib.suppress(httpx.HTTPError):
            await self.http.post(f"/v2/invocations/{inv}/progress", json=body)


__all__ = ["Worker", "WorkerError"]
