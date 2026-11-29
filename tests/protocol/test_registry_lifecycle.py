"""Registry lifecycle and `check` (docs/protocol.md §13, §14), on both engines.

An application states the versions it needs; the engine reports what is missing, outside its
range, unrunnable or closed. `draining` refuses new runs, `retired` lets no run continue, and a
deprecated version only warns."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from engine_stack import ENGINES, Stack, engine_kind, until


@pytest.fixture(params=ENGINES)
def stack(tmp_path, request):
    made = Stack(tmp_path, engine_kind(request))
    try:
        yield made
    finally:
        made.stop()


def problems(report: dict, name: str) -> list[tuple[str, str]]:
    entry = next(e for e in report["entries"] if e["name"] == name)
    return [(p["kind"], p["severity"]) for p in entry["problems"]]


def lifecycle(stack: Stack, state: str) -> None:
    sent = httpx.post(f"{stack.url}/v1/registry/agents/survey/lifecycle", json={"state": state})
    assert sent.status_code == 200, sent.text
    assert sent.json() == {"type": "survey", "version": "1.0.0", "lifecycle": state}


@pytest.mark.timeout(120)
def test_check_reports_what_an_application_needs(stack) -> None:
    stack.start_engine()
    check = lambda manifest: httpx.post(f"{stack.url}/v1/check", json=manifest).json()  # noqa: E731
    wanted = {"protocol": "1", "agents": {"survey": ">=1.0,<2"}}
    assert problems(check(wanted), "survey") == [("missing", "error")]
    worker = stack.start_worker("a")
    until(lambda: stack.registry()["workers"])
    report = check({
        "protocol": "1",
        "agents": {"survey": ">=1.0,<2", "inspect": "^2", "absent": "*"},
        "mcp": {"search": ">=0.4"},
    })  # fmt: skip
    assert report["ok"] is False
    assert problems(report, "survey") == []
    assert problems(report, "inspect") == [("version", "error")]
    assert problems(report, "absent") == [("missing", "error")]
    assert problems(report, "search") == [("missing", "error")]
    assert check(wanted)["ok"] is True
    assert check({"protocol": "9"})["ok"] is False

    lifecycle(stack, "deprecated")
    assert problems(check(wanted), "survey") == [("lifecycle", "warning")]
    assert check(wanted)["ok"] is True
    survey = next(a for a in stack.registry()["agents"] if a["type"] == "survey")
    assert survey["lifecycle"] == "deprecated"

    worker.terminate()
    worker.wait(10)
    until(lambda: problems(check(wanted), "survey")[-1:] == [("unrunnable", "error")], 30)


@pytest.mark.timeout(180)
def test_draining_refuses_new_runs_and_retired_stops_existing_ones(stack) -> None:
    stack.start_engine()
    stack.start_worker("a")
    until(lambda: stack.registry()["workers"])
    made = httpx.post(f"{stack.url}/agents", json={
        "agent": "survey", "root": "l1", "input": {"sites": ["north"]},
    })  # fmt: skip
    assert made.status_code < 300, made.text

    def question():
        found = [q for q in httpx.get(f"{stack.url}/questions").json() if q["agent"] == "l1"]
        return found[0] if found else None

    asked = until(question, 90)

    lifecycle(stack, "draining")
    refused = httpx.post(f"{stack.url}/agents", json={"agent": "survey", "root": "l2"})
    assert refused.status_code == 400 and "draining" in refused.json()["error"]

    lifecycle(stack, "retired")
    sent = httpx.post(f"{stack.url}/questions/{asked['question_id']}/answer",
                      json={"answer": "approve"})  # fmt: skip
    assert sent.status_code < 300, sent.text
    time.sleep(1.5)  # answered, but a retired version takes no step
    assert httpx.get(f"{stack.url}/agents/l1").json()["view"] != "succeeded"

    lifecycle(stack, "active")
    until(lambda: httpx.get(f"{stack.url}/agents/l1").json()["view"] == "succeeded", 90)


@pytest.mark.timeout(120)
def test_the_check_command(stack, tmp_path) -> None:
    import subprocess

    from engine_stack import env

    stack.start_engine()
    stack.start_worker("a")
    until(lambda: stack.registry()["workers"])
    manifest = tmp_path / "entelia-app.yaml"
    manifest.write_text('protocol: "1"\nagents:\n  survey: ">=1.0,<2"\n')
    command = [sys.executable, "-m", "entelia", "check", str(manifest), "--url", stack.url]
    passed = subprocess.run(command, env=env(), capture_output=True, text=True, timeout=60)
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert passed.stdout.strip().endswith("ok")
    manifest.write_text('agents:\n  survey: ">=2"\n')
    failed = subprocess.run(command, env=env(), capture_output=True, text=True, timeout=60)
    assert failed.returncode == 1 and "version" in failed.stdout
