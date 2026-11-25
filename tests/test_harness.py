import json

from command_framework.loop import Domain, Task, call, say

REPORT = json.dumps({"mean": 2.0, "summary": "mean is 2"})
WORKER = [
    call("ReadFile", path="input/numbers.json"),
    call("calc_stats", values=[3, 1, 2]),
    call("WriteFile", path="artifacts/report.json", content=REPORT),
    call("artifacts_validate", path="artifacts/report.json", type="report"),
    say("Report written."),
]


def offered(session, agent="worker"):
    ep = next(e for e in session.recorder.episodes() if e.agent == agent)
    return {t["function"]["name"] for t in ep.calls[0].tools}


def test_domain_loads_and_validates(domain):
    assert set(domain.profiles) == {"worker", "boss"}
    assert "number-report" in domain.skills
    assert domain.validate() == []


async def test_scripted_run_writes_validated_artifact(make_harness, task):
    s = await make_harness({"worker": WORKER}).run(task)
    assert s.status == "ok", s.error
    assert s.report.ok, s.report.failures()
    assert s.final_text == "Report written."
    tools = offered(s)
    assert {
        "ReadFile",
        "WriteFile",
        "EditFile",
        "calc_stats",
        "calc_fail",
        "artifacts_validate",
        "artifacts_schema",
        "adk_request_input",
    } <= tools
    assert "Execute" not in tools  # shell is off by default
    assert "load_skill" in tools  # skills are discoverable
    system = s.recorder.calls[0].messages[0]
    assert system["role"] == "system"
    assert (
        "Numbers domain" in system["content"] and "You compute number reports." in system["content"]
    )
    # tool results reach the next model call
    later = s.recorder.calls[2].messages
    assert any(m["role"] == "tool" and "mean" in m["content"] for m in later)


async def test_sft_row_is_openai_format(make_harness, task):
    s = await make_harness({"worker": WORKER}).run(task)
    (row,) = s.sft_rows()
    roles = [m["role"] for m in row["messages"]]
    assert roles[0] == "system" and roles[1] == "user" and roles[-1] == "assistant"
    assert row["messages"][-1]["content"] == "Report written."
    calls = [tc["function"]["name"] for m in row["messages"] for tc in m.get("tool_calls", [])]
    assert calls == ["ReadFile", "calc_stats", "WriteFile", "artifacts_validate"]
    calc = next(t for t in row["tools"] if t["function"]["name"] == "calc_stats")
    assert calc["function"]["parameters"]["properties"]["values"]["type"] == "array"
    assert row["meta"]["task"] == "numbers" and row["meta"]["score"] == 1.0
    assert (s.workspace / ".command_framework" / "calls.jsonl").exists()


async def test_finish_gate_nudges_then_accepts(make_harness, task):
    script = [say("done already"), *WORKER]
    s = await make_harness({"worker": script}).run(task)
    assert s.status == "ok" and s.nudges_used == 1
    nudge = [m for m in s.recorder.calls[1].messages if m["role"] == "user"][-1]["content"]
    assert "artifacts/report.json" in nudge


async def test_finish_gate_gives_up_without_inventing(make_harness, task):
    s = await make_harness({"worker": [say("no"), say("no"), say("no")]}, nudges=2).run(task)
    assert s.status == "failed" and not s.report.ok
    assert not (s.workspace / "artifacts" / "report.json").exists()


async def test_invalid_artifact_is_reported_by_validate(make_harness, task):
    bad = json.dumps({"summary": ""})
    script = [
        call("WriteFile", path="artifacts/report.json", content=bad),
        call("artifacts_validate", path="artifacts/report.json", type="report"),
        *WORKER[2:],
    ]
    s = await make_harness({"worker": script}).run(task)
    assert s.status == "ok"
    first_check = next(
        m
        for m in s.recorder.calls[2].messages
        if m["role"] == "tool" and m["name"] == "artifacts_validate"
    )
    payload = json.loads(first_check["content"])
    text = (
        payload["content"][0]["text"]
        if isinstance(payload, dict) and "content" in payload
        else first_check["content"]
    )
    assert json.loads(text)["ok"] is False


async def test_tool_errors_reach_the_agent(make_harness, task):
    script = [call("calc_fail", reason="broken input"), call("NoSuchTool"), *WORKER]
    s = await make_harness({"worker": script}).run(task)
    assert s.status == "ok"
    tool_msgs = [m["content"] for m in s.recorder.calls[2].messages if m["role"] == "tool"]
    assert any("broken input" in t for t in tool_msgs)
    assert any("NoSuchTool" in t for t in tool_msgs)


async def test_human_input_waits_and_resumes(make_harness, task):
    script = [call("adk_request_input", message="Which value matters?"), *WORKER]
    h = make_harness({"worker": script})
    async with h.open(task) as s:
        await s.start()
        assert s.status == "waiting" and s.pending.question == "Which value matters?"
        await s.resume("the max")
        assert s.status == "ok", s.error
    resp = [
        m
        for c in s.recorder.calls
        for m in c.messages
        if m["role"] == "tool" and m["name"] == "adk_request_input"
    ]
    assert resp and "the max" in resp[0]["content"]


async def test_human_channel_answers_automatically(make_harness, task):
    script = [call("adk_request_input", message="Approve?"), *WORKER]
    s = await make_harness({"worker": script}, human=lambda p: "yes").run(task)
    assert s.status == "ok" and s.answers == [{"question": "Approve?", "answer": "yes"}]


async def test_subagent_is_a_tool_with_its_own_episode(make_harness):
    task = Task(
        id="delegate",
        profile="boss",
        prompt="Get the report.",
        seed={"input/numbers.json": [3, 1, 2]},
        expect={"artifacts/report.json": "report"},
    )
    boss = [call("worker", request="write the report"), say("Worker finished.")]
    s = await make_harness({"boss": boss, "worker": WORKER}).run(task)
    assert s.status == "ok", s.error
    assert s.report.ok
    agents = [e.agent for e in s.recorder.episodes()]
    assert "boss" in agents and "worker" in agents
    assert "worker" in offered(s, "boss")


async def test_model_call_limit_fails_the_run(make_harness, task):
    loop = [call("calc_stats", values=[1])] * 30
    s = await make_harness({"worker": loop}).run(task)
    assert s.status == "failed" and "limit" in s.error


async def test_task_loads_from_yaml(tmp_path):
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "a.txt").write_text("x")
    (tmp_path / "t.yaml").write_text(
        "profile: worker\nprompt: hi\nseed_dir: seed\nexpect: {artifacts/r.json: report}\n"
    )
    t = Task.load(tmp_path / "t.yaml")
    assert (
        t.id == "t" and t.seed_dir.endswith("seed") and t.expect == {"artifacts/r.json": "report"}
    )


def test_domain_validate_finds_bad_references(tmp_path, domain):
    domain.profiles["worker"].subagents = ["boss"]  # boss -> worker -> boss
    domain.profiles["worker"].mcp["nope"] = None
    problems = domain.validate()
    assert any("cycle" in p for p in problems) and any(
        "unknown MCP server nope" in p for p in problems
    )
    assert isinstance(Domain, type)


async def test_validate_refuses_paths_outside_the_workspace(make_harness, task):
    script = [call("artifacts_validate", path="../../etc/passwd", type="report"), *WORKER]
    s = await make_harness({"worker": script}).run(task)
    msg = next(m for m in s.recorder.calls[1].messages if m["role"] == "tool")
    assert "outside the workspace" in msg["content"]
