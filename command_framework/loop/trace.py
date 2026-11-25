"""Trace: record every model call exactly as the model saw it, and turn it into training rows.

ADK callbacks give us the final `LlmRequest` (system instruction, history, tool schemas)
and the `LlmResponse` of every call. Calls are grouped into episodes by (agent, invocation).
An episode's SFT row is its last request plus its last response, in OpenAI chat format.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types


# ---- conversion ----------------------------------------------------------------------------
def _lower_types(schema: Any) -> Any:
    """Gemini schemas use upper-case type names; JSON Schema uses lower-case."""
    if isinstance(schema, dict):
        out = {}
        for k, v in schema.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _lower_types(v)
        return out
    if isinstance(schema, list):
        return [_lower_types(v) for v in schema]
    return schema


def tool_schemas(request: LlmRequest) -> list[dict[str, Any]]:
    out = []
    for tool in request.config.tools or []:
        for fd in getattr(tool, "function_declarations", None) or []:
            if fd.parameters_json_schema is not None:
                params = fd.parameters_json_schema
            elif fd.parameters is not None:
                params = _lower_types(fd.parameters.model_dump(mode="json", exclude_none=True))
            else:
                params = {"type": "object", "properties": {}}
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": fd.name,
                        "description": fd.description or "",
                        "parameters": params,
                    },
                }
            )
    return out


def _system_text(request: LlmRequest) -> str:
    si = request.config.system_instruction
    if si is None:
        return ""
    if isinstance(si, str):
        return si
    if isinstance(si, types.Content):
        return "".join(p.text or "" for p in si.parts or [])
    if isinstance(si, list):
        return "\n".join(x if isinstance(x, str) else getattr(x, "text", "") or "" for x in si)
    return str(si)


def content_to_messages(content: types.Content) -> list[dict[str, Any]]:
    """One genai Content -> one or more OpenAI messages (tool results become `tool` messages)."""
    role = "assistant" if content.role == "model" else "user"
    texts, tool_calls, tool_msgs = [], [], []
    for part in content.parts or []:
        if part.thought:
            continue  # private reasoning is never stored
        if part.text:
            texts.append(part.text)
        if part.function_call:
            fc = part.function_call
            tool_calls.append(
                {
                    "id": fc.id or "",
                    "type": "function",
                    "function": {
                        "name": fc.name,
                        "arguments": json.dumps(fc.args or {}, ensure_ascii=False),
                    },
                }
            )
        if part.function_response:
            fr = part.function_response
            tool_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": fr.id or "",
                    "name": fr.name,
                    "content": json.dumps(fr.response, ensure_ascii=False, default=str),
                }
            )
    out: list[dict[str, Any]] = []
    if texts or tool_calls:
        msg: dict[str, Any] = {"role": role, "content": "\n".join(texts) if texts else None}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        out.append(msg)
    out.extend(tool_msgs)
    return out


def request_messages(request: LlmRequest) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    system = _system_text(request)
    if system:
        msgs.append({"role": "system", "content": system})
    for content in request.contents or []:
        msgs.extend(content_to_messages(content))
    return msgs


# ---- records ----------------------------------------------------------------------------------
@dataclass
class ModelCall:
    agent: str
    invocation_id: str
    index: int
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    response: list[dict[str, Any]]  # assistant message(s)
    error: str = ""


@dataclass
class Episode:
    agent: str
    invocation_id: str
    calls: list[ModelCall] = field(default_factory=list)

    def tool_calls(self) -> list[dict[str, Any]]:
        return [tc for c in self.calls for m in c.response for tc in m.get("tool_calls", [])]

    def to_sft_row(self, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        last = self.calls[-1]
        return {
            "messages": last.messages + last.response,
            "tools": last.tools,
            "meta": {
                "agent": self.agent,
                "invocation_id": self.invocation_id,
                "model_calls": len(self.calls),
                **(meta or {}),
            },
        }


class Recorder:
    """Attach `before_model` / `after_model` to every agent the harness builds."""

    def __init__(self) -> None:
        self.calls: list[ModelCall] = []
        self._pending: dict[tuple[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}

    def before_model(self, callback_context: Any, llm_request: LlmRequest) -> None:
        key = (callback_context.agent_name, callback_context.invocation_id)
        self._pending[key] = (request_messages(llm_request), tool_schemas(llm_request))
        return None

    def after_model(self, callback_context: Any, llm_response: LlmResponse) -> None:
        if llm_response.partial:
            return None
        key = (callback_context.agent_name, callback_context.invocation_id)
        messages, tools = self._pending.pop(key, ([], []))
        response = content_to_messages(llm_response.content) if llm_response.content else []
        index = sum(1 for c in self.calls if (c.agent, c.invocation_id) == key)
        self.calls.append(
            ModelCall(
                agent=key[0],
                invocation_id=key[1],
                index=index,
                messages=messages,
                tools=tools,
                response=response,
                error=llm_response.error_message or "",
            )
        )
        return None

    def episodes(self) -> list[Episode]:
        eps: dict[tuple[str, str], Episode] = {}
        for c in self.calls:
            eps.setdefault(
                (c.agent, c.invocation_id), Episode(c.agent, c.invocation_id)
            ).calls.append(c)
        return list(eps.values())

    def dump(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for c in self.calls:
                fh.write(json.dumps(asdict(c), ensure_ascii=False) + "\n")
