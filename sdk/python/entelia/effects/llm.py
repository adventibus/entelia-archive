"""`llm:generate`: one chat completion from an OpenAI-compatible endpoint, as an effect.

    entelia worker --effects entelia.effects.llm

The endpoint is read at each call from the environment, so one worker serves whatever it is
deployed with:

    ENTELIA_LLM_BASE_URL   default https://openrouter.ai/api/v1
    ENTELIA_LLM_MODEL      default model (a call may name another)
    ENTELIA_LLM_API_KEY    or OPENROUTER_API_KEY / OPENROUTER_KEY / OPENAI_API_KEY

The key is never logged, stored or returned. OpenRouter requests ask for providers that keep no
prompt and collect nothing (`provider: {zdr: true, data_collection: deny}`).

The policy is `idempotent`: a reply, once committed, is reused when the step runs again; only a
turn that never committed asks the model again. The result:

    {"content": str | None, "tool_calls": [{"id", "name", "arguments"}], "finish_reason",
     "usage": {...}, "model": str}

`FakeModel` is an OpenAI-compatible server for tests that answers from a script.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Callable
from typing import Any

import httpx

from ..dataplane import serve_http
from ..effect import EffectError, effect

OPENROUTER = "https://openrouter.ai/api/v1"
KEY_ENVS = ("ENTELIA_LLM_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER_KEY", "OPENAI_API_KEY")
DEFAULT_MODEL = "openai/gpt-oss-20b"
PRIVACY = {"provider": {"zdr": True, "data_collection": "deny"}}
CONTEXT_OVERFLOW = ("context length", "context_length", "maximum context", "context window",
                    "too many tokens", "prompt is too long", "reduce the length")  # fmt: skip


def _endpoint() -> tuple[str, str | None, str]:
    base = os.environ.get("ENTELIA_LLM_BASE_URL", OPENROUTER).rstrip("/")
    key = next((os.environ[e] for e in KEY_ENVS if os.environ.get(e)), None)
    return base, key, os.environ.get("ENTELIA_LLM_MODEL", DEFAULT_MODEL)


def _failure(status: int, text: str) -> EffectError:
    lowered = text.lower()
    if status == 400 and any(p in lowered for p in CONTEXT_OVERFLOW):
        return EffectError(
            f"over the context window: {text[:300]}", "invalid", {"code": "context_overflow"}
        )
    if status in (401, 403):
        return EffectError(f"the endpoint refused the key ({status})", "refused")
    if status == 429 or status >= 500:
        return EffectError(f"the endpoint is unavailable ({status}): {text[:300]}", "unavailable")
    return EffectError(f"the endpoint answered {status}: {text[:300]}", "invalid")


def tool_name(effect_name: str) -> str:
    """An effect name as a model tool name (`[a-zA-Z0-9_-]`): `math:add` -> `math__add`."""
    return effect_name.replace(":", "__").replace(".", "_")


@effect("llm:generate", policy="idempotent", version="1.0.0", timeout=300)
async def generate(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                   model: str | None = None, temperature: float | None = None,
                   max_tokens: int | None = None, response_format: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
    """One chat completion: the model's reply to the messages, with the tools it may call."""
    base, key, default = _endpoint()
    body: dict[str, Any] = {"model": model or default, "messages": messages}
    for k, v in (("tools", tools), ("temperature", temperature), ("max_tokens", max_tokens),
                 ("response_format", response_format)):  # fmt: skip
        if v:
            body[k] = v
    if base.startswith(OPENROUTER):
        body.update(PRIVACY)
    headers = {"content-type": "application/json"}
    if key:
        headers["authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(timeout=280) as client:
            got = await client.post(f"{base}/chat/completions", json=body, headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise EffectError(f"cannot reach the model endpoint: {exc}", "unavailable") from exc
    except httpx.HTTPError as exc:
        raise EffectError(f"the model request broke off: {exc}", "indeterminate") from exc
    if got.status_code >= 400:
        raise _failure(got.status_code, got.text)
    answer = got.json()
    if answer.get("error"):
        raise _failure(int(answer["error"].get("code") or 502), json.dumps(answer["error"]))
    choice = (answer.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        raw = function.get("arguments") or "{}"
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            arguments = {"_unparsed": raw}
        calls.append(
            {"id": call.get("id") or "", "name": function.get("name", ""), "arguments": arguments}
        )
    return {
        "content": message.get("content"),
        "tool_calls": calls,
        "finish_reason": choice.get("finish_reason"),
        "usage": answer.get("usage") or {},
        "model": answer.get("model") or body["model"],
    }


Reply = dict[str, Any]


class FakeModel:
    """An OpenAI-compatible chat endpoint for tests. `script` is a list of replies, taken in
    order, or a function of (messages, tools) -> reply. A reply is {"content": ...} or
    {"tool_calls": [{"name": ..., "arguments": {...}}]}.

        with FakeModel([{"tool_calls": [...]}, {"content": "done"}]) as model:
            os.environ["ENTELIA_LLM_BASE_URL"] = model.url
    """

    def __init__(self, script: list[Reply] | Callable[[list[dict], list[dict]], Reply]) -> None:
        self.script = script
        self.requests: list[dict[str, Any]] = []
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self.url = ""

    async def _handle(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        if not path.endswith("/chat/completions"):
            return 404, {"error": {"message": f"no route {path}"}}
        self.requests.append(body)
        if callable(self.script):
            reply = self.script(body.get("messages") or [], body.get("tools") or [])
        elif self.script:
            reply = self.script.pop(0)
        else:
            return 500, {"error": {"message": "the script is over"}}
        calls = [
            {"id": c.get("id") or f"call_{len(self.requests)}_{n}", "type": "function",
             "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}}
            for n, c in enumerate(reply.get("tool_calls") or [])
        ]  # fmt: skip
        message: dict[str, Any] = {"role": "assistant", "content": reply.get("content")}
        if calls:
            message["tool_calls"] = calls
        return 200, {
            "id": f"fake-{len(self.requests)}",
            "model": body.get("model", "fake"),
            "choices": [
                {"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    def __enter__(self) -> FakeModel:
        self._thread.start()
        self._server = asyncio.run_coroutine_threadsafe(
            serve_http(self._handle, "127.0.0.1", 0), self._loop
        ).result(10)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/v1"
        return self

    def __exit__(self, *exc: Any) -> None:
        self._loop.call_soon_threadsafe(self._server.close)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)


__all__ = ["FakeModel", "generate", "tool_name"]
