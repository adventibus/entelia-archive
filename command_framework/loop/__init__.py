"""The agentic loop for `impl: llm` agents: a small Claude Code-style harness on Google ADK 2.x.

One agent loop (ADK), fixed built-in tools (workspace files, skills, human input, subagents),
and MCP servers for everything domain-specific. Domains are data directories; see PLAN.md.
"""

from .domain import AgentProfile, Domain
from .harness import BASE_PROMPT, AgentBuilder
from .models import ModelFactory, ScriptedLlm, call, calls, openai_compatible, say
from .session import Harness, Pending, Session, Task
from .trace import Episode, ModelCall, Recorder
from .types import TypeRegistry, TypeSpec
from .verify import Check, Report, verify

__all__ = [
    "BASE_PROMPT",
    "AgentBuilder",
    "AgentProfile",
    "Check",
    "Domain",
    "Episode",
    "Harness",
    "ModelCall",
    "ModelFactory",
    "Pending",
    "Recorder",
    "Report",
    "ScriptedLlm",
    "Session",
    "Task",
    "TypeRegistry",
    "TypeSpec",
    "call",
    "calls",
    "openai_compatible",
    "say",
    "verify",
]
