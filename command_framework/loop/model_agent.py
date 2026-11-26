"""A model-driven step, defined in Python inside an agent's `run(ctx)` (agent mode `llm`).

    from command_framework.loop import ModelAgent

    async def run(ctx):
        if ctx.agent_mode == "llm":
            agent = ModelAgent(ctx, instruction=INSTRUCTION)    # tools: what agent.yaml declares
            answer = await agent.ask_json("Summarize the sites listed in the session ...")
            await ctx.write("site_summary", answer)
            return
        ...                                                     # python mode

It wraps Google ADK (an `LlmAgent` run by a `Runner`), with these rules:
  * the model is `ctx.model` (an ADK model the deployment passes in; scripted in tests);
  * its tools are the agent's declared tools (or a subset): MCP tools and other agents
    (`agent.<id>`) alike, each called through `ctx.call`, so the agent's contract is still
    enforced and every call lands in the agent's trace. An agent the model calls runs as a
    child call, like any other;
  * the model has built-in tools besides those (`ctx_tools`): `session_status` (what has run,
    which artifacts exist, which of its agents are ready or done), and, by the agent's contract,
    `read_input` (an artifact it declares reading) and `write_output` (one of its outputs);
  * an agent that declares skills gets Google ADK's own skill toolset (`list_skills`,
    `load_skill`, `load_skill_resource`) over its workspace (`WorkspaceEnvironment`), where the
    runtime installed the skills; the model loads a skill's instructions when it needs them;
  * model turns are journaled like every other call, so a resumed run replays the same answers
    up to where it stopped and the model's decisions stay the same;
  * the transcript (model texts and tool calls, never private reasoning) is kept on the object
    for training data;
  * successive `ask` calls on one object continue one conversation.
A failing call goes back to the model as `{"error": ...}` so it can correct itself.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.skills import load_skill_from_dir
from google.adk.tools import FunctionTool
from google.adk.tools.skill_toolset import SkillToolset
from google.genai import types
from pydantic import ConfigDict, Field

from ..runtime.durable import digest
from .ctx_tools import builtin_tools
from .grid_mask import GridMask
from .workspace_env import WorkspaceEnvironment

APP = "model_agent"
_JSON_BLOCK = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def tool_name(declared: str) -> str:
    """`server.tool` or `agent.<id>` as a model-facing function name (`server__tool`)."""
    return declared.replace(".", "__")


def _bridge(ctx: Any, declared: str) -> Callable[..., Awaitable[dict[str, Any]]]:
    async def call(arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await ctx.call(declared, **dict(arguments or {}))
        except Exception as exc:  # the model sees the failure and may retry differently
            return {"error": f"{type(exc).__name__}: {exc}"}
        return result if isinstance(result, dict) else {"result": result}

    kind = "agent" if declared.startswith("agent.") else "MCP tool"
    call.__name__ = tool_name(declared)
    call.__doc__ = f"Call the {kind} `{declared}` with its arguments as one JSON object."
    return call


def without_thoughts(response: dict[str, Any]) -> dict[str, Any]:
    """A model response without its reasoning parts: a model's private reasoning is never
    stored (journal) nor used as the answer; only its answer and tool calls are."""
    content = response.get("content")
    if not isinstance(content, dict) or not content.get("parts"):
        return response
    parts = [part for part in content["parts"] if not part.get("thought")]
    return {**response, "content": {**content, "parts": parts}}


def turn_input(request: LlmRequest, instruction_seen: bool) -> dict[str, Any]:
    """What is new in a model turn's request, for the journal: the instruction (in full the first
    time, then by its hash) and the prompt when the turn starts from one (not from tool results,
    which the journal already holds as the tools' results)."""
    instruction = str(request.config.system_instruction or "") if request.config else ""
    found: dict[str, Any] = (
        {"instruction_sha256": digest(instruction)}
        if instruction_seen
        else {"instruction": instruction}
    )
    last = request.contents[-1] if request.contents else None
    texts = [p.text for p in (last.parts or []) if p.text] if last and last.role == "user" else []
    if texts:
        found["prompt"] = "".join(texts)
    return found


def masked_request(request: LlmRequest, mask: GridMask) -> LlmRequest:
    """The request as the model may see it: grid references in the instruction, the texts, the
    tool calls and the tool results replaced by tokens (`grid_mask`)."""
    sent = request.model_copy()  # tools and live handles stay shared; the texts are copied
    sent.contents = [content.model_copy(deep=True) for content in request.contents or []]
    if request.config is not None:
        sent.config = request.config.model_copy()
        if isinstance(sent.config.system_instruction, str):
            sent.config.system_instruction = mask.mask(sent.config.system_instruction)
    for content in sent.contents or []:
        for part in content.parts or []:
            if part.text:
                part.text = mask.mask(part.text)
            if part.function_call is not None and part.function_call.args:
                part.function_call.args = mask.mask_value(dict(part.function_call.args))
            if part.function_response is not None and part.function_response.response:
                part.function_response.response = mask.mask_value(
                    dict(part.function_response.response)
                )
    return sent


class JournaledLlm(BaseLlm):
    """The context's model, with every turn journaled through `ctx.recorded` (replayed on
    resume): what was new in the request, and the responses without reasoning. Grid references
    reach the model only as tokens and come back as written (`grid_mask`); the journal keeps what
    the agent saw."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    inner: Any = None
    ctx: Any = None
    instruction_seen: bool = False
    mask: GridMask = Field(default_factory=GridMask)

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        given = turn_input(llm_request, self.instruction_seen)
        self.instruction_seen = True
        sent = masked_request(llm_request, self.mask)

        async def produce() -> list[dict[str, Any]]:
            found = []
            async for response in self.inner.generate_content_async(sent, stream):
                dumped = without_thoughts(response.model_dump(mode="json", exclude_none=True))
                if "content" in dumped:
                    dumped["content"] = self.mask.unmask_value(dumped["content"])
                found.append(dumped)
            return found

        responses, _replayed = await self.ctx.recorded("model", given, produce)
        for response in responses:
            yield LlmResponse.model_validate(response)


class ModelAgent:
    """One model-driven step: instruction + the agent's tools + `ctx.model`."""

    def __init__(
        self,
        ctx: Any,
        *,
        instruction: str,
        tools: Sequence[str] | None = None,
        name: str = "",
        max_turns: int = 40,
        builtins: bool = True,
    ) -> None:
        if ctx.model is None:
            raise RuntimeError(f"agent {ctx.agent.id}: llm mode needs a model (ctx.model is None)")
        declared = tuple(ctx.agent.tools or ())
        chosen = tuple(tools) if tools is not None else declared
        if ctx.agent.tools is not None:
            extra = [t for t in chosen if t not in declared]
            if extra:
                raise ValueError(f"agent {ctx.agent.id}: tools not declared in agent.yaml: {extra}")
        self.ctx = ctx
        self.tools = chosen
        self.max_turns = max_turns
        self.transcript: list[dict[str, Any]] = []
        model = ctx.model
        if hasattr(ctx, "recorded"):
            model = JournaledLlm(model=getattr(model, "model", "journaled"), inner=model, ctx=ctx)
        functions: list[Any] = [FunctionTool(_bridge(ctx, t)) for t in chosen]
        if builtins:
            functions += [FunctionTool(f) for f in builtin_tools(ctx)]
        skills = self._skills(ctx)
        if skills:
            functions.append(SkillToolset(skills, environment=WorkspaceEnvironment(ctx.workspace)))
        self._agent = LlmAgent(
            name=re.sub(r"\W", "_", name or ctx.agent.id),
            model=model,
            instruction=instruction,
            tools=functions,
        )
        self._service = InMemorySessionService()
        self._runner = Runner(app_name=APP, agent=self._agent, session_service=self._service)
        self._session_id = ""

    @staticmethod
    def _skills(ctx: Any) -> list[Any]:
        """ADK skills for the agent's declared skills (loaded from their folders)."""
        registry = getattr(getattr(ctx, "_run", None), "registry", None)
        if registry is None or not getattr(ctx.agent, "skills", ()):
            return []
        return [load_skill_from_dir(registry.skill(s).folder) for s in ctx.agent.skills]

    async def ask(self, prompt: str) -> str:
        """The model's final answer to `prompt`, after any tool calls it makes."""
        if not self._session_id:
            session = await self._service.create_session(app_name=APP, user_id="engine")
            self._session_id = session.id
        message = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
        self.transcript.append({"role": "user", "text": prompt})
        final, turns = "", 0
        async for event in self._runner.run_async(
            user_id="engine", session_id=self._session_id, new_message=message
        ):
            for part in (event.content.parts if event.content else None) or []:
                if part.function_call is not None:
                    turns += 1
                    self.transcript.append(
                        {
                            "role": "model",
                            "tool": part.function_call.name,
                            "arguments": dict(part.function_call.args or {}),
                        }
                    )
                elif part.text and event.author != "user" and not part.thought:
                    self.transcript.append({"role": "model", "text": part.text})
            if event.is_final_response() and event.content and event.content.parts:
                final = "".join(p.text or "" for p in event.content.parts if not p.thought)
            if turns > self.max_turns:
                raise RuntimeError(f"agent {self.ctx.agent.id}: more than {self.max_turns} calls")
        return final

    async def ask_json(self, prompt: str) -> Any:
        """`ask`, with the answer parsed as JSON (a fenced ```json block or the whole text)."""
        text = await self.ask(prompt)
        block = _JSON_BLOCK.search(text)
        return json.loads(block.group(1) if block else text)


__all__ = ["JournaledLlm", "ModelAgent", "masked_request", "tool_name", "turn_input"]
