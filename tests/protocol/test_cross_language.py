"""One durable tree across languages: a Python `survey` spawns and joins TypeScript `inspect`
children, through one engine (docs/protocol.md).

What must hold
  * the Python worker serves `survey`, two TypeScript workers serve `inspect` and the tool
    `survey.measure`; the engine routes each step to a worker of its type;
  * a TypeScript worker killed in the middle of a state (exit 17) loses its attempt; the other
    TypeScript worker runs the step again;
  * the report is the same as the Python-only run (the measurements are deterministic).
Needs Node.js 23.6 or later (TypeScript runs with its types stripped); skipped without.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, ROOT, Stack, answer_and_finish, engine_kind, env, until

TS_WORKER = ROOT / "examples" / "survey" / "ts" / "inspect.ts"
SURVEY_ONLY = {
    "agents": {
        "survey": {
            "entry": "examples.survey.agents:Survey",
            "version": "1.0.0",
            "input": {"type": "object", "required": ["sites"]},
            "spawns": ["inspect"],
            "reads": ["finding"],
            "writes": ["survey_report"],
        }
    }
}


def node_ok() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    major = subprocess.run([node, "-p", "process.versions.node.split('.')[0]"],
                           capture_output=True, text=True).stdout.strip()  # fmt: skip
    return major.isdigit() and int(major) >= 24


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    if not node_ok():
        pytest.skip("Node.js 24 or later is not available")
    made = Stack(tmp_path, engine_kind(request))
    try:
        yield made
    finally:
        made.stop()


@pytest.mark.timeout(240)
def test_a_python_parent_joins_typescript_children(stack, tmp_path) -> None:
    config = tmp_path / "survey-only.yaml"
    config.write_text(json.dumps(SURVEY_ONLY))
    stack.start_engine()
    stack.workers.append(subprocess.Popen(
        [sys.executable, "-m", "entelia", "worker", "--config", str(config), "--url", stack.url,
         "--worker-id", "py"], env=env(),
    ))  # fmt: skip
    ts = [
        subprocess.Popen(
            ["node", str(TS_WORKER), "--url", stack.url, "--worker-id", name], env=env()
        )
        for name in ("ts-a", "ts-b")
    ]
    stack.workers += ts
    until(lambda: len(stack.registry()["workers"]) == 3)
    registry = stack.registry()
    languages = {a["type"]: a["language"] for a in registry["agents"]}
    assert languages == {"survey": "python", "inspect": "typescript"}
    made = httpx.post(f"{stack.url}/agents", json={
        "agent": "survey", "root": "x1",
        "input": {"sites": ["north", "harbor", "ridge"], "crash": "harbor"},
    })  # fmt: skip
    assert made.status_code < 300, made.text
    report = answer_and_finish(stack, "x1")
    scores = [(f["site"], f["score"], f["grade"]) for f in report["payload"]["findings"]]
    assert scores == [("north", 86, "good"), ("harbor", 75, "good"), ("ridge", 25, "poor")]
    assert sorted(p.poll() for p in ts if p.poll() is not None) == [17]
    tree = httpx.get(f"{stack.url}/agents/x1", params={"tree": 1}).json()
    assert {r["view"] for r in tree} == {"succeeded"}
    children = [r for r in tree if r["id"] != "x1"]
    assert {r["definition"]["version"] for r in children} == {"1.0.0-ts"}
