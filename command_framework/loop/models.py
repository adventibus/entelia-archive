"""Models for agents: real (OpenAI-compatible through LiteLlm) or scripted (tests, reference runs).

A `ModelFactory` maps a profile's `model` key to an ADK model. The same factory is given
the profile name, so a scripted factory can hand each agent its own script.
"""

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


def say(text: str) -> dict[str, Any]:
    """Script step: a final text answer."""
    return {"text": text}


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
        yield LlmResponse(content=types.Content(role="model", parts=parts), turn_complete=True)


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


class ModelFactory:
    """`models` maps model keys to a model, or to a callable(profile_name) -> model."""

    def __init__(
        self,
        models: dict[str, BaseLlm | Callable[[str], BaseLlm]] | None = None,
        default: BaseLlm | Callable[[str], BaseLlm] | None = None,
    ) -> None:
        self.models = dict(models or {})
        if default is not None:
            self.models[""] = default

    def __call__(self, key: str, profile_name: str) -> BaseLlm:
        entry = self.models.get(key, self.models.get(""))
        if entry is None:
            raise KeyError(f"no model configured for {key or 'default'}")
        return entry(profile_name) if callable(entry) and not isinstance(entry, BaseLlm) else entry

    @classmethod
    def scripted(cls, scripts: dict[str, list[dict[str, Any]] | StepFn]) -> ModelFactory:
        """One fresh ScriptedLlm per agent build, chosen by profile name."""

        def make(profile_name: str) -> BaseLlm:
            entry = scripts.get(profile_name, [])
            return ScriptedLlm(step_fn=entry) if callable(entry) else ScriptedLlm(steps=list(entry))

        return cls(default=make)
