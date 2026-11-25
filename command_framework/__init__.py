"""command_framework: the engine, and nothing more.

    graph/      workflow and agent specs, the runner, the agent context, the artifact envelope
    adapters/   tool transport (MCP over HTTP) and the session store (the `files` tool)
    loop/       the agentic loop for `impl: llm` agents (optional extra `loop`, Google ADK)

It knows no application domain: features, their rules and their data live above it.
"""

from .graph import Artifact, NodeContext, NotDeclared, WorkflowSpec, run_graph

__all__ = ["Artifact", "NodeContext", "NotDeclared", "WorkflowSpec", "run_graph"]
