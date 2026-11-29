"""The data plane (protocol §8): an agent worker sends `POST /invoke {token, arguments}` straight
to the effect worker, over HTTP or a Unix socket on the same host. The engine never relays.

The server here is deliberately small (one JSON request per connection, no dependency): the data
plane carries one call and its answer; large results go through objects, not the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

Handler = Callable[[str, str, dict[str, Any]], Awaitable[tuple[int, Any]]]
MAX_BODY = 64 * 1024 * 1024
REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
           413: "Payload Too Large", 422: "Unprocessable Entity", 500: "Internal Server Error",
           503: "Service Unavailable"}  # fmt: skip


async def _serve_connection(handler: Handler, reader, writer) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers.get("content-length", "0"))
        if length > MAX_BODY:
            status, answer = 413, {"error": {"class": "invalid", "message": "request too large"}}
        else:
            raw = await reader.readexactly(length) if length else b""
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                status, answer = 400, {"error": {"class": "invalid", "message": "not JSON"}}
            else:
                try:
                    status, answer = await handler(method, path, body)
                except Exception as exc:  # the handler's bug is an answer, not a dropped call
                    status, answer = (
                        500,
                        {"error": {"class": "failed", "message": f"{type(exc).__name__}: {exc}"}},
                    )
        data = json.dumps(answer).encode()
        writer.write(
            f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}\r\n"
            f"content-type: application/json\r\ncontent-length: {len(data)}\r\n"
            "connection: close\r\n\r\n".encode()
            + data
        )
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, ValueError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def serve_http(handler: Handler, host: str, port: int) -> asyncio.Server:
    return await asyncio.start_server(
        lambda r, w: _serve_connection(handler, r, w), host, port, limit=MAX_BODY
    )


async def serve_unix(handler: Handler, path: str) -> asyncio.Server:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    server = await asyncio.start_unix_server(
        lambda r, w: _serve_connection(handler, r, w), path, limit=MAX_BODY
    )
    os.chmod(path, 0o600)
    return server


class Unreachable(ConnectionError):
    """The request never reached the effect worker (safe to send elsewhere)."""


async def invoke(
    connectivity: dict[str, Any], body: dict[str, Any], timeout: float
) -> httpx.Response:
    """Send one invocation. Raises `Unreachable` when the connection could not be made (nothing
    was sent); other transport errors mean it may have been received."""
    if connectivity.get("kind") == "ipc":
        transport = httpx.AsyncHTTPTransport(uds=connectivity["path"])
        url = "http://ipc/invoke"
    else:
        transport = httpx.AsyncHTTPTransport()
        url = connectivity["url"].rstrip("/") + "/invoke"
    async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
        try:
            return await client.post(url, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise Unreachable(str(exc)) from exc


__all__ = ["Unreachable", "invoke", "serve_http", "serve_unix"]
