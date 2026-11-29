"""The management API (`/api`, protocol §13) from Python: start runs, watch them, answer
questions, operate the engine. `Client` is synchronous, `AsyncClient` the same API with `await`.

    client = Client("http://127.0.0.1:8080")
    run = client.start("demo:total", {"a": 1})
    row = client.wait(run)                       # until it ends or needs someone
    print(row["status"], row["result"])
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import quote

import httpx

#: Statuses a run does not leave.
ENDED = ("succeeded", "terminated")


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


def _answer(got: httpx.Response) -> Any:
    if got.status_code >= 400:
        try:
            message = got.json().get("error", got.text)
        except ValueError:
            message = got.text
        raise ApiError(got.status_code, message)
    if got.status_code == 204 or not got.content:
        return None
    if got.headers.get("content-type", "").startswith("application/json"):
        return got.json()
    return got.text


def _settled(row: dict[str, Any], stop_on: tuple[str, ...]) -> bool:
    if row.get("status") in ENDED:
        return True
    kinds = {r.get("kind") for r in (row.get("reasons") or [])}
    for child in row.get("tree") or []:
        kinds |= {r.get("kind") for r in (child.get("reasons") or [])}
    return bool(kinds & set(stop_on))


class _Api:
    """Each method returns what `_call` returns: a value (Client) or an awaitable (AsyncClient)."""

    def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        raise NotImplementedError

    # runs
    def start(self, agent: str, input: dict[str, Any] | None = None, *, run: str | None = None,
              version: str | None = None, workspace: str | None = None,
              allow: list[str] | None = None) -> Any:  # fmt: skip
        body: dict[str, Any] = {"agent": agent, "input": input or {}}
        for k, v in (
            ("run", run),
            ("version", version),
            ("workspace", workspace),
            ("allow", allow),
        ):
            if v is not None:
                body[k] = v
        return self._call("POST", "/api/runs", json=body)

    def run(self, run: str) -> Any:
        return self._call("GET", f"/api/runs/{quote(run, safe='')}")

    def runs(self) -> Any:
        return self._call("GET", "/api/runs")

    def agent_detail(self, run: str, agent: str) -> Any:
        return self._call("GET", f"/api/runs/{quote(run, safe='')}/agents/{agent}")

    def signal(
        self, run: str, signal: str, *, message: Any = None, agent: str | None = None
    ) -> Any:
        body: dict[str, Any] = {"signal": signal}
        if message is not None:
            body["message"] = message
        if agent:
            body["agent"] = agent
        return self._call("POST", f"/api/runs/{quote(run, safe='')}/signals", json=body)

    def history(self, run: str) -> Any:
        return self._call("GET", f"/api/runs/{quote(run, safe='')}/history")

    def events(self, run: str, since: int = 0) -> Any:
        return self._call(
            "GET",
            f"/api/runs/{quote(run, safe='')}/events",
            params={"since": since, "follow": "false"},
        )

    def invocations(self, run: str) -> Any:
        return self._call("GET", f"/api/runs/{quote(run, safe='')}/invocations")

    def invocation_result(self, invocation: str) -> Any:
        return self._call("GET", f"/api/invocations/{invocation}/result")

    def resolve(self, invocation: str, outcome: str, result: Any = None) -> Any:
        """Settle an invocation whose outcome is unknown: completed (with its result), failed, or
        replay (send it again)."""
        body: dict[str, Any] = {"outcome": outcome}
        if outcome == "completed":
            body["result"] = result
        return self._call("POST", f"/api/invocations/{invocation}/resolve", json=body)

    def artifacts(self, run: str) -> Any:
        return self._call("GET", "/api/artifacts", params={"run": run})

    # people
    def questions(self, run: str | None = None) -> Any:
        return self._call("GET", "/api/questions", params={"run": run} if run else None)

    def answer(self, question_id: str, answer: Any, by: str | None = None) -> Any:
        body: dict[str, Any] = {"answer": answer}
        if by:
            body["by"] = by
        return self._call("POST", f"/api/questions/{question_id}/answer", json=body)

    # registry
    def agents(self) -> Any:
        return self._call("GET", "/api/agents")

    def effects(self) -> Any:
        return self._call("GET", "/api/effects")

    def workers(self) -> Any:
        return self._call("GET", "/api/workers")

    def disconnect(self, worker: str) -> Any:
        return self._call("DELETE", f"/api/workers/{worker}")

    def check(self, agent: str, version: str | None = None) -> Any:
        body = {"agent": agent, **({"version": version} if version else {})}
        return self._call("POST", "/api/check", json=body)

    def lifecycle(self, kind: str, name: str, version: str, state: str) -> Any:
        return self._call(
            "POST", f"/api/definitions/{kind}/{name}/{version}/lifecycle", json={"state": state}
        )

    # workspaces
    def workspaces(self) -> Any:
        return self._call("GET", "/api/workspaces")

    def create_workspace(self, id: str | None = None) -> Any:
        return self._call("POST", "/api/workspaces", json={"id": id} if id else {})

    def files(self, workspace: str, prefix: str = "") -> Any:
        return self._call("GET", f"/api/workspaces/{workspace}/files", params={"prefix": prefix})

    def file(self, workspace: str, path: str) -> Any:
        return self._call("GET", f"/api/workspaces/{workspace}/file", params={"path": path})

    # operating
    def health(self) -> Any:
        return self._call("GET", "/api/health")

    def capabilities(self) -> Any:
        return self._call("GET", "/api/capabilities")

    def metrics(self) -> Any:
        return self._call("GET", "/api/metrics", params={"format": "json"})

    def maintenance(self, on: bool | None = None) -> Any:
        if on is None:
            return self._call("GET", "/api/maintenance")
        return self._call("POST", "/api/maintenance", json={"on": on})

    def tokens(self) -> Any:
        return self._call("GET", "/api/auth/tokens")

    def add_token(self, name: str, scopes: list[str] | None = None, *, worker: bool = False,
                  prefix: str | None = None, registers: list[str] | None = None) -> Any:  # fmt: skip
        body: dict[str, Any] = {"name": name, "scopes": scopes or [], "worker": worker}
        if prefix:
            body["prefix"] = prefix
        if registers is not None:
            body["registers"] = registers
        return self._call("POST", "/api/auth/tokens", json=body)

    def revoke_token(self, name: str) -> Any:
        return self._call("DELETE", f"/api/auth/tokens/{name}")


def _headers(token: str | None) -> dict[str, str]:
    token = token if token is not None else os.environ.get("ENTELIA_TOKEN") or None
    return {"authorization": f"Bearer {token}"} if token else {}


class Client(_Api):
    def __init__(
        self, url: str = "http://127.0.0.1:8080", token: str | None = None, timeout: float = 30
    ) -> None:
        self.url = url.rstrip("/")
        self.http = httpx.Client(base_url=self.url, headers=_headers(token), timeout=timeout)

    def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        return _answer(self.http.request(method, path, json=json, params=params))

    def wait(self, run: str | dict[str, Any], timeout: float = 300, *,
             stop_on: tuple[str, ...] = ("fault", "answer")) -> dict[str, Any]:  # fmt: skip
        """The run once it ends, or once it waits on a person or an operator (`stop_on`)."""
        run_id = run["run"] if isinstance(run, dict) else run
        deadline = time.monotonic() + timeout
        while True:
            row = self.run(run_id)
            if _settled(row, stop_on):
                return row
            if time.monotonic() > deadline:
                raise TimeoutError(f"{run_id} is still {row.get('view')}")
            time.sleep(0.1)

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class AsyncClient(_Api):
    def __init__(
        self, url: str = "http://127.0.0.1:8080", token: str | None = None, timeout: float = 30
    ) -> None:
        self.url = url.rstrip("/")
        self.http = httpx.AsyncClient(base_url=self.url, headers=_headers(token), timeout=timeout)

    async def _call(self, method: str, path: str, *, json: Any = None, params: Any = None) -> Any:
        return _answer(await self.http.request(method, path, json=json, params=params))

    async def wait(self, run: str | dict[str, Any], timeout: float = 300, *,
                   stop_on: tuple[str, ...] = ("fault", "answer")) -> dict[str, Any]:  # fmt: skip
        run_id = run["run"] if isinstance(run, dict) else run
        deadline = time.monotonic() + timeout
        while True:
            row = await self.run(run_id)
            if _settled(row, stop_on):
                return row
            if time.monotonic() > deadline:
                raise TimeoutError(f"{run_id} is still {row.get('view')}")
            await asyncio.sleep(0.1)

    async def close(self) -> None:
        await self.http.aclose()

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


__all__ = ["ENDED", "ApiError", "AsyncClient", "Client"]
