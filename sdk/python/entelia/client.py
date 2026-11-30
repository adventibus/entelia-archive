"""The management API (`/api`) from Python: publish definitions, start runs, watch them, answer
tasks, operate the engine. `Client` is synchronous; `AsyncClient` is the same API with `await`.

    client = Client("http://127.0.0.1:8080")
    run = client.start("research", {"queries": ["a", "b"]})["run"]
    row = client.wait(run)                      # until it ends or needs someone
    print(row["status"], row["result"])

Run statuses: `running`, `stopped`, `attention` (a fault, an unknown invocation or an open task),
and the ends `done`, `failed`, `ended` (terminated).
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import quote

import httpx

from .protocol import operation

#: Statuses a run does not leave.
ENDED = ("done", "failed", "ended")


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def _answer(got: httpx.Response) -> Any:
    if got.status_code >= 400:
        try:
            err = got.json().get("error", {})
            if not isinstance(err, dict):
                err = {"message": str(err)}
        except ValueError:
            err = {"message": got.text}
        raise ApiError(got.status_code, err.get("code", "error"), err.get("message", ""), err.get("details"))
    if got.status_code == 204 or not got.content:
        return None
    return got.json()


def _q(s: str) -> str:
    return quote(s, safe="")


class _Api:
    """Each method returns what `_call` returns: a value (Client) or an awaitable (AsyncClient)."""

    def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        raise NotImplementedError

    # the engine
    def health(self) -> Any:
        return self._call("GET", "/api/health")

    def capabilities(self) -> Any:
        return self._call("GET", "/api/capabilities")

    def workers(self) -> Any:
        return self._call("GET", "/api/workers")

    # definitions
    def publish(self, *definitions: dict[str, Any]) -> Any:
        return self._call("POST", "/api/definitions", json={"definitions": list(definitions)})

    def compile(self, definition: dict[str, Any]) -> Any:
        return self._call("POST", "/api/compile", json=definition)

    def agents(self) -> Any:
        return self._call("GET", "/api/agents")

    def effects(self) -> Any:
        return self._call("GET", "/api/effects")

    def definition(self, kind: str, name: str, version: str) -> Any:
        return self._call("GET", f"/api/definitions/{_q(kind)}/{_q(name)}/{_q(version)}")

    # runs
    def start(self, agent: str, input: dict[str, Any] | None = None, *, run: str | None = None,
              version: str | None = None, workspace: str | None = None,
              observe_unknown: bool | None = None) -> Any:  # fmt: skip
        """Start a run (idempotent by `run`). `observe_unknown=False` blocks an agent on a lost
        non-repeatable invocation until it is reconciled or decided (default: it observes `unknown`)."""
        body: dict[str, Any] = {"agent": agent, "input": input or {}}
        for k, v in (("run", run), ("version", version), ("workspace", workspace), ("observe_unknown", observe_unknown)):
            if v is not None:
                body[k] = v
        return self._call("POST", "/api/runs", json=body)

    def run(self, run: str) -> Any:
        return self._call("GET", f"/api/runs/{_q(run)}")

    def runs(self, *, status: str | None = None, agent: str | None = None, cursor: str | None = None) -> Any:
        params = {k: v for k, v in (("status", status), ("agent", agent), ("cursor", cursor)) if v is not None}
        return self._call("GET", "/api/runs", params=params)

    def promises(self, run: str, *, agent: str | None = None, label: str | None = None,
                 cursor: str | None = None, limit: int | None = None) -> Any:  # fmt: skip
        params = {k: v for k, v in (("agent", agent), ("label", label), ("cursor", cursor), ("limit", limit)) if v is not None}
        return self._call("GET", f"/api/runs/{_q(run)}/promises", params=params)

    def steps(self, run: str, cursor: int = 0, limit: int = 200) -> Any:
        return self._call("GET", f"/api/runs/{_q(run)}/steps", params={"cursor": cursor, "limit": limit})

    def signal(self, run: str, signal: str, *, agent: str | None = None, message: Any = None) -> Any:
        """STOP, CONT, TERM, KILL, or USR with a message (to the agent's inbox)."""
        body: dict[str, Any] = {"signal": signal, "operation": operation()}
        if agent:
            body["agent"] = agent
        if message is not None:
            body["message"] = message
        return self._call("POST", f"/api/runs/{_q(run)}/signals", json=body)

    def send(self, run: str, message: Any, *, agent: str | None = None) -> Any:
        """A message to an agent's inbox (USR)."""
        return self.signal(run, "USR", agent=agent, message=message)

    def decide(self, run: str, invocation: str, outcome: str, value: Any = None) -> Any:
        """Resolve an invocation whose outcome is unknown: `ok` (with its value) or `fail`."""
        body = {"invocation": invocation, "outcome": outcome, "operation": operation()}
        if value is not None:
            body["value"] = value
        return self._call("POST", f"/api/runs/{_q(run)}/decide", json=body)

    def answer(self, run: str, invocation: str, answer: Any) -> Any:
        """Answer a `human:ask` task."""
        return self._call("POST", f"/api/runs/{_q(run)}/answer",
                          json={"invocation": invocation, "answer": answer, "operation": operation()})  # fmt: skip

    def invocations(self, *, run: str | None = None, status: str | None = None) -> Any:
        params = {k: v for k, v in (("run", run), ("status", status)) if v is not None}
        return self._call("GET", "/api/invocations", params=params)

    def tasks(self) -> Any:
        return self._call("GET", "/api/tasks")

    def events(self, since: int = 0, *, run: str | None = None, wait: float = 0) -> Any:
        params: dict[str, Any] = {"since": since, "wait": wait}
        if run:
            params["run"] = run
        return self._call("GET", "/api/events", params=params)

    def object(self, ref: str) -> Any:
        return self._call("GET", "/api/objects", params={"ref": ref})


def _headers(token: str | None) -> dict[str, str]:
    token = token or os.environ.get("ENTELIA_TOKEN")
    return {"authorization": f"Bearer {token}"} if token else {}


def _settled(row: dict[str, Any], stop_on: tuple[str, ...]) -> bool:
    return row.get("status") in ENDED or row.get("status") in stop_on


class Client(_Api):
    def __init__(self, url: str = "http://127.0.0.1:8080", *, token: str | None = None, timeout: float = 30) -> None:
        self.http = httpx.Client(base_url=url.rstrip("/"), headers=_headers(token), timeout=timeout)

    def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        return _answer(self.http.request(method, path, json=json, params=params))

    def wait(self, run: str, timeout: float = 300, *, stop_on: tuple[str, ...] = ("attention",)) -> dict[str, Any]:
        """The run once it ends (or reaches a status in `stop_on`)."""
        deadline = time.monotonic() + timeout
        while True:
            row = self.run(run)
            if _settled(row, stop_on):
                return row
            if time.monotonic() > deadline:
                raise TimeoutError(f"{run} is still {row.get('status')}")
            time.sleep(0.1)

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class AsyncClient(_Api):
    def __init__(self, url: str = "http://127.0.0.1:8080", *, token: str | None = None, timeout: float = 30) -> None:
        self.http = httpx.AsyncClient(base_url=url.rstrip("/"), headers=_headers(token), timeout=timeout)

    async def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        return _answer(await self.http.request(method, path, json=json, params=params))

    async def wait(self, run: str, timeout: float = 300, *, stop_on: tuple[str, ...] = ("attention",)) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            row = await self.run(run)
            if _settled(row, stop_on):
                return row
            if time.monotonic() > deadline:
                raise TimeoutError(f"{run} is still {row.get('status')}")
            await asyncio.sleep(0.1)

    async def close(self) -> None:
        await self.http.aclose()

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


__all__ = ["ENDED", "ApiError", "AsyncClient", "Client"]
