"""entelia: durable agents on one engine.

The engine (`entelia-engine`, Rust) owns the state of every run: it validates and commits every
transition, journals effect invocations, grants storage, and recovers from crashes. This package
is the Python SDK for it:

    agent       Agent, @state, effect_ref, agent_ref, timer, FINISH, FAIL: what an agent is
    context     Context: what a state sees, and the transition it returns
    conditions  All, Any, First, Quorum: join rules over promises
    effect      @effect, EffectContext, EffectError, Applied, Absent: what an agent can do
    worker      Worker: runs agent states and serves effects for an engine
    client      Client, AsyncClient: the management API
    runtime     Runtime (engine + worker on one machine), RuntimeManager (processes)
    engine      find, install and launch the engine binary
    testing     an engine for tests

The protocol is docs/protocol.md.
"""

__version__ = "0.0.5"

from .agent import FAIL, FINISH, Agent, AgentDefinitionError, agent_ref, effect_ref, state, timer
from .client import ApiError, AsyncClient, Client
from .conditions import All, Any, First, Quorum, Selection
from .context import Context, PromiseView, Promises, Transition, TransitionError
from .effect import Absent, Applied, EffectContext, EffectError, effect
from .runtime import Runtime, RuntimeManager
from .worker import Worker, WorkerError

__all__ = [
    "FAIL",
    "FINISH",
    "Absent",
    "Agent",
    "AgentDefinitionError",
    "All",
    "Any",
    "ApiError",
    "Applied",
    "AsyncClient",
    "Client",
    "Context",
    "EffectContext",
    "EffectError",
    "First",
    "PromiseView",
    "Promises",
    "Quorum",
    "Runtime",
    "RuntimeManager",
    "Selection",
    "Transition",
    "TransitionError",
    "Worker",
    "WorkerError",
    "__version__",
    "agent_ref",
    "effect",
    "effect_ref",
    "state",
    "timer",
]
