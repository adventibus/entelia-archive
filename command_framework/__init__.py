"""command_framework: the engine, and nothing more.

    runtime/    agents (one folder each, agent.yaml + agent.py), the context each call gets,
                the runner, the artifact envelope
    adapters/   tool transport (MCP over HTTP) and the session store (the `files` tool)
    loop/       model-driven steps: ModelAgent over Google ADK (optional extra `loop`)
    testing     in-memory tools for testing agents without servers

It knows no application domain: features, their rules and their data live above it.
"""

from .runtime import (
    AgentFailed,
    AgentRegistry,
    Artifact,
    Context,
    NotDeclared,
    read_status,
    run_agent,
    run_agent_async,
)

__all__ = [
    "AgentFailed",
    "AgentRegistry",
    "Artifact",
    "Context",
    "NotDeclared",
    "read_status",
    "run_agent",
    "run_agent_async",
]
