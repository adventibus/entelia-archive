"""The execution protocol over HTTP (docs/protocol.md), under `/v1`: what workers use.

    POST   /v1/sessions                              hello: the types and tools a worker serves
    POST   /v1/sessions/{session}/beat               keep the session (and its leases) alive
    DELETE /v1/sessions/{session}                    close it
    POST   /v1/sessions/{session}/poll               {operation, wait}: a task, or 204
    POST   /v1/attempts/{attempt}/effects            {operation, effect, arguments, ...}
    POST   /v1/attempts/{attempt}/effects/{intent}/report   {operation, execution, outcome, ...}
    POST   /v1/attempts/{attempt}/artifacts          {artifact_type, payload, ...}: staged
    GET    /v1/attempts/{attempt}/artifacts/{kind}   ?by=  (?has=1: whether it exists)
    GET    /v1/attempts/{attempt}/state              the tree's state as this agent sees it
    GET    /v1/attempts/{attempt}/children           its children
    POST   /v1/attempts/{attempt}/files              {op: read|exists|create|write|digest|edit|
                                                      list, path, data (base64), expected}
    POST   /v1/attempts/{attempt}/complete           {operation, state | wait+then | done |
                                                      fault, data, spawns, signals, notes}
    GET    /v1/registry                              agent types, tools and live workers
    POST   /v1/registry/agents/{type}/lifecycle      {state, version?}: active, deprecated,
                                                      draining (no new runs), retired (none run)
    POST   /v1/mcp                                   {name, url, version?, trusted?, policies?,
                                                      workspace?}: register an MCP server
    POST   /v1/check                                 an application's manifest: what is missing,
                                                      outside its range, unrunnable or closed

The server's guard (token, hosts) covers these routes; attempt routes also need the attempt's
credential (`X-Entelia-Credential`, given with the task), which ends with the attempt.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ..runtime.remote import PROTOCOL, ProtocolError
from .tokens import OPERATOR, Principal

CREDENTIAL = "x-entelia-credential"


def json_response(value: Any, status: int = 200) -> Response:
    body = json.dumps(value, ensure_ascii=False, default=str)
    return Response(body, status_code=status, media_type="application/json")


async def read_json(request: Request) -> dict[str, Any]:
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        raise ProtocolError("the body is not JSON") from None
    if not isinstance(body, dict):
        raise ProtocolError("the body must be a JSON object")
    return body


def protocol_routes(runtime: Any) -> list[Route]:
    hub = runtime.remote

    def refused(exc: ProtocolError) -> Response:
        return json_response({"error": str(exc)}, exc.status)

    def attempt_of(request: Request) -> Any:
        return hub.attempt(request.path_params["attempt"], request.headers.get(CREDENTIAL))

    def operation_of(body: dict[str, Any]) -> str:
        operation = body.get("operation")
        if not isinstance(operation, str) or not operation:
            raise ProtocolError("every changing request carries an `operation` id")
        return operation

    async def hello(request: Request) -> Response:
        try:
            return json_response(await hub.hello(await read_json(request)), 201)
        except ProtocolError as exc:
            return refused(exc)

    async def beat(request: Request) -> Response:
        try:
            return json_response(hub.beat(request.path_params["session"]))
        except ProtocolError as exc:
            return refused(exc)

    async def close(request: Request) -> Response:
        hub.close_session(request.path_params["session"])
        return json_response({"ok": True})

    async def poll(request: Request) -> Response:
        try:
            body = await read_json(request)
            wait = float(body.get("wait") or 0)
            task = await hub.poll(request.path_params["session"], operation_of(body), wait)
        except ProtocolError as exc:
            return refused(exc)
        return Response(status_code=204) if task is None else json_response(task)

    async def effect(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
            body = await read_json(request)
            return json_response(await hub.effect(attempt, operation_of(body), body))
        except ProtocolError as exc:
            return refused(exc)

    async def report(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
            body = await read_json(request)
            intent = request.path_params["intent"]
            return json_response(await hub.report(attempt, operation_of(body), intent, body))
        except ProtocolError as exc:
            return refused(exc)

    async def write_artifact(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
            body = await read_json(request)
            operation = operation_of(body)
            if operation in attempt.responses:
                return json_response(attempt.responses[operation])
            envelope = {
                k: v for k, v in body.items() if k not in ("operation", "artifact_type", "payload")
            }
            path = await attempt.ctx.write(
                str(body.get("artifact_type") or ""), body.get("payload") or {}, **envelope
            )
            answer = {"path": path}
            attempt.responses[operation] = answer
            return json_response(answer)
        except ProtocolError as exc:
            return refused(exc)
        except Exception as exc:  # NotDeclared, ContractBroken: the state sees the error
            return json_response({"error": f"{type(exc).__name__}: {exc}"}, 422)

    async def read_artifact(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
        except ProtocolError as exc:
            return refused(exc)
        kind = request.path_params["kind"]
        by = request.query_params.get("by") or None
        try:
            if request.query_params.get("has"):
                return json_response({"has": await attempt.ctx.has(kind, by=by)})
            return json_response((await attempt.ctx.read(kind, by=by)).model_dump())
        except LookupError as exc:
            return json_response({"error": str(exc)}, 404)
        except Exception as exc:
            return json_response({"error": f"{type(exc).__name__}: {exc}"}, 422)

    async def state(request: Request) -> Response:
        try:
            return json_response(await attempt_of(request).ctx.state())
        except ProtocolError as exc:
            return refused(exc)

    async def children(request: Request) -> Response:
        try:
            return json_response(await attempt_of(request).ctx.children_view())
        except ProtocolError as exc:
            return refused(exc)

    async def files(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
            body = await read_json(request)
        except ProtocolError as exc:
            return refused(exc)
        op = body.get("op")
        path = str(body.get("path") or "")
        agent_files = attempt.ctx.files

        def data() -> bytes:
            return base64.b64decode(str(body.get("data") or ""))

        try:
            if op == "read":
                content = await agent_files.read(path)
                return json_response({"data": base64.b64encode(content).decode()})
            if op == "exists":
                return json_response({"exists": await agent_files.exists(path)})
            if op == "create":
                return json_response({"created": await agent_files.create(path, data())})
            if op == "write":
                await agent_files.write(path, data())
                return json_response({"ok": True})
            if op == "digest":
                return json_response({"digest": await agent_files.digest(path)})
            if op == "edit":
                digest = await agent_files.edit(path, data(), expected=body.get("expected"))
                return json_response({"digest": digest})
            if op == "list":
                return json_response({"paths": await agent_files.list(str(body.get("prefix")))})
        except FileNotFoundError:
            return json_response({"error": f"no file {path}", "class": "not_found"}, 404)
        except PermissionError as exc:
            return json_response({"error": str(exc), "class": "permission"}, 403)
        except Exception as exc:
            return json_response({"error": f"{type(exc).__name__}: {exc}"}, 422)
        return json_response({"error": f"unknown file op {op!r}"}, 400)

    async def complete(request: Request) -> Response:
        try:
            attempt = attempt_of(request)
            body = await read_json(request)
            return json_response(hub.complete(attempt, operation_of(body), body))
        except ProtocolError as exc:
            return refused(exc)

    async def registry(request: Request) -> Response:
        return json_response(
            {
                "protocol": PROTOCOL,
                "engine": "python",
                "agents": [
                    {
                        "type": name,
                        "version": d["agent"].get("version"),
                        "digest": d["agent"].get("digest"),
                        "language": d.get("language"),
                        "states": d["agent"].get("states"),
                        "tools": [t["name"] for t in d.get("tools") or []],
                        "live": hub.serving(name),
                        "lifecycle": hub.lifecycle(name, str(d["agent"].get("version"))),
                    }
                    for name, d in sorted(hub.declarations.items())
                ],
                "workers": [
                    {
                        "worker_id": s.worker_id,
                        "language": s.language,
                        "sdk": s.sdk,
                        "serves": sorted(s.serves),
                        "attempts": len(s.held),
                    }
                    for s in hub.sessions.values()
                ],
                "mcp": hub.servers.listing(),
            }
        )

    def admin_refusal(request: Request) -> Response | None:
        principal = request.scope.get("state", {}).get("principal")
        principal = principal if isinstance(principal, Principal) else OPERATOR
        if not principal.allows("admin"):
            return json_response({"error": f"{principal.name} may not admin"}, 403)
        return None

    async def register_mcp(request: Request) -> Response:
        if (refusal := admin_refusal(request)) is not None:
            return refusal
        try:
            return json_response(await hub.servers.register(await read_json(request)), 201)
        except ProtocolError as exc:
            return refused(exc)

    async def set_lifecycle(request: Request) -> Response:
        if (refusal := admin_refusal(request)) is not None:
            return refusal
        try:
            body = await read_json(request)
            version = body.get("version")
            return json_response(
                await hub.set_lifecycle(
                    request.path_params["name"],
                    str(body.get("state") or ""),
                    None if version is None else str(version),
                )
            )
        except ProtocolError as exc:
            return refused(exc)

    async def check(request: Request) -> Response:
        try:
            return json_response(hub.check(await read_json(request)))
        except ProtocolError as exc:
            return refused(exc)

    attempt = "/v1/attempts/{attempt:path}"
    return [
        Route("/v1/sessions", hello, methods=["POST"]),
        Route("/v1/sessions/{session}/beat", beat, methods=["POST"]),
        Route("/v1/sessions/{session}", close, methods=["DELETE"]),
        Route("/v1/sessions/{session}/poll", poll, methods=["POST"]),
        Route(f"{attempt}/effects/{{intent}}/report", report, methods=["POST"]),
        Route(f"{attempt}/effects", effect, methods=["POST"]),
        Route(f"{attempt}/artifacts/{{kind}}", read_artifact),
        Route(f"{attempt}/artifacts", write_artifact, methods=["POST"]),
        Route(f"{attempt}/state", state),
        Route(f"{attempt}/children", children),
        Route(f"{attempt}/files", files, methods=["POST"]),
        Route(f"{attempt}/complete", complete, methods=["POST"]),
        Route("/v1/registry", registry),
        Route("/v1/registry/agents/{name}/lifecycle", set_lifecycle, methods=["POST"]),
        Route("/v1/check", check, methods=["POST"]),
        Route("/v1/mcp", register_mcp, methods=["POST"]),
    ]


__all__ = ["CREDENTIAL", "protocol_routes"]
