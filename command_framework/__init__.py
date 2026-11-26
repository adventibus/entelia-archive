"""command_framework: the engine, a durable process runtime for semi-agentic systems.

    agent       Agent, @state, Spawn, Wait, Done: an agent is a state machine
    agentic     AgenticAgent (the model loop as states), the Model port, core:decider
    engine      Engine: spawn, signal, answer, events, run
    stores      the state store: memory (tests) and SQLite (local)
    workspace   the files port; adapters/ for MCP and the `files` tool

It knows no application domain: features, their rules and their data live above it. Design:
docs/framework-design.md.
"""

from .agent import Agent, ChildFailed, Done, Spawn, Wait, state
from .artifacts import Artifact
from .catalog import Catalog
from .engine import Engine

__all__ = [
    "Agent",
    "Artifact",
    "Catalog",
    "ChildFailed",
    "Done",
    "Engine",
    "Spawn",
    "Wait",
    "state",
]
