"""The worker: runs agent states and serves effects for an engine (worker protocol `/v3`).

    await Worker("http://127.0.0.1:8000", agents=[Research], effects=[web]).run()

One loop takes three kinds of task: a **step** (run a state's handler on the run's frozen snapshot
and report the transition it returns), an **invoke** (run an effect, write its result through the
granted object, report it by reference), a **reconcile** (ask an effect's provider what became of a
key). Heartbeats renew the leases of what is running and carry cancellations. Reports are retried
with the same body until the engine answers; a repeat is answered with the first answer.

The worker decides nothing: the engine validates every transition and owns every state.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import socket
import traceback
from typing import Any, Iterable

import httpx

from . import __version__
from .agent import Agent
from .context import Context, Transition, TransitionError
from .effect import Absent, Applied, EffectContext, EffectDefinition, EffectError, definition_of
from .protocol import Workspace, canonical, get_object, operation, put_object

log = logging.getLogger("entelia.worker")
PROTOCOL = "3"
SDK = "entelia-python"


class WorkerError(RuntimeError):
    """The engine refused the worker (a protocol or registration problem)."""


def _json_result(value: Any) -> bytes:
    return canonical(value)


class Worker:
    def __init__(self, url: str, agents: Iterable[type[Agent]] = (), effects: Iterable[Any] = (), *,
                 token: str | None = None, steps: int = 4, invocations: int = 16, worker_id: str | None = None,
                 publish: bool = True, poll_wait: float = 20.0) -> None:  # fmt: skip
        self.url = url.rstrip("/")
        self.agents = {f"{a.name}@{a.version}": a for a in agents}
        self.effects: dict[str, EffectDefinition] = {}
        for e in effects:
            d = definition_of(e)
            self.effects[f"{d.name}@{d.version}"] = d
        self.token = token or os.environ.get("ENTELIA_TOKEN")
        self.steps = steps
        self.invocations = invocations
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.publish = publish
        self.poll_wait = poll_wait
        self.session: str | None = None
        self.heartbeat = 10.0
        self._instances: dict[str, Agent] = {}
        self._running: dict[str, dict[str, Any]] = {}  # key -> beat entry
        self._cancel: dict[str, EffectContext] = {}
        self._stopping = asyncio.Event()
        self._slots_steps = asyncio.Semaphore(steps)
        self._slots_inv = asyncio.Semaphore(invocations)
        self._tasks: set[asyncio.Task] = set()
        self._loops: list[asyncio.Task] = []
        self._beat: asyncio.Task | None = None
        self._give_up_at: float | None = None  # while stopping: when reports stop being retried
        self._reopening: asyncio.Lock | None = None
        self.http: httpx.AsyncClient | None = None

    # ---- transport -------------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token}"} if self.token else {}

    async def _post(self, path: str, body: dict[str, Any], *, retry: bool = True) -> tuple[int, dict[str, Any]]:
        """POST with retries on network errors and 5xx (the same body: the engine answers a repeat
        with its first answer)."""
        assert self.http is not None
        delay = 0.2
        loop = asyncio.get_running_loop()
        while True:
            try:
                r = await self.http.post(self.url + path, json=body, headers=self._headers(), timeout=self.poll_wait + 30)
                if r.status_code >= 500 and retry:
                    raise httpx.HTTPError(f"{r.status_code}: {r.text[:200]}")
                try:
                    answer = r.json() if r.content else {}
                except ValueError:  # not the engine (a proxy's page): an error with its text
                    answer = {"error": {"code": "http", "message": r.text[:300]}}
                return r.status_code, answer if isinstance(answer, dict) else {"items": answer}
            except httpx.HTTPError as e:
                if not retry or (self._give_up_at is not None and loop.time() > self._give_up_at):
                    raise
                log.warning("engine unreachable (%s); retrying in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10.0)

    async def _reopen(self, seen: str | None) -> None:
        """Open a new session once, however many loops found the old one gone."""
        if self._reopening is None:
            self._reopening = asyncio.Lock()
        async with self._reopening:
            if self.session != seen:  # another loop reopened it already
                return
            log.warning("the engine forgot session %s; opening a new one", seen)
            self.session = None
            while not self._stopping.is_set():
                try:
                    await self.start()
                    return
                except (WorkerError, httpx.HTTPError) as e:
                    log.error("cannot open a session: %s; retrying in 5s", e)
                    await asyncio.sleep(5)

    # ---- session -----------------------------------------------------------------------------
    async def start(self) -> None:
        if self.http is None:
            self.http = httpx.AsyncClient()
        publish = []
        serves = []
        if self.publish:
            publish += [a.definition() for a in self.agents.values()]
            publish += [e.definition() for e in self.effects.values()]
        for a in self.agents.values():
            serves.append({"kind": "agent", "name": a.name, "version": a.version, "digest": a.digest()})
        for e in self.effects.values():
            serves.append({"kind": "effect", "name": e.name, "version": e.version, "digest": e.digest()})
        body = {"protocol": [PROTOCOL], "worker_id": self.worker_id, "language": "python", "sdk": SDK, "sdk_version": __version__,
                "publish": publish, "serves": serves}  # fmt: skip
        if self.session:
            body["resume"] = self.session
        status, ans = await self._post("/v3/sessions", body)
        if status >= 400:
            raise WorkerError(f"the engine refused the worker: {ans.get('error', ans)}")
        if ans.get("refused"):
            raise WorkerError(f"the engine refused to let this worker serve: {ans['refused']}")
        self.session = ans["session"]
        self.heartbeat = float(ans.get("heartbeat") or 10.0)
        log.info("session %s: %d agents, %d effects", self.session, len(self.agents), len(self.effects))

    async def stop(self, grace: float = 30.0) -> None:
        """Stop taking tasks; let running ones finish (up to `grace`) while heartbeats keep their
        leases and reports are still retried; then close the session."""
        self._stopping.set()
        self._give_up_at = asyncio.get_running_loop().time() + grace
        for t in self._loops:
            t.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._loops = []
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=grace)
        if self._beat is not None:
            self._beat.cancel()
            await asyncio.gather(self._beat, return_exceptions=True)
            self._beat = None
        if self.session and self.http:
            try:
                await self.http.delete(f"{self.url}/v3/sessions/{self.session}", headers=self._headers(), timeout=5)
            except httpx.HTTPError:
                pass
            self.session = None
        if self.http:
            await self.http.aclose()
            self.http = None

    def serve(self) -> None:
        """Start the loops in the background (after `start()`); `stop()` ends them."""
        self._beat = asyncio.create_task(self._beat_loop())
        self._loops = []
        if self.agents:
            self._loops.append(asyncio.create_task(self._poll_loop("step", self._slots_steps, self.steps)))
        if self.effects:
            self._loops.append(asyncio.create_task(self._poll_loop("invoke", self._slots_inv, self.invocations)))

    async def run(self) -> None:
        """Serve until cancelled or `stop()`."""
        if self.session is None:
            await self.start()
        self.serve()
        try:
            await self._stopping.wait()
        finally:
            if self.http is not None:
                await self.stop()

    async def __aenter__(self) -> Worker:
        await self.start()
        self.serve()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    # ---- loops -------------------------------------------------------------------------------
    async def _beat_loop(self) -> None:
        # beats go on while stopping: running tasks keep their leases until they report
        while True:
            await asyncio.sleep(self.heartbeat)
            session = self.session
            try:
                status, ans = await self._post(f"/v3/sessions/{session}/beat", {"running": list(self._running.values())})
            except httpx.HTTPError as e:
                log.warning("heartbeat failed: %s", e)
                continue
            if status == 404:
                await self._reopen(session)
                continue
            for c in ans.get("cancel") or []:
                ctx = self._cancel.get(c.get("invocation", ""))
                if ctx is not None:
                    ctx._cancelled[0] = True
            for d in ans.get("drop") or []:
                # only the lease the engine dropped: a newer task under the same key is kept
                key = f"{d.get('run')}|{d.get('agent') or d.get('invocation')}"
                held = self._running.get(key)
                if held is not None and held.get("credential") == d.get("credential"):
                    self._running.pop(key, None)

    async def _poll_loop(self, kind: str, slots: asyncio.Semaphore, size: int) -> None:
        kinds = [kind] + (["reconcile"] if kind == "invoke" else [])
        while not self._stopping.is_set():
            await slots.acquire()
            free = 1
            while free < size and slots._value > 0:  # noqa: SLF001 - take every free slot at once
                await slots.acquire()
                free += 1
            session, tasks = self.session, []
            try:
                status, ans = await self._post(f"/v3/sessions/{session}/poll",
                                               {"operation": operation(), "wait": self.poll_wait, "max": free, "kinds": kinds})  # fmt: skip
                if status == 404:
                    await self._reopen(session)
                elif status >= 400:
                    log.error("poll refused (%s): %s", status, ans.get("error"))
                    await asyncio.sleep(5)
                else:
                    tasks = ans.get("tasks") or []
            except asyncio.CancelledError:
                for _ in range(free):
                    slots.release()
                raise
            except Exception:  # never let one poll end the loop
                log.exception("poll failed")
                await asyncio.sleep(1)
            for _ in range(free - len(tasks)):
                slots.release()
            for t in tasks:
                job = asyncio.create_task(self._handle(t, slots))
                self._tasks.add(job)
                job.add_done_callback(self._tasks.discard)

    async def _handle(self, t: dict[str, Any], slots: asyncio.Semaphore) -> None:
        try:
            if t["kind"] == "step":
                await self._step(t)
            elif t["kind"] == "invoke":
                await self._invoke(t)
            elif t["kind"] == "reconcile":
                await self._reconcile(t)
        except Exception:  # never let one task kill the worker
            log.exception("task %s failed", t.get("kind"))
        finally:
            slots.release()

    # ---- steps -------------------------------------------------------------------------------
    def _instance(self, key: str) -> Agent:
        if key not in self._instances:
            self._instances[key] = self.agents[key]()
        return self._instances[key]

    async def _values(self, task: dict[str, Any]) -> dict[str, Any]:
        """Fetch the snapshot's values stored by reference (before the handler runs: it does no I/O)."""
        out = {}
        for pid, p in (task.get("snapshot") or {}).get("promises", {}).items():
            v = p.get("value")
            if isinstance(v, dict) and v.get("read"):
                data = await asyncio.to_thread(get_object, v["read"])
                out[pid] = json.loads(data) if data else None
        return out

    async def _step(self, t: dict[str, Any]) -> None:
        key = f"{t['run']}|{t['agent']}"
        mine = {"run": t["run"], "agent": t["agent"], "ep": t["ep"], "credential": t["credential"]}
        self._running[key] = mine
        try:
            try:  # everything up to the outcome: any failure is the step's fault, reported
                defn = f"{t['definition']['name']}@{t['definition']['version']}"
                if defn not in self.agents:
                    raise TransitionError(f"this worker does not serve {defn}")
                agent = self._instance(defn)
                handler = type(agent)._states().get(t["state"])
                if handler is None:
                    raise TransitionError(f"{defn} has no state {t['state']}")
                ctx = Context(t, await self._values(t))
                if inspect.iscoroutinefunction(handler):
                    out = await handler(agent, ctx)
                else:  # a plain handler runs off the loop, so heartbeats go on
                    out = await asyncio.to_thread(handler, agent, ctx)
                if not isinstance(out, Transition):
                    raise TransitionError(f"state {t['state']} returned {out!r}: return ctx.go(...), ctx.emit(...), ... or ctx.pending()")
                outcome = out.body
                canonical(outcome)  # data the engine cannot read is the handler's fault, not a request error
            except Exception as e:  # the handler raised, or broke its declaration: a fault
                msg = f"{type(e).__name__}: {e}"
                if not isinstance(e, TransitionError):
                    msg += "\n" + "".join(traceback.format_exception(e)[-3:])
                outcome = {"kind": "fault", "message": msg[:4000]}
            if self._running.get(key) is not mine:  # dropped by the engine while running
                return
            body = {"agent": t["agent"], "step": t["step"], "ep": t["ep"], "credential": t["credential"], "outcome": outcome}
            status, ans = await self._post(f"/v3/runs/{t['run']}/complete", body)
            if status >= 400:
                log.warning("complete %s %s refused: %s", t["run"], t["agent"], ans.get("error"))
            elif ans.get("receipt") == "invalid":
                log.warning("the engine refused the transition of %s: %s", t["agent"], ans.get("reason"))
        finally:
            if self._running.get(key) is mine:
                self._running.pop(key, None)

    # ---- effects -----------------------------------------------------------------------------
    async def _invoke(self, t: dict[str, Any]) -> None:
        inv = t["invocation"]
        key = f"{t['run']}|{inv}"
        mine = {"run": t["run"], "invocation": inv, "ep": t["ep"], "credential": t["credential"]}
        self._running[key] = mine
        loop = asyncio.get_running_loop()
        progressing: set[asyncio.Task] = set()

        def progress(message: str, fraction: float | None = None) -> None:
            """Report progress (renews the lease); callable from the loop or from a thread."""
            body = {"invocation": inv, "credential": t["credential"], "message": message, "fraction": fraction}

            def send() -> None:
                task = loop.create_task(self._post(f"/v3/runs/{t['run']}/progress", body, retry=False))
                progressing.add(task)
                task.add_done_callback(progressing.discard)

            loop.call_soon_threadsafe(send)

        try:
            body: dict[str, Any] | None
            try:
                d = self.effects[f"{t['effect']}@{t['version']}"]
                ws = Workspace(t["workspace"]) if t.get("workspace") else None
                ctx = EffectContext(invocation=inv, effect=t["effect"], version=t["version"], key=t["key"], run=t["run"],
                                    attempt=t["ep"], args=t["args"], workspace=ws, progress=progress)  # fmt: skip
                self._cancel[inv] = ctx
                value = await self._call(d, ctx, t["args"])
            except Exception as e:
                err = e.to_json() if isinstance(e, EffectError) else {"class": "failed", "message": f"{type(e).__name__}: {e}"}
                body = {"invocation": inv, "ep": t["ep"], "credential": t["credential"], "outcome": "fail", "error": err}
            else:
                # the effect ran: its result must be stored before it is reported; if it cannot be,
                # nothing is reported (the lease expires, and the policy decides: retry or unknown),
                # never a failure for work that happened
                body = None
                for attempt in range(4):
                    try:
                        data = _json_result(value)
                        await asyncio.to_thread(put_object, t["result"]["grant"], data)
                        body = {"invocation": inv, "ep": t["ep"], "credential": t["credential"], "outcome": "ok",
                                "result": {"ref": t["result"]["ref"], "sha256": hashlib.sha256(data).hexdigest()}}  # fmt: skip
                        break
                    except (TypeError, ValueError) as e:  # not JSON: the effect's own failure
                        body = {"invocation": inv, "ep": t["ep"], "credential": t["credential"], "outcome": "fail",
                                "error": {"class": "failed", "message": f"the result is not JSON: {e}"}}  # fmt: skip
                        break
                    except Exception as e:
                        log.warning("cannot store the result of %s (%s); retrying", inv, e)
                        await asyncio.sleep(0.5 * 2**attempt)
            if body is None:
                log.error("the result of %s could not be stored; it is not reported", inv)
                return
            status, ans = await self._post(f"/v3/runs/{t['run']}/report", body)
            if status >= 400:
                log.warning("report %s refused: %s", inv, ans.get("error"))
        finally:
            if self._running.get(key) is mine:
                self._running.pop(key, None)
            self._cancel.pop(inv, None)

    async def _call(self, d: EffectDefinition, ctx: EffectContext, args: dict[str, Any]) -> Any:
        kwargs = dict(args)
        if d.context_parameter:
            kwargs[d.context_parameter] = ctx
        if inspect.iscoroutinefunction(d.fn):
            return await d.fn(**kwargs)
        return await asyncio.to_thread(d.fn, **kwargs)

    async def _reconcile(self, t: dict[str, Any]) -> None:
        d = self.effects[f"{t['effect']}@{t['version']}"]
        check = getattr(d.fn, "__entelia_reconcile__", None)
        if check is None:
            log.warning("%s has no reconcile hook", t["effect"])
            return
        ctx = EffectContext(invocation=t["invocation"], effect=t["effect"], version=t["version"], key=t["key"],
                            run=t["run"], attempt=t["ep"], args=t.get("args") or {})  # fmt: skip
        out = check(ctx)
        if inspect.isawaitable(out):
            out = await out
        if isinstance(out, Absent):
            answer: dict[str, Any] = {"absent": True}
        elif isinstance(out, Applied) and out.failed:
            answer = {"applied": {"outcome": "fail"}}
        elif isinstance(out, Applied):
            data = _json_result(out.result)
            await asyncio.to_thread(put_object, t["result"]["grant"], data)
            answer = {"applied": {"outcome": "ok", "result": {"ref": t["result"]["ref"], "sha256": hashlib.sha256(data).hexdigest()}}}
        else:
            raise TypeError(f"a reconcile hook returns Applied(...) or Absent(), not {out!r}")
        await self._post(f"/v3/runs/{t['run']}/reconciled", {"invocation": t["invocation"], "credential": t["credential"], "answer": answer})


__all__ = ["Worker", "WorkerError"]
