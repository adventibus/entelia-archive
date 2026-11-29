"""Protocol 2 with no SDK: an engine process, and agent and effect workers written against the raw
HTTP protocol (docs/protocol.md). The conformance tests use these to check the engine alone."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]


def engine_binary(build: str = "standalone") -> Path | None:
    """The newest engine binary of a build: `standalone` (the default features, `target/`) or
    `server` (`--features server --target-dir target/server`); `ENTELIA_ENGINE_BIN` and
    `ENTELIA_ENGINE_SERVER_BIN` name them instead."""
    given = os.environ.get(
        "ENTELIA_ENGINE_SERVER_BIN" if build == "server" else "ENTELIA_ENGINE_BIN"
    )
    if given:
        return Path(given)
    base = ROOT / "target" / "server" if build == "server" else ROOT / "target"
    built = [p for p in (base / k / "entelia-engine" for k in ("release", "debug")) if p.is_file()]
    return max(built, key=lambda p: p.stat().st_mtime) if built else None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def until(check, timeout: float = 20, every: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = check()
        except httpx.HTTPError:
            found = None
        if found:
            return found
        if time.monotonic() > deadline:
            raise TimeoutError("the condition was not reached")
        time.sleep(every)


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(arguments: dict) -> str:
    return hashlib.sha256(canonical(arguments)).hexdigest()


def op() -> str:
    return uuid.uuid4().hex


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify(key: str, token: str) -> dict:
    body, signature = token.split(".", 1)
    expected = hmac.new(key.encode(), body.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, unb64(signature)):
        raise PermissionError("bad signature")
    claims = json.loads(unb64(body))
    if claims["exp"] < time.time():
        raise PermissionError("expired")
    return claims


def put_object(grant: dict, data: bytes) -> None:
    """Write a granted object: a local path, or a presigned S3 URL."""
    if grant["method"] == "path":
        target = Path(grant["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    elif grant["method"] == "s3-presigned":
        httpx.put(grant["url"], content=data, timeout=30).raise_for_status()
    else:
        raise ValueError(f"unknown grant method {grant['method']}")


def get_object(grant: dict) -> bytes:
    if grant["method"] == "path":
        return Path(grant["path"]).read_bytes()
    if grant["method"] == "s3-presigned":
        got = httpx.get(grant["url"], timeout=30)
        got.raise_for_status()
        return got.content
    raise ValueError(f"unknown grant method {grant['method']}")


def write_in_workspace(grant: dict, name: str, data: bytes) -> None:
    """Write a file under a granted workspace prefix (the test SeaweedFS takes unsigned writes)."""
    if grant["method"] == "path":
        (Path(grant["path"]) / name).write_bytes(data)
    elif grant["method"] == "s3-credentials":
        httpx.put(
            f"{grant['endpoint']}/{grant['bucket']}/{grant['prefix']}{name}",
            content=data,
            timeout=30,
        ).raise_for_status()
    else:
        raise ValueError(f"unknown grant method {grant['method']}")


class Engine:
    def __init__(
        self,
        data: Path,
        config: dict | None = None,
        token: str | None = None,
        binary: Path | None = None,
    ) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data = data
        args = [str(binary or engine_binary()), "serve", "--port", str(self.port)]
        if config is not None:
            path = data / "engine.yaml"
            data.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(config))
            args += ["--config", str(path)]
        else:
            args += ["--data-dir", str(data)]
        if token:
            args += ["--token", token]
        env = {**os.environ, "ENTELIA_HEARTBEAT": "0.5"}
        env.pop("ENTELIA_TOKEN", None)
        self.process = subprocess.Popen(
            args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        self.headers = {"authorization": f"Bearer {token}"} if token else {}

        def up():
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"the engine exited: {self.process.stdout.read().decode()[-2000:]}"
                )
            return httpx.get(f"{self.url}/api/health", timeout=1).is_success

        until(up, timeout=60)
        self.http = httpx.Client(base_url=self.url, headers=self.headers, timeout=30)

    def stop(self) -> None:
        self.http.close()
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(10)


def agent_def(name="demo", version="1.0.0", states=("start",), requires=None, **extra) -> dict:
    return {
        "kind": "agent",
        "name": name,
        "version": version,
        "digest": f"sha256:{name}{version}",
        "states": list(states),
        "start": states[0],
        "requires": requires or {},
        **extra,
    }


def effect_def(
    name="demo:add", version="1.0.0", policy="read_only", workspace="none", **extra
) -> dict:
    return {
        "kind": "effect",
        "name": name,
        "version": version,
        "digest": f"sha256:{name}{version}",
        "input_schema": {"type": "object"},
        "policy": {"kind": policy, "timeout": 5},
        "workspace": workspace,
        **extra,
    }


class EffectServer:
    """An effect worker: a session that serves effects, and a data-plane HTTP server that checks
    tokens, does the work, writes the result object, reports, then answers the agent."""

    def __init__(
        self, engine: Engine, effects: dict[str, Any], defs: list[dict], report: bool = True
    ):
        self.engine = engine
        self.effects = effects
        self.report = report
        self.calls: list[dict] = []
        self.port = free_port()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                status, answer = server.invoke(body)
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        hello = engine.http.post(
            "/v2/sessions",
            json={
                "worker_id": f"effects-{self.port}",
                "language": "python",
                "sdk": "raw",
                "protocol": ["2"],
                "agents": [],
                "effects": defs,
                "connectivity": {"kind": "http", "url": f"http://127.0.0.1:{self.port}"},
            },
        )
        hello.raise_for_status()
        self.hello = hello.json()
        self.session = self.hello["session_id"]
        self.key = self.hello["invocation_key"]
        self._stop = threading.Event()
        threading.Thread(target=self._beat, daemon=True).start()

    def _beat(self):
        while not self._stop.wait(0.2):
            with contextlib.suppress(httpx.HTTPError, RuntimeError):
                self.engine.http.post(f"/v2/sessions/{self.session}/beat")

    def invoke(self, body: dict) -> tuple[int, dict]:
        try:
            claims = verify(self.key, body["token"])
        except PermissionError as exc:
            return 403, {"error": str(exc)}
        if claims["digest"] != digest(body["arguments"]):
            return 403, {"error": "the arguments are not the ones authorized"}
        self.calls.append({"claims": claims, "arguments": body["arguments"]})
        result = self.effects[claims["effect"]](body["arguments"], claims)
        text = json.dumps({"result": result}).encode()
        put_object(claims["result"], text)
        sha = hashlib.sha256(text).hexdigest()
        reference = f"results/{claims['run']}/{claims['inv']}.json"
        if self.report:
            reported = self.engine.http.post(
                f"/v2/invocations/{claims['inv']}/report",
                headers={"x-entelia-session": self.session},
                json={
                    "operation": op(),
                    "outcome": "completed",
                    "result_ref": reference,
                    "sha256": sha,
                },
            )
            if reported.status_code != 200:
                return 500, {"error": reported.text}
        return 200, {"result": result, "result_ref": reference, "sha256": sha}

    def stop(self):
        self._stop.set()
        self.httpd.shutdown()
        with contextlib.suppress(httpx.HTTPError):
            self.engine.http.delete(f"/v2/sessions/{self.session}")


class AgentWorker:
    """An agent worker session: take a task, run a state function, complete it."""

    def __init__(self, engine: Engine, defs: list[dict]):
        self.engine = engine
        hello = engine.http.post(
            "/v2/sessions",
            json={
                "worker_id": "agents",
                "language": "python",
                "sdk": "raw",
                "protocol": ["2"],
                "agents": defs,
                "effects": [],
            },
        )
        hello.raise_for_status()
        self.hello = hello.json()
        self.session = self.hello["session_id"]

    def beat(self):
        self.engine.http.post(f"/v2/sessions/{self.session}/beat")

    def task(self, wait: float = 5) -> dict | None:
        got = self.engine.http.post(
            f"/v2/sessions/{self.session}/poll", json={"operation": op(), "wait": wait}
        )
        return got.json() if got.status_code == 200 else None

    def attempt(
        self, task: dict, what: str, body: dict | None = None, method: str = "POST"
    ) -> httpx.Response:
        headers = {"x-entelia-credential": task["credential"]}
        url = f"/v2/attempts/{task['attempt_id']}/{what}"
        if method == "GET":
            return self.engine.http.get(url, headers=headers)
        return self.engine.http.post(url, headers=headers, json=body or {})

    def intent(self, task: dict, effect: str, arguments: dict, **extra) -> dict:
        got = self.attempt(
            task,
            "invocations",
            {"operation": op(), "effect": effect, "digest": digest(arguments), **extra},
        )
        got.raise_for_status()
        return got.json()

    def call(self, task: dict, effect: str, arguments: dict, **extra) -> Any:
        """The SDK's job, by hand: intent, data plane, confirm the commit."""
        decision = self.intent(task, effect, arguments, **extra)
        if decision["decision"] == "recorded":
            return json.loads(get_object(decision["read"]))["result"]
        assert decision["decision"] == "invoke", decision
        answer = httpx.post(
            decision["connectivity"]["url"] + "/invoke",
            json={"token": decision["token"], "arguments": arguments},
            timeout=30,
        )
        answer.raise_for_status()
        final = answer.json()
        status = self.engine.http.get(f"/v2/invocations/{decision['invocation_id']}").json()
        assert status["status"] == "completed" and status["sha256"] == final["sha256"], status
        return final["result"]

    def complete(
        self, task: dict, outcome: dict, data: dict | None = None, **extra
    ) -> httpx.Response:
        return self.attempt(
            task,
            "complete",
            {"operation": op(), "data": data or task["data"], "outcome": outcome, **extra},
        )
