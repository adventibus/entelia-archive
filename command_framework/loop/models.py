"""Models for agents: real (OpenAI-compatible through LiteLlm) or scripted (tests, replays)."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types


# ---- scripted ---------------------------------------------------------------------------
def call(tool: str, **arguments: Any) -> dict[str, Any]:
    """Script step: one tool call."""
    return {"calls": [(tool, arguments)]}


def calls(*steps: dict[str, Any]) -> dict[str, Any]:
    """Script step: several tool calls in one model turn."""
    return {"calls": [c for s in steps for c in s["calls"]]}


def say(text: str, thought: str = "") -> dict[str, Any]:
    """Script step: a final text answer (after a reasoning part, when `thought` is given)."""
    return {"text": text, "thought": thought} if thought else {"text": text}


StepFn = Callable[[LlmRequest], dict[str, Any]]


class ScriptedLlm(BaseLlm):
    """Replays a list of steps (or asks a function for each step). Exhausted -> says "done"."""

    model: str = "scripted"
    steps: list[dict[str, Any]] = []  # noqa: RUF012  (pydantic copies field defaults)
    step_fn: StepFn | None = None
    cursor: int = 0

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        if self.step_fn is not None:
            step = self.step_fn(llm_request)
        else:
            step = self.steps[self.cursor] if self.cursor < len(self.steps) else say("done")
            self.cursor += 1
        if "calls" in step:
            parts = [
                types.Part.from_function_call(name=name, args=args) for name, args in step["calls"]
            ]
        else:
            parts = [types.Part.from_text(text=step.get("text", ""))]
            if step.get("thought"):
                parts.insert(0, types.Part(text=step["thought"], thought=True))
        usage = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=0, candidates_token_count=0, total_token_count=0
        )
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            turn_complete=True,
            usage_metadata=usage,
        )


# ---- real -------------------------------------------------------------------------------
def openai_compatible(
    model: str,
    *,
    api_base: str | None = None,
    api_key_env: str = "OPENAI_API_KEY",
    extra_body: dict[str, Any] | None = None,
    **kwargs: Any,
) -> BaseLlm:
    """An OpenAI-compatible chat endpoint (vLLM, sglang, OpenRouter, ...) via LiteLlm.
    The key is read from the environment and never logged."""
    from google.adk.models.lite_llm import LiteLlm

    params: dict[str, Any] = dict(kwargs)
    if api_base:
        params["api_base"] = api_base
    key = os.environ.get(api_key_env)
    if key:
        params["api_key"] = key
    if extra_body:
        params["extra_body"] = extra_body
    name = (
        model
        if "/" in model and model.split("/", 1)[0] in {"openai", "openrouter", "hosted_vllm"}
        else f"openai/{model}"
    )
    return LiteLlm(model=name, **params)


OPENROUTER_PRIVACY = {"provider": {"zdr": True, "data_collection": "deny"}}
