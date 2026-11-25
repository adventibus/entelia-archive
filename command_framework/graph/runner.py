"""Run a workflow in one session: agents in order, artifacts as session files.

An agent is `run(ctx: NodeContext) -> None`. It reads the scenario and earlier artifacts, calls
tools through `ctx.tool(server, name, args)`, and writes its artifacts with `ctx.write(...)`.
What it declared in `agent.yaml` is enforced: an undeclared input, output or tool is refused.

Storage is a `Store` (get / exists / write by path). In a deployment it is the `files` tool
(`adapters.FilesStore`); the runner never touches a disk or a bucket itself. The runner records
each agent's tool calls in `.trace/<agent>.json` and its state entry in `analysis/state.json`.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from .artifacts import STATE_PATH, Artifact, artifact_path, trace_path
from .spec import NodeSpec, WorkflowSpec

SCENARIO_PATH = "input/workspace_snapshot.json"


class Tools(Protocol):
    calls: list[Any]

    def call(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        record: bool = True,
    ) -> Any: ...


class Store(Protocol):
    def get(self, path: str) -> bytes: ...

    def exists(self, path: str) -> bool: ...

    def write(self, path: str, data: bytes, content_type: str = ...) -> Any: ...


class NodeFailed(RuntimeError):
    def __init__(self, node_id: str, cause: BaseException) -> None:
        super().__init__(f"agent {node_id} failed: {type(cause).__name__}: {cause}")
        self.node_id = node_id


class NotDeclared(PermissionError):
    """An agent touched an input, output or tool its `agent.yaml` does not declare."""


def _dump(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True, default=str).encode()


@dataclass
class NodeContext:
    """What an agent sees: its spec, the session store, tools, run parameters and a memo."""

    node: NodeSpec
    store: Store
    tools: Tools
    parameters: dict[str, Any] = field(default_factory=dict)
    written: list[str] = field(default_factory=list)
    #: Scratch values the agent's helpers keep for the length of this agent's run.
    memo: dict[str, Any] = field(default_factory=dict)

    # ---- inputs ----
    @property
    def scenario(self) -> dict[str, Any]:
        return json.loads(self.store.get(SCENARIO_PATH))  # type: ignore[no-any-return]

    def _check_input(self, node_id: str, artifact_type: str) -> None:
        declared = self.node.inputs
        if declared is not None and (node_id, artifact_type) not in declared:
            raise NotDeclared(
                f"agent {self.node.id} did not declare input {node_id}/{artifact_type}"
            )

    def input(self, node_id: str, artifact_type: str) -> Artifact:
        self._check_input(node_id, artifact_type)
        data = json.loads(self.store.get(artifact_path(node_id, artifact_type)))
        return Artifact.model_validate(data)

    def has_input(self, node_id: str, artifact_type: str) -> bool:
        self._check_input(node_id, artifact_type)
        return bool(self.store.exists(artifact_path(node_id, artifact_type)))

    # ---- tools ----
    def tool(self, server: str, name: str, arguments: dict[str, Any] | None = None) -> Any:
        declared = self.node.tools
        if declared is not None and f"{server}.{name}" not in declared:
            raise NotDeclared(f"agent {self.node.id} did not declare tool {server}.{name}")
        return self.tools.call(server, name, arguments or {})

    # ---- outputs ----
    def write(self, artifact: Artifact) -> None:
        declared = self.node.outputs
        if declared is not None and artifact.artifact_type not in declared:
            raise NotDeclared(
                f"agent {self.node.id} did not declare output {artifact.artifact_type}"
            )
        path = artifact_path(self.node.id, artifact.artifact_type)
        self.store.write(path, _dump(artifact.model_dump()), "application/json")
        self.written.append(artifact.artifact_type)

    # ---- cumulative state ----
    def state(self) -> dict[str, Any]:
        if not self.store.exists(STATE_PATH):
            return {"stages": {}}
        return json.loads(self.store.get(STATE_PATH))  # type: ignore[no-any-return]

    def record_state(self, entry: dict[str, Any]) -> None:
        """This agent's entry in the cumulative state (names and counts, small)."""
        state = self.state()
        state.setdefault("stages", {})[self.node.id] = entry
        self.store.write(STATE_PATH, _dump(state), "application/json")


@dataclass
class NodeResult:
    node_id: str
    status: str
    artifacts: list[str]
    tool_calls: int
    duration_ms: float
    error: str | None = None


def run_graph(
    spec: WorkflowSpec,
    *,
    store: Store,
    tools: Tools,
    scenario: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
    only: list[str] | None = None,
) -> list[NodeResult]:
    """Run every agent (or `only` those, in graph order) and stop at the first failure."""
    if scenario is not None:
        store.write(SCENARIO_PATH, _dump(scenario), "application/json")
    results: list[NodeResult] = []
    for node in spec.order():
        if only is not None and node.id not in only:
            continue
        ctx = NodeContext(node, store, tools, {**node.params, **(parameters or {})})
        first_call = len(tools.calls)
        started = time.perf_counter()
        error: BaseException | None = None
        try:
            node.callable()(ctx)
        except Exception as exc:
            error = exc
        calls = tools.calls[first_call:]
        trace = [asdict(c) if hasattr(c, "__dataclass_fields__") else c for c in calls]
        store.write(trace_path(node.id), _dump(trace), "application/json")
        result = NodeResult(
            node.id,
            "failed" if error else "succeeded",
            list(ctx.written),
            len(calls),
            round((time.perf_counter() - started) * 1000, 1),
            None if error is None else f"{type(error).__name__}: {error}",
        )
        results.append(result)
        if error is not None:
            raise NodeFailed(node.id, error) from error
    return results


__all__ = [
    "SCENARIO_PATH",
    "NodeContext",
    "NodeFailed",
    "NodeResult",
    "NotDeclared",
    "Store",
    "Tools",
    "run_graph",
]
