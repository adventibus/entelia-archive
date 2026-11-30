"""What a running state sees: its task, and the calls it makes through the engine.

Every call goes through the engine first (an invocation intent): the engine decides whether the
effect runs, on which worker, and with which grants, and journals it. The worker then sends the
call straight to the effect worker (the data plane) and confirms the engine committed the result
before the state sees it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from . import dataplane
from .effect import EffectBlocked, EffectError
from .protocol import CREDENTIAL, canonical, digest, get_object, operation, put_object

if TYPE_CHECKING:
    from .worker import Worker


_AGAIN = object()  # the invocation was not sent and no other worker is reachable now


@dataclass
class Artifact:
    """A published artifact: its bytes and where they came from."""

    kind: str
    data: bytes
    agent: str
    ref: str
    sha256: str
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def payload(self) -> Any:
        """The artifact as JSON (what `ctx.publish` of a JSON value stored)."""
        return json.loads(self.data)


class Context:
    """The context of one attempt of one state."""

    def __init__(self, worker: Worker, task: dict[str, Any]) -> None:
        self._worker = worker
        self._http: httpx.AsyncClient = worker.http
        self.task = task
        self.input: dict[str, Any] = task.get("input") or {}
        self.state: str = task["state"]
        self.step: int = task.get("step", 0)
        self.run_id: str = task["run_id"]
        self.agent_id: str = task["agent_id"]
        self.name: str | None = task.get("name")
        self.woke: dict[str, Any] | None = task.get("wake") or None
        self.effects: dict[str, str] = task.get("effects") or {}
        #: description, input schema and policy of each effect (to offer them as model tools)
        self.specs: dict[str, dict[str, Any]] = task.get("specs") or {}
        self.workspace: dict[str, Any] | None = task.get("workspace")
        self._mailbox: list[Any] = list(task.get("mailbox") or [])
        self.signals_seen = 0
        self.signals: list[tuple[str, Any]] = []
        self.notes: dict[str, Any] = {}
        self._counts: dict[str, int] = {}

    # ---- the attempt's own routes ---------------------------------------------------------
    @property
    def _base(self) -> str:
        return f"/v2/attempts/{self.task['attempt_id']}"

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        got = await self._http.post(
            f"{self._base}/{path}",
            json=body,
            headers={CREDENTIAL: self.task["credential"]},
        )
        if got.status_code >= 400:
            raise EffectError(f"{path}: {got.text}", "refused")
        return got.json() if got.content else {}

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        got = await self._http.get(
            f"{self._base}/{path}", params=params, headers={CREDENTIAL: self.task["credential"]}
        )
        if got.status_code == 404:
            raise LookupError(got.json().get("error", got.text) if got.content else path)
        got.raise_for_status()
        return got.json()

    # ---- messages, signals, notes ---------------------------------------------------------
    @property
    def mailbox(self) -> list[Any]:
        """Messages sent to this agent; reading them marks them seen when the step commits."""
        self.signals_seen = len(self._mailbox)
        return list(self._mailbox)

    def signal(self, agent_id: str, signal: str | Any, message: Any = None) -> None:
        """Send a signal at commit: STOP, CONT, TERM, KILL, or a message (`USR`)."""
        if signal == "USR" or message is not None:
            self.signals.append((agent_id, ["USR", message]))
        else:
            self.signals.append((agent_id, signal))

    def note(self, key: str, value: Any) -> None:
        self.notes[key] = value

    # ---- effects --------------------------------------------------------------------------
    async def effect(self, name: str, /, *, key: str | None = None, call: str | None = None,
                     **arguments: Any) -> Any:  # fmt: skip
        """Call an effect this agent requires. `key` names the request across steps (for
        `deduplicated` and `non_repeatable` effects that must survive retries); `call` names it
        within the state; by default the n-th call of an effect in a state is its own request."""
        body: dict[str, Any] = {"effect": name, "digest": digest(arguments)}
        if key:
            body["key"] = key
        else:
            if call is None:
                self._counts[name] = self._counts.get(name, 0) + 1
                call = f"{name}#{self._counts[name]}"
            body["call_name"] = call
        give_up = time.monotonic() + self._worker.unavailable_wait
        asked = 0
        while True:
            decision = await self._post("invocations", {**body, "operation": operation()})
            kind = decision.get("decision")
            if kind == "recorded":
                return await self._result(decision["read"])
            if kind == "invoke":
                try:
                    sent = await self._send(decision, arguments)
                except EffectError as exc:
                    if exc.kind == "indeterminate" and asked < 2:
                        asked += 1  # ask again: the journal decides by policy (resend or block)
                        continue
                    raise
                if sent is not _AGAIN:
                    return sent
                if time.monotonic() < give_up:
                    await asyncio.sleep(0.25)
                    continue
                raise EffectError(f"no reachable worker serves {name}", "unavailable")
            if kind == "pending":
                try:
                    return await self._settled(decision["invocation_id"])
                except EffectError as exc:
                    if exc.kind == "indeterminate" and asked < 2:
                        asked += 1
                        continue
                    raise
            if kind == "blocked":
                raise EffectBlocked(decision.get("reason", f"{name} is blocked"))
            if kind == "unavailable" and time.monotonic() < give_up:
                await asyncio.sleep(0.25)
                continue
            raise EffectError(decision.get("reason", f"{name}: {kind}"), kind or "refused")

    call = effect

    async def _result(self, grant: dict[str, Any]) -> Any:
        data = await asyncio.to_thread(get_object, grant)
        return json.loads(data)["result"]

    async def _send(self, decision: dict[str, Any], arguments: dict[str, Any]) -> Any:
        for _ in range(8):
            inv = decision["invocation_id"]
            timeout = max(1.0, decision.get("expires", time.time() + 60) - time.time())
            try:
                answer = await dataplane.invoke(
                    decision["connectivity"],
                    {"token": decision["token"], "arguments": arguments},
                    timeout,
                )
            except dataplane.Unreachable:
                # Nothing was sent: the engine authorizes another live worker, if any.
                decision = await self._post(f"invocations/{inv}/unreachable", {})
                if decision.get("decision") != "invoke":
                    return _AGAIN  # no other worker now: ask again until one comes back
                continue
            except httpx.HTTPError:
                return await self._settled(inv)  # it may have been received
            return await self._settled(inv, answer)
        raise EffectError("no effect worker could be reached", "unavailable")

    async def _settled(self, inv: str, answer: httpx.Response | None = None) -> Any:
        """The committed outcome of an invocation: the engine's journal, not the worker's word."""
        while True:
            got = await self._http.get(f"/v2/invocations/{inv}")
            got.raise_for_status()
            status = got.json()
            if status["status"] == "completed":
                if answer is not None and answer.status_code == 200:
                    body = answer.json()
                    if body.get("sha256") == status.get("sha256"):
                        return body["result"]
                return await self._result(status["read"])
            if status["status"] == "failed":
                error = status.get("error") or {}
                raise EffectError(
                    error.get("message", "the effect failed"),
                    error.get("class", "failed"),
                    error.get("details"),
                )
            if status["status"] == "indeterminate":
                raise EffectError(f"invocation {inv} has an unknown outcome", "indeterminate")
            if answer is not None and answer.status_code in (400, 403, 404):
                error = (answer.json() or {}).get("error") or {}
                raise EffectError(error.get("message", answer.text), error.get("class", "refused"))
            await asyncio.sleep(0.1)

    # ---- artifacts and children -----------------------------------------------------------
    async def publish(self, kind: str, payload: Any, summary: dict[str, Any] | None = None) -> str:
        """Publish an artifact (JSON, or bytes) at commit; returns its reference."""
        data = payload if isinstance(payload, bytes) else canonical(payload)
        sha = hashlib.sha256(data).hexdigest()
        where = await self._post(
            "artifacts", {"operation": operation(), "kind": kind, "sha256": sha}
        )
        await asyncio.to_thread(put_object, where["write"], data)
        await self._post(
            "artifacts",
            {"operation": operation(), "kind": kind, "ref": where["ref"], "sha256": sha,
             "summary": summary or {}},
        )  # fmt: skip
        return where["ref"]

    async def read(self, kind: str, by: str | None = None) -> Artifact:
        """An artifact published in this run (by a child's name or agent id when several)."""
        found = await self._get(f"artifacts/{kind}", {"by": by} if by else None)
        data = await asyncio.to_thread(get_object, found["read"])
        return Artifact(kind, data, found["agent"], found["ref"], found.get("sha256") or "",
                        found.get("summary") or {})  # fmt: skip

    async def children(self) -> list[dict[str, Any]]:
        """This agent's children: name, id, status, view, result."""
        return await self._get("children")


__all__ = ["Artifact", "Context"]
