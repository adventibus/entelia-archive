"""The artifact envelope every node writes, and where artifacts live in the session workspace.

The envelope has the same shape as the original platform's stage artifacts, so the original
visualizer and reports can read them; it is declared here, not imported. Layout in the session
workspace:

    artifacts/<node_id>/<artifact_type>.json     the envelope
    analysis/state.json                          cumulative analysis state, one entry per node
    .trace/<node_id>.json                        the node's tool calls (inputs, outputs, timing)

Envelopes hold no time stamps, so an unchanged input gives an unchanged file.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

SCHEMA_VERSION = "0.1.0"


class Artifact(BaseModel):
    """One typed output of a node."""

    artifact_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] | str = Field(default_factory=dict)
    structured_facts: dict[str, Any] | list[Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    layer_refs: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    confidence: float | None = None
    fallback: dict[str, Any] | None = Field(default_factory=lambda: {"used": False})
    schema_version: str = SCHEMA_VERSION


def artifact_path(node_id: str, artifact_type: str) -> str:
    return f"artifacts/{node_id}/{artifact_type}.json"


STATE_PATH = "analysis/state.json"


def trace_path(node_id: str) -> str:
    return f".trace/{node_id}.json"


__all__ = ["STATE_PATH", "Artifact", "artifact_path", "trace_path"]
