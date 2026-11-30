"""A small HTTP server for the runtime manager's API (one JSON request per connection, no
dependency)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any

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
