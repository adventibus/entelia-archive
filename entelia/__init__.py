"""entelia: durable agents on one engine.

The engine (`entelia-engine`, Rust) owns the state of every run: it schedules agent states,
journals effect invocations, grants storage, and recovers from crashes. This package is the
Python SDK for it:

    agent       Agent, @state, Spawn, Wait, Done: what an agent is
    effect      @effect, EffectContext, EffectError: what an agent can do to the world
    worker      Worker: runs agent states and serves effects for an engine
    client      Client, AsyncClient: the management API
    runtime     Runtime (engine + worker on one machine), RuntimeManager (processes)
    engine      find, install and launch the engine binary
    testing     an engine for tests

Standard extensions live beside it: entelia.effects.* (llm, mcp, workspace, sandbox) and
entelia.agents.* (llm). The protocol is docs/protocol.md.
"""

__version__ = "0.0.3"

from .agent import Agent, AgentDefinitionError, ChildFailed, Done, Finish, Spawn, Wait, state
from .client import ApiError, AsyncClient, Client
from .context import Artifact, Context
from .effect import EffectBlocked, EffectContext, EffectError, effect
from .runtime import Runtime, RuntimeManager
from .worker import Worker, WorkerError

__all__ = [
    "Agent",
    "AgentDefinitionError",
    "ApiError",
    "Artifact",
    "AsyncClient",
    "ChildFailed",
    "Client",
    "Context",
    "Done",
    "EffectBlocked",
    "EffectContext",
    "EffectError",
    "Finish",
    "Runtime",
    "RuntimeManager",
    "Spawn",
    "Wait",
    "Worker",
    "WorkerError",
    "__version__",
    "effect",
    "state",
]
