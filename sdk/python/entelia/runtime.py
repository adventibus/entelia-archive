"""Running entelia on one machine.

`Runtime` is the shortest way to run agents: it starts an engine on a local folder (SQLite and
files), serves the given agents and effects from this process, and talks to the engine for you.

    async with Runtime(".entelia", agents=[Total, Add], effects=[add]) as rt:
        run = await rt.start("demo:total", {"a": 1})
        row = await rt.wait(run)

`RuntimeManager` runs a whole standalone deployment from a file: the engine and worker processes,
restarted when they exit, with an HTTP API the app uses to list, start, stop and restart them
(`GET /runtime/processes`, `POST /runtime/processes/{name}/{start|stop|restart}`,
`GET /runtime/processes/{name}/logs`).

    # runtime.yaml
    engine: {data_dir: .entelia, port: 8080}          # or {config: engine.yaml}, or {url: ...}
    api: {port: 8090}
    workers:
      - name: agents
        command: [python, -m, entelia, worker, --agents, mypkg.agents, --effects, mypkg.effects]
        replicas: 1

    entelia runtime --config runtime.yaml
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx
import yaml

from .agent import Agent
from .client import AsyncClient
from ._http import serve_http
from .engine import EngineProcess, find, free_port
from .worker import Worker


class Runtime:
    """An engine (started here, or reached at `url`) and a worker in this process."""

    def __init__(self, folder: str | os.PathLike = ".entelia", *, agents: Iterable[type[Agent]] = (),
                 effects: Iterable[Any] = (), url: str | None = None, token: str | None = None,
                 binary: str | None = None, port: int | None = None, steps: int = 4) -> None:  # fmt: skip
        self.folder = Path(folder)
        self.engine = None if url else EngineProcess(self.folder, port=port, binary=binary, token=token,
                                                     log=self.folder / "engine.log")  # fmt: skip
        self.url = url or self.engine.url  # type: ignore[union-attr]
        self.token = token
        self.worker = Worker(self.url, agents=agents, effects=effects, token=token, steps=steps, poll_wait=5)  # fmt: skip
        self.client = AsyncClient(self.url, token=token)

    @classmethod
    def local(cls, folder: str | os.PathLike = ".entelia", **kwargs: Any) -> Runtime:
        return cls(folder, **kwargs)

    async def __aenter__(self) -> Runtime:
        if self.engine:
            self.folder.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self.engine.start)
        try:
            await self.worker.start()
            self.worker.serve()
        except Exception:
            if self.engine:
                self.engine.stop()
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.worker.stop()
        await self.client.close()
        if self.engine:
            await asyncio.to_thread(self.engine.stop)

    async def start(self, agent: str, input: dict[str, Any] | None = None, **kwargs: Any) -> str:
        started = await self.client.start(agent, input, **kwargs)
        return started["run"]

    async def wait(self, run: str, timeout: float = 300, **kwargs: Any) -> dict[str, Any]:
        return await self.client.wait(run, timeout, **kwargs)

    async def result(self, run: str, timeout: float = 300) -> Any:
        """The run's result once it is done; an error if it failed, ended or needs attention."""
        row = await self.wait(run, timeout)
        if row["status"] != "done":
            raise RuntimeError(f"{run} is {row['status']}: {row.get('result')} {row.get('attention')}")
        return row["result"]

    async def tasks(self) -> list[dict[str, Any]]:
        return (await self.client.tasks())["items"]

    async def answer(self, run: str, invocation: str, answer: Any) -> None:
        await self.client.answer(run, invocation, answer)


# ---- the Runtime Manager ----------------------------------------------------------------------


class Process:
    """One supervised process."""

    def __init__(self, name: str, kind: str, command: list[str], env: dict[str, str], cwd: Path,
                 log_dir: Path, restart: bool = True, shown: list[str] | None = None) -> None:  # fmt: skip
        self.name = name
        self.kind = kind
        self.command = command
        #: the command as the configuration gave it (what the app shows), before the local
        #: interpreter and binary paths were filled in
        self.shown = shown or command
        self.env = env
        self.cwd = cwd
        self.restart = restart
        self.log = log_dir / f"{name}.log"
        self.popen: subprocess.Popen | None = None
        self.wanted = True
        self.restarts = 0
        self.started: float | None = None
        self.exit_code: int | None = None
        self.next_start = 0.0

    def start(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        out = self.log.open("ab")
        self.popen = subprocess.Popen(self.command, cwd=self.cwd, stdout=out, stderr=subprocess.STDOUT,
                                      env={**os.environ, **self.env})  # fmt: skip
        out.close()
        self.started = time.time()
        self.exit_code = None
        self.wanted = True

    def stop(self, timeout: float = 10) -> None:
        self.wanted = False
        if self.popen and self.popen.poll() is None:
            self.popen.terminate()
            try:
                self.popen.wait(timeout)
            except subprocess.TimeoutExpired:
                self.popen.kill()
                self.popen.wait(timeout)
        if self.popen:
            self.exit_code = self.popen.returncode

    @property
    def status(self) -> str:
        if self.popen is None:
            return "stopped"
        if self.popen.poll() is None:
            return "running"
        return "stopped" if not self.wanted else "exited"

    def row(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "status": self.status,
                "pid": self.popen.pid if self.popen and self.popen.poll() is None else None,
                "restarts": self.restarts, "started": self.started,
                "exit_code": self.popen.poll() if self.popen else None,
                "command": shlex.join(self.shown)}  # fmt: skip

    def logs(self, lines: int = 200) -> list[str]:
        try:
            with self.log.open("rb") as f:
                return [x.decode(errors="replace") for x in collections.deque(f, lines)]
        except OSError:
            return []


class RuntimeManager:
    def __init__(self, config: dict[str, Any], base: Path) -> None:
        self.config = config
        self.base = base
        self.log_dir = base / config.get("logs", ".entelia/logs")
        engine = config.get("engine") or {}
        self.processes: dict[str, Process] = {}
        self.engine_url: str = engine.get("url") or ""
        if not self.engine_url:
            port = int(engine.get("port") or 8080)
            self.engine_url = f"http://127.0.0.1:{port}"
            binary = engine.get("binary")
            if binary and not Path(binary).is_absolute():
                binary = str(base / binary)
            args = ["serve", "--port", str(port)]
            if engine.get("config"):
                args += [
                    "--config",
                    str(engine["config"]),
                ]  # relative to `base`, the process's folder
            else:
                args += ["--data-dir", str(engine.get("data_dir", ".entelia"))]
            self.processes["engine"] = Process("engine", "engine", [str(find(binary)), *args], {}, base,
                                               self.log_dir, shown=[engine.get("binary") or "entelia-engine", *args])  # fmt: skip
        for spec in config.get("workers") or []:
            command = spec["command"]
            command = shlex.split(command) if isinstance(command, str) else list(command)
            shown = list(command)
            if command and command[0] in ("python", "python3"):
                command[0] = sys.executable
            env = {
                "ENTELIA_URL": self.engine_url,
                **{k: str(v) for k, v in (spec.get("env") or {}).items()},
            }
            for n in range(int(spec.get("replicas", 1))):
                name = (
                    spec["name"] if int(spec.get("replicas", 1)) == 1 else f"{spec['name']}-{n + 1}"
                )
                self.processes[name] = Process(
                    name, "worker", command, env, base, self.log_dir, shown=shown
                )
        api = config.get("api") or {}
        self.api_host = api.get("host", "127.0.0.1")
        self.api_port = int(api.get("port") or 0) or free_port()
        self.api_url = f"http://{self.api_host}:{self.api_port}"
        self._server: asyncio.Server | None = None
        self._stop = asyncio.Event()

    @classmethod
    def from_file(cls, path: str | os.PathLike) -> RuntimeManager:
        path = Path(path)
        return cls(yaml.safe_load(path.read_text()) or {}, path.parent.resolve())

    async def _api(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        parts = [p for p in path.split("?")[0].split("/") if p]
        if parts[:2] != ["runtime", "processes"]:
            return 404, {"error": f"no route {path}"}
        if method == "GET" and len(parts) == 2:
            return 200, [p.row() for p in self.processes.values()]
        if len(parts) < 3 or parts[2] not in self.processes:
            return 404, {"error": "no such process"}
        process = self.processes[parts[2]]
        action = parts[3] if len(parts) > 3 else ""
        if method == "GET" and action == "":
            return 200, process.row()
        if method == "GET" and action == "logs":
            return 200, {"name": process.name, "lines": process.logs()}
        if method == "POST" and action in ("start", "stop", "restart"):
            if action in ("stop", "restart"):
                await asyncio.to_thread(process.stop)
            if action in ("start", "restart"):
                await asyncio.to_thread(process.start)
            return 200, process.row()
        return 404, {"error": f"no route {method} {path}"}

    async def _supervise(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            for p in self.processes.values():
                exited = p.wanted and p.popen is not None and p.popen.poll() is not None
                if exited and p.restart and now >= p.next_start:
                    p.restarts += 1
                    p.next_start = now + min(30.0, 0.5 * 2 ** min(p.restarts, 6))
                    await asyncio.to_thread(p.start)
            await asyncio.sleep(0.5)

    async def _attach(self) -> None:
        async with httpx.AsyncClient(timeout=5) as http:
            token = os.environ.get("ENTELIA_TOKEN")
            headers = {"authorization": f"Bearer {token}"} if token else {}
            while not self._stop.is_set():
                with contextlib.suppress(httpx.HTTPError):
                    await http.post(
                        f"{self.engine_url}/api/runtime",
                        json={"url": self.api_url},
                        headers=headers,
                    )
                await asyncio.sleep(10)

    async def start(self) -> None:
        self._server = await serve_http(self._api, self.api_host, self.api_port)
        engine = self.processes.get("engine")
        if engine:
            await asyncio.to_thread(engine.start)
            deadline = time.monotonic() + 30
            async with httpx.AsyncClient(timeout=1) as http:
                while True:
                    with contextlib.suppress(httpx.HTTPError):
                        if (await http.get(f"{self.engine_url}/api/health")).status_code < 500:
                            break
                    if time.monotonic() > deadline or engine.popen.poll() is not None:  # type: ignore[union-attr]
                        raise RuntimeError(f"the engine did not start: {''.join(engine.logs(20))}")
                    await asyncio.sleep(0.1)
        for p in self.processes.values():
            if p.kind == "worker":
                await asyncio.to_thread(p.start)
        self._tasks = [asyncio.create_task(self._supervise()), asyncio.create_task(self._attach())]

    async def stop(self) -> None:
        self._stop.set()
        for task in getattr(self, "_tasks", []):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for p in [p for p in self.processes.values() if p.kind == "worker"]:
            await asyncio.to_thread(p.stop)
        if "engine" in self.processes:
            await asyncio.to_thread(self.processes["engine"].stop)
        if self._server:
            self._server.close()

    async def run(self) -> None:
        await self.start()
        print(
            f"entelia runtime: engine {self.engine_url}, processes API {self.api_url}", flush=True
        )
        try:
            await self._stop.wait()
        finally:
            await self.stop()


__all__ = ["Process", "Runtime", "RuntimeManager"]
