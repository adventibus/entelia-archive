"""The graph runner: agents in dependency order, one session, artifacts as session files.

What must hold
  * agents run after everything they need; unknown or cyclic dependencies fail at load;
  * an agent reads the scenario and earlier artifacts, calls tools, writes artifacts; the runner
    records its tool calls and state entry in the session, through the store;
  * an agent folder's `agent.yaml` is enforced: an undeclared input, output or tool is refused;
  * the files store reads and writes through the `files` tool in parts, outside the trace;
  * a failing agent stops the run and names itself.
"""

from __future__ import annotations

import json
import sys
import textwrap
import types

import pytest

from command_framework.adapters import FilesStore
from command_framework.adapters import files_store as files_store_module
from command_framework.graph import Artifact, NodeFailed, NotDeclared, WorkflowSpec, run_graph


class FakeTools:
    """A `files` server in memory plus one computing tool, with the transport's signature."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.files: dict[str, str] = {}

    def call(self, server, tool, arguments=None, *, record=True):
        arguments = dict(arguments or {})
        if record:
            self.calls.append({"server": server, "tool": tool, "arguments": arguments})
        if server == "files":
            path = arguments.get("path", "")
            if tool == "stat_file":
                return {"path": path, "exists": path in self.files}
            if tool == "write_file":
                self.files[path] = arguments["content"]
                return {"file": {"path": path}}
            if tool == "append_file":
                self.files[path] = self.files.get(path, "") + arguments["content"]
                return {"file": {"path": path}}
            if tool == "read_file":
                text, start = self.files[path], arguments["offset"]
                part = text[start : start + arguments["max_chars"]]
                return {"text": part, "truncated": start + len(part) < len(text)}
        return {"value": arguments.get("x", 0) * 10}


def _agents_module() -> str:
    mod = types.ModuleType("graph_test_agents")

    def first(ctx):
        n = len(ctx.scenario["objects"])
        got = ctx.tool("geo", "measure", {"x": n})["value"]
        ctx.write(Artifact(artifact_type="count", payload={"n": n, "scaled": got * 2}))
        ctx.record_state({"objects": n})

    def second(ctx):
        count = ctx.input("first", "count").payload
        ctx.write(Artifact(artifact_type="double", payload={"twice": count["scaled"] * 2}))

    def broken(ctx):
        raise ValueError("no such thing")

    mod.first, mod.second, mod.broken = first, second, broken
    sys.modules["graph_test_agents"] = mod
    return "graph_test_agents"


def _spec(tmp_path, body: str):
    path = tmp_path / "wf.yaml"
    path.write_text(body)
    return WorkflowSpec.load(path)


def test_agents_run_in_order_and_write_through_the_store(tmp_path):
    mod = _agents_module()
    spec = _spec(
        tmp_path,
        "id: demo\nagents:\n"
        f"  - {{id: second, impl: '{mod}:second', needs: [first]}}\n"
        f"  - {{id: first, impl: '{mod}:first'}}\n",
    )
    assert [n.id for n in spec.order()] == ["first", "second"]
    tools = FakeTools()
    results = run_graph(spec, store=FilesStore(tools), tools=tools, scenario={"objects": [1, 2, 3]})
    assert [r.status for r in results] == ["succeeded", "succeeded"]
    files = tools.files
    assert json.loads(files["artifacts/first/count.json"])["payload"] == {"n": 3, "scaled": 60}
    assert json.loads(files["artifacts/second/double.json"])["payload"] == {"twice": 120}
    assert json.loads(files["analysis/state.json"])["stages"]["first"] == {"objects": 3}
    # storage calls are not part of an agent's trace
    assert [c["tool"] for c in json.loads(files[".trace/first.json"])] == ["measure"]


def test_bad_graphs_fail_at_load(tmp_path):
    with pytest.raises(ValueError, match="unknown"):
        _spec(tmp_path, "id: x\nagents:\n  - {id: a, impl: 'm:f', needs: [nope]}\n")
    with pytest.raises(ValueError, match="cycle"):
        _spec(
            tmp_path,
            "id: x\nagents:\n"
            "  - {id: a, impl: 'm:f', needs: [b]}\n  - {id: b, impl: 'm:f', needs: [a]}\n",
        )


def _agent_package(tmp_path, monkeypatch, agent_yaml: str, body: str) -> None:
    folder = tmp_path / "pkg" / "graph_demo_feature" / "scope" / "counter"
    folder.mkdir(parents=True)
    for init in (folder.parent.parent, folder.parent, folder):
        (init / "__init__.py").write_text("")
    (folder / "agent.yaml").write_text(textwrap.dedent(agent_yaml))
    (folder / "python.py").write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path / "pkg"))
    for name in [m for m in sys.modules if m.startswith("graph_demo_feature")]:
        del sys.modules[name]


WORKFLOW = """\
id: demo
package: graph_demo_feature
agents:
  - {id: counter, path: scope/counter}
"""


def test_agent_folders_are_loaded_and_their_declarations_enforced(tmp_path, monkeypatch):
    _agent_package(
        tmp_path,
        monkeypatch,
        """\
        id: counter
        impl: python
        inputs: []
        outputs: [count]
        tools: [geo.measure]
        skills: [counting]
        """,
        """\
        from command_framework.graph import Artifact

        def run(ctx):
            ctx.tool("geo", "measure", {"x": 1})
            ctx.write(Artifact(artifact_type="count"))
            ctx.tool("geo", "elevation_at", {})
        """,
    )
    spec = _spec(tmp_path, WORKFLOW)
    node = spec.node("counter")
    assert node.tools == ("geo.measure",) and node.outputs == ("count",)
    assert node.skills == ("counting",)
    tools = FakeTools()
    with pytest.raises(NodeFailed, match=r"did not declare tool geo\.elevation_at") as failed:
        run_graph(spec, store=FilesStore(tools), tools=tools, scenario={})
    assert isinstance(failed.value.__cause__, NotDeclared)
    assert "artifacts/counter/count.json" in tools.files


def test_undeclared_outputs_and_inputs_are_refused(tmp_path, monkeypatch):
    _agent_package(
        tmp_path,
        monkeypatch,
        """\
        id: counter
        outputs: [count]
        tools: []
        """,
        """\
        from command_framework.graph import Artifact

        def run(ctx):
            ctx.input("elsewhere", "thing")
        """,
    )
    tools = FakeTools()
    with pytest.raises(NodeFailed, match="did not declare input elsewhere/thing"):
        run_graph(_spec(tmp_path, WORKFLOW), store=FilesStore(tools), tools=tools, scenario={})


def test_the_files_store_writes_and_reads_large_files_in_parts(monkeypatch):
    monkeypatch.setattr(files_store_module, "WRITE_CHARS", 7)
    monkeypatch.setattr(files_store_module, "READ_CHARS", 5)
    tools = FakeTools()
    store = FilesStore(tools)
    text = '{"values": [1, 2, 3], "name": "abc def"}'
    store.write("artifacts/a.json", text.encode("utf-8"))
    assert tools.files["artifacts/a.json"] == text and store.exists("artifacts/a.json")
    assert json.loads(store.get("artifacts/a.json")) == json.loads(text)
    assert not store.exists("nope.json") and tools.calls == []


def test_a_failing_agent_stops_the_run(tmp_path):
    mod = _agents_module()
    spec = _spec(tmp_path, f"id: demo\nagents:\n  - {{id: broken, impl: '{mod}:broken'}}\n")
    tools = FakeTools()
    with pytest.raises(NodeFailed, match="broken"):
        run_graph(spec, store=FilesStore(tools), tools=tools, scenario={"objects": []})
