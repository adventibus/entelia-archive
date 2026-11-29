"""The engine alone, driven over protocol 2 by raw HTTP workers (no SDK)."""

from __future__ import annotations

import json

import httpx
import pytest

from .raw import (
    AgentWorker,
    EffectServer,
    Engine,
    agent_def,
    digest,
    effect_def,
    engine_binary,
    get_object,
    op,
    until,
    write_in_workspace,
)

pytestmark = pytest.mark.skipif(
    engine_binary() is None, reason="build the engine: cargo build -p entelia-engine"
)


def add(arguments, claims):
    return arguments["a"] + arguments["b"]


def run_view(engine: Engine, run: str) -> dict:
    return engine.http.get(f"/api/runs/{run}").json()


def test_health_and_capabilities(engine):
    caps = engine.http.get("/api/capabilities").json()
    assert caps["protocol"] == ["2"] or "2" in [str(p) for p in caps["protocol"]]
    assert caps["store"] and caps["workspace"]["provider"]
    assert set(caps["workspace"]["methods"]) & {"path", "s3-credentials"}
    assert caps["capabilities"]["process_management"] is False


def test_a_run_waits_for_its_effect_then_finishes(engine):
    agents = AgentWorker(engine, [agent_def(requires={"demo:add": "^1"})])
    started = engine.http.post(
        "/api/runs", json={"agent": "demo", "run": "r1", "input": {"a": 2, "b": 3}}
    ).json()
    assert started["runnable"] is False and started["unresolved"]
    assert run_view(engine, "r1")["view"] == "unrunnable"

    effects = EffectServer(engine, {"demo:add": add}, [effect_def()])
    task = until(lambda: agents.task(wait=1))
    assert task["effects"] == {"demo:add": "1.0.0"} and task["input"] == {"a": 2, "b": 3}

    value = agents.call(task, "demo:add", task["input"])
    assert value == 5
    assert agents.complete(task, {"finish": value}).json() == {"accepted": True}
    done = until(lambda: (v := run_view(engine, "r1"))["view"] == "succeeded" and v)
    assert done["result"] == 5
    assert len(effects.calls) == 1
    invs = engine.http.get("/api/runs/r1/invocations").json()
    assert [i["status"] for i in invs] == ["completed"]
    result = engine.http.get(f"/api/invocations/{invs[0]['id']}/result").json()
    assert result == {"result": 5} or result.get("result") == 5
    effects.stop()


def test_a_forged_or_altered_token_is_refused(engine):
    agents = AgentWorker(engine, [agent_def(requires={"demo:add": "^1"})])
    effects = EffectServer(engine, {"demo:add": add}, [effect_def()])
    engine.http.post("/api/runs", json={"agent": "demo", "run": "r2", "input": {"a": 1, "b": 1}})
    task = until(lambda: agents.task(wait=1))
    decision = agents.intent(task, "demo:add", {"a": 1, "b": 1})
    url = decision["connectivity"]["url"] + "/invoke"
    other = httpx.post(url, json={"token": decision["token"], "arguments": {"a": 100, "b": 1}})
    assert other.status_code == 403
    body, sig = decision["token"].split(".")
    forged = httpx.post(url, json={"token": body + "." + sig[::-1], "arguments": {"a": 1, "b": 1}})
    assert forged.status_code == 403
    assert effects.calls == []
    effects.stop()


def test_a_report_must_name_the_granted_result(engine):
    agents = AgentWorker(engine, [agent_def(requires={"demo:add": "^1"})])
    effects = EffectServer(engine, {"demo:add": add}, [effect_def()], report=False)
    engine.http.post("/api/runs", json={"agent": "demo", "run": "r3", "input": {"a": 1, "b": 2}})
    task = until(lambda: agents.task(wait=1))
    decision = agents.intent(task, "demo:add", {"a": 1, "b": 2})
    inv = decision["invocation_id"]
    wrong = engine.http.post(
        f"/v2/invocations/{inv}/report",
        headers={"x-entelia-session": effects.session},
        json={
            "operation": op(),
            "outcome": "completed",
            "result_ref": "results/elsewhere/x.json",
            "sha256": "0",
        },
    )
    assert wrong.status_code >= 400
    stranger = engine.http.post(
        f"/v2/invocations/{inv}/report",
        headers={"x-entelia-session": agents.session},
        json={
            "operation": op(),
            "outcome": "completed",
            "result_ref": f"results/r3/{inv}.json",
            "sha256": "0",
        },
    )
    assert stranger.status_code >= 400
    assert engine.http.get(f"/v2/invocations/{inv}").json()["status"] == "sent"
    effects.stop()


def test_a_completed_side_effect_is_not_sent_again(engine):
    agents = AgentWorker(
        engine, [agent_def(requires={"demo:send": "^1"}, states=("start", "after"))]
    )
    effects = EffectServer(
        engine, {"demo:send": lambda a, c: "sent"}, [effect_def("demo:send", policy="idempotent")]
    )
    engine.http.post("/api/runs", json={"agent": "demo", "run": "r4", "input": {}})
    task = until(lambda: agents.task(wait=1))
    assert agents.call(task, "demo:send", {"to": "x"}, key="mail-1") == "sent"
    # The worker dies before completing: the step runs again on a new attempt.
    agents.attempt(
        task, "complete", {"operation": op(), "data": {}, "outcome": {"fault": "crashed"}}
    )
    until(lambda: run_view(engine, "r4")["view"] == "suspended")
    assert engine.http.post("/api/runs/r4/signals", json={"signal": "CONT"}).status_code == 204
    task = until(lambda: agents.task(wait=1))
    again = agents.intent(task, "demo:send", {"to": "x"}, key="mail-1")
    assert again["decision"] == "recorded"
    assert json.loads(get_object(again["read"])) == {"result": "sent"}
    assert len(effects.calls) == 1
    effects.stop()


def test_a_non_repeatable_effect_that_may_have_run_blocks_the_step(make_engine):
    engine = make_engine({"runtime": {"invocation_grace": 0.3}})
    if True:
        agents = AgentWorker(engine, [agent_def(requires={"demo:pay": "^1"})])
        pay = effect_def("demo:pay", policy="non_repeatable")
        pay["policy"]["timeout"] = 0.5
        effects = EffectServer(engine, {"demo:pay": lambda a, c: "paid"}, [pay], report=False)
        engine.http.post("/api/runs", json={"agent": "demo", "run": "r5", "input": {}})
        task = until(lambda: agents.task(wait=1))
        first = agents.intent(task, "demo:pay", {"amount": 3}, key="pay-1")
        # The payment runs, but its report never reaches the engine.
        httpx.post(
            first["connectivity"]["url"] + "/invoke",
            json={"token": first["token"], "arguments": {"amount": 3}},
        )
        assert len(effects.calls) == 1
        assert agents.intent(task, "demo:pay", {"amount": 3}, key="pay-1")["decision"] == "pending"
        until(
            lambda: (
                engine.http.get(f"/v2/invocations/{first['invocation_id']}").json()["status"]
                == "indeterminate"
            )
        )
        agents.complete(task, {"fault": "the worker crashed"})
        until(lambda: run_view(engine, "r5")["view"] == "suspended")
        engine.http.post("/api/runs/r5/signals", json={"signal": "CONT"})
        task = until(lambda: agents.task(wait=1))
        assert agents.intent(task, "demo:pay", {"amount": 3}, key="pay-1")["decision"] == "blocked"
        agents.complete(task, {"finish": "never"})
        until(lambda: run_view(engine, "r5")["view"] == "suspended")
        assert "blocked" in run_view(engine, "r5")["error"]
        # An operator settles it; the step then runs again and reads the recorded result.
        resolved = engine.http.post(
            f"/api/invocations/{first['invocation_id']}/resolve",
            json={"outcome": "completed", "result": "paid"},
        )
        assert resolved.status_code == 200, resolved.text
        engine.http.post("/api/runs/r5/signals", json={"signal": "CONT"})
        task = until(lambda: agents.task(wait=1))
        again = agents.intent(task, "demo:pay", {"amount": 3}, key="pay-1")
        assert again["decision"] == "recorded"
        assert len(effects.calls) == 1


def test_another_request_under_a_used_key_is_refused(engine):
    agents = AgentWorker(engine, [agent_def(requires={"demo:add": "^1"})])
    effects = EffectServer(engine, {"demo:add": add}, [effect_def(policy="idempotent")])
    engine.http.post("/api/runs", json={"agent": "demo", "run": "r6", "input": {}})
    task = until(lambda: agents.task(wait=1))
    assert agents.call(task, "demo:add", {"a": 1, "b": 1}, key="k") == 2
    assert agents.intent(task, "demo:add", {"a": 9, "b": 9}, key="k")["decision"] == "refused"
    effects.stop()


def test_an_effect_outside_the_requirements_is_refused(engine):
    agents = AgentWorker(engine, [agent_def()])
    EffectServer(engine, {"demo:add": add}, [effect_def()])
    engine.http.post("/api/runs", json={"agent": "demo", "run": "r7", "input": {}})
    task = until(lambda: agents.task(wait=1))
    assert agents.intent(task, "demo:add", {"a": 1, "b": 1})["decision"] == "refused"


def test_states_spawn_join_and_wait_for_an_answer(engine):
    parent = agent_def("boss", states=("start", "gather", "ask", "end"), spawns=["helper"])
    child = agent_def("helper")
    agents = AgentWorker(engine, [parent, child])
    engine.http.post("/api/runs", json={"agent": "boss", "run": "r8", "input": {}})

    def serve(task):
        if task["type"] == "helper":
            return agents.complete(task, {"finish": task["input"]["n"] * 10})
        state = task["state"]
        if state == "start":
            return agents.complete(
                task,
                {"goto": "gather"},
                spawns={
                    "one": {"agent": "helper", "input": {"n": 1}},
                    "two": {"agent": "helper", "input": {"n": 2}},
                },
            )
        if state == "gather":
            return agents.complete(task, {"wait": {"join": ["one", "two"]}, "then": "ask"})
        if state == "ask":
            kids = agents.attempt(task, "children", method="GET").json()
            total = sum(k["result"] for k in kids)
            return agents.complete(
                task,
                {"wait": {"answer": {"question": f"ship {total}?"}}, "then": "end"},
                data={"total": total},
            )
        if state == "end":
            return agents.complete(
                task, {"finish": {"total": task["data"]["total"], "answer": task["wake"]["answer"]}}
            )
        raise AssertionError(state)

    def step():
        task = agents.task(wait=0.5)
        if task:
            assert serve(task).status_code == 200, task
        return engine.http.get("/api/questions").json()

    questions = until(step, timeout=30)
    question = questions[0]
    assert "30" in json.dumps(question)
    answered = engine.http.post(
        f"/api/questions/{question['question_id']}/answer", json={"answer": "yes"}
    )
    assert answered.status_code == 204, answered.text

    def finish():
        task = agents.task(wait=0.5)
        if task:
            serve(task)
        v = run_view(engine, "r8")
        return v["view"] == "succeeded" and v

    done = until(finish, timeout=30)
    assert done["result"] == {"total": 30, "answer": "yes"}


def test_signals_reach_the_agent(engine):
    agents = AgentWorker(
        engine,
        [agent_def("listener", states=("start", "heard"), spawns=["idle"]), agent_def("idle")],
    )
    engine.http.post("/api/runs", json={"agent": "listener", "run": "r9", "input": {}})
    task = until(lambda: agents.task(wait=1))
    agents.complete(
        task,
        {"wait": {"join": ["idle"], "messages": True}, "then": "heard"},
        spawns={"idle": {"agent": "idle", "input": {}}},
    )
    until(lambda: run_view(engine, "r9")["view"] in ("waiting", "suspended", "blocked") or True)
    sent = engine.http.post(
        "/api/runs/r9/signals", json={"signal": "USR", "message": {"text": "hi"}}
    )
    assert sent.status_code == 204, sent.text

    def heard():
        t = agents.task(wait=1)
        return t if t and t["type"] == "listener" else None

    task = until(heard, timeout=15)
    assert task["state"] == "heard" and task["mailbox"][-1] == {"text": "hi"}
    assert task["wake"]["by"] == "message"


def test_a_changed_definition_under_the_same_version_is_refused(engine):
    AgentWorker(engine, [agent_def()])
    changed = agent_def()
    changed["digest"] = "sha256:other"
    got = engine.http.post(
        "/v2/sessions",
        json={"worker_id": "w2", "protocol": ["2"], "agents": [changed], "effects": []},
    ).json()
    assert got["accepted"] == [] and "another digest" in got["refused"][0]["why"]


def test_an_effect_worker_needs_connectivity(engine):
    got = engine.http.post(
        "/v2/sessions",
        json={"worker_id": "w", "protocol": ["2"], "agents": [], "effects": [effect_def()]},
    )
    assert got.status_code == 400


def test_registry_views(engine):
    AgentWorker(engine, [agent_def(requires={"demo:add": "^1"})])
    EffectServer(engine, {"demo:add": add}, [effect_def()])
    agents = engine.http.get("/api/agents").json()
    assert any(a["name"] == "demo" for a in agents)
    effects = engine.http.get("/api/effects").json()
    assert any(e["name"] == "demo:add" for e in effects)
    check = engine.http.post("/api/check", json={"agent": "demo"}).json()
    assert check["runnable"] is True
    workers = engine.http.get("/api/workers").json()
    assert len(workers) == 2


def test_tokens_and_scopes(make_engine):
    e = make_engine(token="root-secret")
    if True:
        assert httpx.get(f"{e.url}/api/runs").status_code == 401
        reader = e.http.post(
            "/api/auth/tokens", json={"name": "viewer", "scopes": ["read"]}
        ).json()["token"]
        h = {"authorization": f"Bearer {reader}"}
        assert httpx.get(f"{e.url}/api/runs", headers=h).status_code == 200
        assert httpx.post(f"{e.url}/api/runs", headers=h, json={"agent": "x"}).status_code == 403
        assert (
            httpx.post(
                f"{e.url}/v2/sessions", headers=h, json={"worker_id": "w", "protocol": ["2"]}
            ).status_code
            == 403
        )
        listed = e.http.get("/api/auth/tokens").json()
        assert all("hash" not in t for t in listed)
        assert e.http.delete("/api/auth/tokens/viewer").status_code in (200, 204)
        assert httpx.get(f"{e.url}/api/runs", headers=h).status_code == 401


def test_maintenance_stops_new_work(engine):
    agents = AgentWorker(engine, [agent_def()])
    assert engine.http.post("/api/maintenance", json={"on": True}).json()["on"] is True
    engine.http.post("/api/runs", json={"agent": "demo", "run": "m1", "input": {}})
    assert agents.task(wait=1) is None
    engine.http.post("/api/maintenance", json={"on": False})
    assert until(lambda: agents.task(wait=1))


def test_the_run_survives_an_engine_restart(make_engine):
    e = make_engine()
    agents = AgentWorker(e, [agent_def(states=("start", "two"))])
    e.http.post("/api/runs", json={"agent": "demo", "run": "s1", "input": {}})
    task = until(lambda: agents.task(wait=1))
    agents.complete(task, {"goto": "two"}, data={"seen": 1})
    until(lambda: run_view(e, "s1")["state"] == "two")
    e.kill()
    e = make_engine(config=e.config, data=e.data)
    if True:
        agents = AgentWorker(e, [agent_def(states=("start", "two"))])
        task = until(lambda: agents.task(wait=1), timeout=30)
        assert task["state"] == "two" and task["data"]["seen"] == 1
        agents.complete(task, {"finish": "ok"})
        assert until(lambda: run_view(e, "s1")["view"] == "succeeded")


def test_workspaces_grant_files_to_the_effect(engine):
    agents = AgentWorker(engine, [agent_def(requires={"fs:write": "^1"}, workspace="write")])

    def write(arguments, claims):
        write_in_workspace(claims["grant"], arguments["name"], arguments["text"].encode())
        return "ok"

    EffectServer(
        engine,
        {"fs:write": write},
        [effect_def("fs:write", policy="idempotent", workspace="write")],
    )
    run = engine.http.post("/api/runs", json={"agent": "demo", "run": "w1", "input": {}}).json()
    assert run["runnable"]
    task = until(lambda: agents.task(wait=1))
    assert task["workspace"]["id"]
    assert agents.call(task, "fs:write", {"name": "a.txt", "text": "hello"}) == "ok"
    ws = task["workspace"]["id"]
    files = engine.http.get(f"/api/workspaces/{ws}/files").json()
    assert any("a.txt" in json.dumps(f) for f in (files if isinstance(files, list) else [files]))
    content = engine.http.get(f"/api/workspaces/{ws}/file", params={"path": "a.txt"})
    assert content.status_code == 200 and "hello" in content.text


def test_metrics(engine):
    m = engine.http.get("/api/metrics", params={"format": "json"}).json()
    assert "runs" in m and "invocations" in m
    assert "entelia_runs" in engine.http.get("/api/metrics").text


def test_digest_is_canonical():
    assert digest({"b": 1, "a": 2}) == digest({"a": 2, "b": 1})


@pytest.mark.parametrize(
    ("policy", "after"), [("idempotent", "invoke"), ("non_repeatable", "blocked")]
)
def test_a_lost_effect_worker_makes_its_sent_invocations_unknown_at_once(engine, policy, after):
    agents = AgentWorker(engine, [agent_def(requires={"demo:act": "^1"})])
    effects = EffectServer(
        engine,
        {"demo:act": lambda a, c: "done"},
        [effect_def("demo:act", policy=policy)],
        report=False,
    )
    engine.http.post("/api/runs", json={"agent": "demo", "run": "lost", "input": {}})
    task = until(lambda: agents.task(wait=1))
    first = agents.intent(task, "demo:act", {}, key="act-1")
    httpx.post(
        first["connectivity"]["url"] + "/invoke", json={"token": first["token"], "arguments": {}}
    )
    assert agents.intent(task, "demo:act", {}, key="act-1")["decision"] == "pending"
    effects.stop()  # the session ends before it reported
    status = engine.http.get(f"/v2/invocations/{first['invocation_id']}").json()
    assert status["status"] == "indeterminate"
    EffectServer(engine, {"demo:act": lambda a, c: "done"}, [effect_def("demo:act", policy=policy)])
    assert agents.intent(task, "demo:act", {}, key="act-1")["decision"] == after
