//! The protocol-3 service end to end, without HTTP: definitions, runs, the scheduler, worker
//! sessions and tasks, over a real SQLite store and a local folder. Faults are injected by hand:
//! a restart (a new Service on the same store), lost workers (sessions closed), duplicate and
//! stale reports, invalid transitions.

use entelia_engine::service::{Service, Session, Svc};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

fn dir(name: &str) -> PathBuf {
    let d = std::env::temp_dir().join(format!("entelia-service-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn service(d: &Path) -> Svc {
    let store = entelia_store_sqlite::open(&d.join("engine.db")).unwrap();
    let files = Box::new(entelia_workspace_fs::Workspaces::new(&d.join("ws")));
    Service::new(store, files, None, "sqlite", "fs")
}

fn session(svc: &Svc, agents: &[&str], effects: &[&str]) -> Session {
    let s = Session {
        id: format!("s{}", rand_id()),
        worker: "test".into(),
        language: "rust".into(),
        agents: agents.iter().map(|x| x.to_string()).collect(),
        effects: effects.iter().map(|x| x.to_string()).collect(),
        last: entelia_engine::service::now(),
        started: entelia_engine::service::now(),
    };
    svc.sessions.lock().unwrap().insert(s.id.clone(), s.clone());
    s
}

fn rand_id() -> u64 {
    use std::sync::atomic::{AtomicU64, Ordering};
    static N: AtomicU64 = AtomicU64::new(0);
    N.fetch_add(1, Ordering::SeqCst)
}

fn take(svc: &Svc, s: &Session, kinds: &[&str]) -> Vec<Value> {
    svc.tick();
    let k: BTreeSet<String> = kinds.iter().map(|x| x.to_string()).collect();
    svc.take(s, 16, &k).unwrap()
}

fn complete(svc: &Svc, t: &Value, outcome: Value) -> Value {
    svc.complete(t["run"].as_str().unwrap(), &json!({"agent": t["agent"], "step": t["step"], "ep": t["ep"], "credential": t["credential"], "outcome": outcome}))
        .unwrap()
}

fn go(to: &str, action: Value, ctx: Value) -> Value {
    json!({"kind": "transition", "transition": {"to": to, "action": action, "ctx": ctx}})
}

fn finish(result: Value) -> Value {
    json!({"kind": "transition", "transition": {"to": "finish", "action": {"kind": "finish", "result": result}, "ctx": {}}})
}

fn join_all(label: &str) -> Value {
    json!({"kind": "join", "cond": {"comb": "and", "rules": [{"op": "all", "sel": {"label": label}}]}})
}

/// Run an invoke task: write the result object through its grant and report it by reference.
fn run_effect(svc: &Svc, t: &Value, value: Option<Value>) -> Value {
    let body = match value {
        Some(v) => {
            let data = serde_json::to_vec(&v).unwrap();
            let path = t["result"]["grant"]["path"].as_str().unwrap();
            std::fs::create_dir_all(Path::new(path).parent().unwrap()).unwrap();
            std::fs::write(path, &data).unwrap();
            json!({"invocation": t["invocation"], "ep": t["ep"], "credential": t["credential"], "outcome": "ok",
                   "result": {"ref": t["result"]["ref"], "sha256": hex::encode(Sha256::digest(&data))}})
        }
        None => json!({"invocation": t["invocation"], "ep": t["ep"], "credential": t["credential"], "outcome": "fail", "error": {"message": "boom"}}),
    };
    svc.report_result(t["run"].as_str().unwrap(), &body).unwrap()
}

fn read_value(p: &Value) -> Value {
    let path = p["value"]["read"]["path"].as_str().expect("a value by reference");
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn status(svc: &Svc, run: &str) -> String {
    svc.load(run).unwrap().status().to_string()
}

fn publish_basics(svc: &Svc) {
    for e in [
        json!({"kind": "effect", "name": "math:add", "version": "1.0.0", "policy": "read_only"}),
        json!({"kind": "effect", "name": "pay:charge", "version": "1.0.0", "policy": "non_repeatable"}),
    ] {
        svc.publish(&e).unwrap();
    }
    svc.publish(&json!({"kind": "agent", "name": "t:sum", "version": "1.0.0",
        "imports": {"add": {"effect": "math:add", "range": "^1"}}, "start": "plan",
        "states": {"plan": {"to": ["gather"], "uses": {"add": 3}}, "gather": {"to": ["done"]}, "done": {"to": ["finish"]}}}))
    .unwrap();
}

#[test]
fn emit_pending_activation_join_finish() {
    let d = dir("flow");
    let svc = service(&d);
    publish_basics(&svc);
    svc.start(&json!({"agent": "t:sum", "run": "r1", "input": {"pairs": [[1, 2], [3, 4]]}})).unwrap();
    let w = session(&svc, &["t:sum@1.0.0"], &["math:add@1.0.0"]);
    let t = &take(&svc, &w, &["step"])[0];
    assert_eq!(t["state"], "plan");
    let items: Vec<Value> = t["input"]["pairs"].as_array().unwrap().iter().map(|p| json!({"kind": "effect", "import": "add", "args": {"a": p[0], "b": p[1]}})).collect();
    let r = complete(&svc, t, go("gather", json!({"kind": "emit", "label": "jobs", "items": items}), json!({})));
    assert_eq!(r["receipt"], "committed");
    // a repeated complete gets the same answer, changes nothing
    assert_eq!(complete(&svc, t, go("gather", json!({"kind": "go"}), json!({})))["receipt"], "committed");
    // the gather run sees nothing resolved yet: pending
    let t = &take(&svc, &w, &["step"])[0];
    assert_eq!(complete(&svc, t, json!({"kind": "pending"}))["receipt"], "pending");
    assert!(take(&svc, &w, &["step"]).is_empty(), "no run without a new event");
    let inv = take(&svc, &w, &["invoke"]);
    assert_eq!(inv.len(), 2);
    for t in &inv {
        let v = t["args"]["a"].as_i64().unwrap() + t["args"]["b"].as_i64().unwrap();
        run_effect(&svc, t, Some(json!(v)));
    }
    // each resolution is an event: the agent runs again and joins
    let mut joined = false;
    for _ in 0..4 {
        for t in take(&svc, &w, &["step"]) {
            let ps: Vec<&Value> = t["snapshot"]["promises"].as_object().unwrap().values().collect();
            if t["state"] == "gather" && ps.iter().all(|p| p["status"] == "ok") {
                let total: i64 = ps.iter().map(|p| read_value(p).as_i64().unwrap()).sum();
                assert_eq!(complete(&svc, &t, go("done", join_all("jobs"), json!({"total": total})))["receipt"], "committed");
                joined = true;
            } else if t["state"] == "gather" {
                complete(&svc, &t, json!({"kind": "pending"}));
            } else if t["state"] == "done" {
                complete(&svc, &t, finish(t["data"].clone()));
            }
        }
    }
    assert!(joined);
    svc.tick();
    assert_eq!(status(&svc, "r1"), "done");
    assert_eq!(svc.load("r1").unwrap().state.k.agents["r1"].result, Some(json!({"total": 10})));
}

#[test]
fn invalid_transition_faults_and_cont_resumes() {
    let d = dir("invalid");
    let svc = service(&d);
    publish_basics(&svc);
    svc.start(&json!({"agent": "t:sum", "run": "r2", "input": {}})).unwrap();
    let w = session(&svc, &["t:sum@1.0.0"], &[]);
    let t = &take(&svc, &w, &["step"])[0];
    // `plan` may not go to `done`
    assert_eq!(complete(&svc, t, go("done", json!({"kind": "go"}), json!({})))["receipt"], "invalid");
    assert_eq!(status(&svc, "r2"), "attention");
    // a join whose condition does not hold is refused the same way after CONT
    svc.signal("r2", None, "r2", entelia_kernel::exec::Sig::Cont, None).unwrap();
    let t = &take(&svc, &w, &["step"])[0];
    assert_eq!(t["state"], "plan", "the same step again");
    assert_eq!(complete(&svc, t, go("gather", json!({"kind": "emit", "label": "jobs", "items": []}), json!({})))["receipt"], "committed");
}

#[test]
fn lost_effect_worker_retries_repeatable_and_makes_non_repeatable_unknown() {
    let d = dir("lost");
    let svc = service(&d);
    publish_basics(&svc);
    svc.publish(&json!({"kind": "agent", "name": "t:pay", "version": "1.0.0",
        "imports": {"add": {"effect": "math:add", "range": "^1"}, "pay": {"effect": "pay:charge", "range": "^1"}}, "start": "s",
        "states": {"s": {"to": ["w"], "uses": {"add": 1, "pay": 1}}, "w": {"to": ["w"]}}}))
    .unwrap();
    svc.start(&json!({"agent": "t:pay", "run": "r3"})).unwrap();
    let a = session(&svc, &["t:pay@1.0.0"], &[]);
    let t = &take(&svc, &a, &["step"])[0];
    complete(&svc, t, go("w", json!({"kind": "emit", "label": "x", "items": [
        {"kind": "effect", "import": "add", "args": {"a": 1, "b": 1}}, {"kind": "effect", "import": "pay", "args": {"amount": 5}}]}), json!({})));
    let e = session(&svc, &[], &["math:add@1.0.0", "pay:charge@1.0.0"]);
    let inv = take(&svc, &e, &["invoke"]);
    assert_eq!(inv.len(), 2);
    svc.close(&e.id); // the effect worker is lost with both running
    svc.tick();
    let doc = svc.load("r3").unwrap();
    let st: Vec<String> = doc.state.journal.values().map(|i| format!("{:?}", i.st)).collect();
    assert!(st.contains(&"Retry".to_string()) && st.contains(&"Unknown".to_string()), "{st:?}");
    // the non-repeatable one is observed as unknown (the default), the other is handed out again
    let e2 = session(&svc, &[], &["math:add@1.0.0", "pay:charge@1.0.0"]);
    let again = take(&svc, &e2, &["invoke"]);
    assert_eq!(again.len(), 1);
    assert_eq!(again[0]["effect"], "math:add");
    assert_eq!(again[0]["ep"], 2);
    // a report with a wrong credential is refused
    let pay = inv.iter().find(|t| t["effect"] == "pay:charge").unwrap();
    let late = svc.report_result("r3", &json!({"invocation": pay["invocation"], "ep": 1, "credential": "x", "outcome": "fail"}));
    assert!(late.is_err());
    // the lost worker's late report of its (now old) epoch, with its credential: stale, nothing changes
    let add = inv.iter().find(|t| t["effect"] == "math:add").unwrap();
    let late = run_effect(&svc, add, Some(json!(2)));
    assert_eq!(late["status"], "stale");
    let doc = svc.load("r3").unwrap();
    assert!(doc.state.k.proms.values().any(|r| r.obs == entelia_kernel::exec::Obs::Unknown));
}

#[test]
fn restart_keeps_the_run_and_releases_leases_of_workers_that_do_not_return() {
    let d = dir("restart");
    let old = {
        let svc = service(&d);
        publish_basics(&svc);
        svc.start(&json!({"agent": "t:sum", "run": "r4", "input": {}})).unwrap();
        let w = session(&svc, &["t:sum@1.0.0"], &[]);
        let t = take(&svc, &w, &["step"]);
        assert_eq!(t.len(), 1);
        // the engine stops with the step handed out
        w.id
    };
    let svc = service(&d);
    svc.tick();
    assert!(take(&svc, &session(&svc, &["t:sum@1.0.0"], &[]), &["step"]).is_empty(), "the lease is kept during the grace period");
    svc.close(&old); // the old worker does not come back
    svc.tick(); // its lease is released
    let w = session(&svc, &["t:sum@1.0.0"], &[]);
    let t = &take(&svc, &w, &["step"])[0];
    assert_eq!(t["state"], "plan");
    assert_eq!(t["ep"], 2, "a new epoch after the restart");
    assert_eq!(complete(&svc, t, go("gather", json!({"kind": "emit", "label": "jobs", "items": []}), json!({})))["receipt"], "committed");
}

#[test]
fn timers_messages_children_and_failures() {
    let d = dir("kids");
    let svc = service(&d);
    svc.publish(&json!({"kind": "agent", "name": "t:kid", "version": "1.0.0", "start": "k", "states": {"k": {"to": ["finish", "fail"]}}})).unwrap();
    svc.publish(&json!({"kind": "agent", "name": "t:boss", "version": "1.0.0",
        "imports": {"kid": {"agent": "t:kid", "range": "^1"}}, "start": "spawn",
        "states": {"spawn": {"to": ["wait"], "uses": {"kid": 2}}, "wait": {"to": ["wait", "tick", "end"]}, "tick": {"to": ["end"]}, "end": {"to": ["finish"]}}}))
    .unwrap();
    svc.start(&json!({"agent": "t:boss", "run": "r5"})).unwrap();
    let w = session(&svc, &["t:boss@1.0.0", "t:kid@1.0.0"], &[]);
    let t = &take(&svc, &w, &["step"])[0];
    complete(&svc, t, go("wait", json!({"kind": "spawn", "label": "kids", "children": [{"import": "kid", "input": {"n": 1}}, {"import": "kid", "input": {"n": 2}}]}), json!({})));
    // the parent's wait run (pending) and the two children
    let mut saw_fail = false;
    for _ in 0..6 {
        for t in take(&svc, &w, &["step"]) {
            match t["state"].as_str().unwrap() {
                "k" => {
                    let n = t["input"]["n"].as_i64().unwrap();
                    let out = if n == 1 { finish(json!({"n": n})) } else { json!({"kind": "transition", "transition": {"to": "fail", "action": {"kind": "fail", "error": {"why": "two"}}, "ctx": {}}}) };
                    complete(&svc, &t, out);
                }
                "wait" => {
                    let ps: Vec<&Value> = t["snapshot"]["promises"].as_object().unwrap().values().collect();
                    if ps.len() == 2 && ps.iter().all(|p| p["status"] != "pending") {
                        saw_fail = ps.iter().any(|p| p["status"] == "fail" && p["error"]["why"] == "two");
                        assert!(ps.iter().any(|p| p["status"] == "ok" && p["value"]["inline"]["n"] == 1));
                        complete(&svc, &t, go("tick", join_all("kids"), json!({})));
                    } else {
                        complete(&svc, &t, json!({"kind": "pending"}));
                    }
                }
                "tick" => {
                    // a timer of 0 s and a message: both events
                    complete(&svc, &t, go("end", json!({"kind": "emit", "label": "t", "items": [{"kind": "timer", "seconds": 0}]}), json!({})));
                }
                "end" => {
                    let fired = t["snapshot"]["promises"].as_object().unwrap().values().any(|p| p["kind"] == "timer" && p["status"] == "ok");
                    if fired && !t["snapshot"]["messages"].as_array().unwrap().is_empty() {
                        let m = t["snapshot"]["messages"][0]["id"].clone();
                        complete(&svc, &t, json!({"kind": "transition", "transition": {"to": "finish", "action": {"kind": "finish", "result": "ok"}, "ctx": {}, "consume": [m]}}));
                    } else {
                        if fired {
                            svc.signal("r5", None, "r5", entelia_kernel::exec::Sig::Usr, Some(json!("hello"))).unwrap();
                        }
                        complete(&svc, &t, json!({"kind": "pending"}));
                    }
                }
                _ => panic!("unexpected state"),
            }
        }
    }
    svc.tick();
    assert!(saw_fail, "a failed child reaches its parent as fail(error)");
    assert_eq!(status(&svc, "r5"), "done");
}


#[test]
fn a_resent_stale_report_leaves_the_next_lease_alone() {
    let d = dir("resend");
    let svc = service(&d);
    publish_basics(&svc);
    svc.start(&json!({"agent": "t:sum", "run": "r6", "input": {}})).unwrap();
    let w = session(&svc, &["t:sum@1.0.0"], &["math:add@1.0.0"]);
    let t1 = take(&svc, &w, &["step"])[0].clone();
    let out = go("gather", json!({"kind": "emit", "label": "jobs", "items": [{"kind": "effect", "import": "add", "args": {"a": 1, "b": 1}}]}), json!({}));
    assert_eq!(complete(&svc, &t1, out.clone())["receipt"], "committed");
    let t2 = take(&svc, &w, &["step"])[0].clone(); // the next run, a new lease
    // the first worker resends its report (its answer was lost): the first answer, nothing else
    let again = complete(&svc, &t1, out);
    assert_eq!(again["receipt"], "committed");
    assert_eq!(again["ids"].as_array().unwrap().len(), 1, "the ids are answered again");
    // the next run's worker can still report
    assert_eq!(complete(&svc, &t2, json!({"kind": "pending"}))["receipt"], "pending");
}

#[test]
fn results_need_the_epochs_credential_and_object() {
    let d = dir("forge");
    let svc = service(&d);
    publish_basics(&svc);
    svc.start(&json!({"agent": "t:sum", "run": "r7", "input": {}})).unwrap();
    let w = session(&svc, &["t:sum@1.0.0"], &["math:add@1.0.0"]);
    let t = &take(&svc, &w, &["step"])[0];
    complete(&svc, t, go("gather", json!({"kind": "emit", "label": "jobs", "items": [{"kind": "effect", "import": "add", "args": {"a": 1, "b": 1}}]}), json!({})));
    let inv = &take(&svc, &w, &["invoke"])[0];
    // a guessed path without the credential is refused
    let forged = svc.report_result("r7", &json!({"invocation": inv["invocation"], "ep": inv["ep"], "credential": "guess", "outcome": "ok",
                                                "result": {"ref": inv["result"]["ref"], "sha256": "00"}}));
    assert!(forged.is_err());
    // a wrong sha256 is refused
    let path = inv["result"]["grant"]["path"].as_str().unwrap();
    std::fs::create_dir_all(Path::new(path).parent().unwrap()).unwrap();
    std::fs::write(path, b"2").unwrap();
    let bad = svc.report_result("r7", &json!({"invocation": inv["invocation"], "ep": inv["ep"], "credential": inv["credential"], "outcome": "ok",
                                             "result": {"ref": inv["result"]["ref"], "sha256": "00"}}));
    assert!(bad.is_err());
    // the real report, twice: the second gets the first answer
    let a = run_effect(&svc, inv, Some(json!(2)));
    let b = run_effect(&svc, inv, Some(json!(2)));
    assert_eq!(a["recorded"], true);
    assert_eq!(a, b);
    // an outcome that is not ok or fail is refused
    assert!(svc.report_result("r7", &json!({"invocation": inv["invocation"], "ep": inv["ep"], "credential": inv["credential"], "outcome": "OK"})).is_err());
}

#[test]
fn reconciled_needs_the_tasks_credential() {
    let d = dir("reconcile");
    let svc = service(&d);
    svc.publish(&json!({"kind": "effect", "name": "pay:charge", "version": "2.0.0", "policy": "non_repeatable", "reconcile": true})).unwrap();
    svc.publish(&json!({"kind": "agent", "name": "t:rec", "version": "1.0.0", "imports": {"pay": {"effect": "pay:charge", "range": "^2"}},
        "start": "s", "states": {"s": {"to": ["w"], "uses": {"pay": 1}}, "w": {"to": ["w"]}}})).unwrap();
    svc.start(&json!({"agent": "t:rec", "run": "r8"})).unwrap();
    let a = session(&svc, &["t:rec@1.0.0"], &[]);
    let t = &take(&svc, &a, &["step"])[0];
    complete(&svc, t, go("w", json!({"kind": "emit", "label": "x", "items": [{"kind": "effect", "import": "pay", "args": {"n": 1}}]}), json!({})));
    let e = session(&svc, &[], &["pay:charge@2.0.0"]);
    assert_eq!(take(&svc, &e, &["invoke"]).len(), 1);
    svc.close(&e.id);
    svc.tick(); // lost: Unknown
    let e2 = session(&svc, &[], &["pay:charge@2.0.0"]);
    let rec = take(&svc, &e2, &["reconcile"]);
    assert_eq!(rec.len(), 1);
    let pid = rec[0]["invocation"].clone();
    assert!(svc.reconciled("r8", &json!({"invocation": pid, "credential": "guess", "answer": {"absent": true}})).is_err());
    assert!(svc.reconciled("r8", &json!({"invocation": pid, "credential": rec[0]["credential"], "answer": {}})).is_err());
    assert_eq!(svc.reconciled("r8", &json!({"invocation": pid, "credential": rec[0]["credential"], "answer": {"absent": true}})).unwrap()["recorded"], true);
    let doc = svc.load("r8").unwrap();
    assert_eq!(format!("{:?}", doc.state.journal.values().next().unwrap().st), "Absent");
}

#[test]
fn a_worker_reconnecting_after_a_restart_keeps_its_leases_and_beats_renew_them() {
    let d = dir("grace");
    let (inv, cred, sid) = {
        let svc = service(&d);
        publish_basics(&svc);
        svc.start(&json!({"agent": "t:pay2", "run": "r9"})).ok();
        svc.publish(&json!({"kind": "agent", "name": "t:pay2", "version": "1.0.0", "imports": {"pay": {"effect": "pay:charge", "range": "^1"}},
            "start": "s", "states": {"s": {"to": ["w"], "uses": {"pay": 1}}, "w": {"to": ["w"]}}})).unwrap();
        svc.start(&json!({"agent": "t:pay2", "run": "r9"})).unwrap();
        let a = session(&svc, &["t:pay2@1.0.0"], &[]);
        let t = &take(&svc, &a, &["step"])[0];
        complete(&svc, t, go("w", json!({"kind": "emit", "label": "x", "items": [{"kind": "effect", "import": "pay", "args": {"n": 1}}]}), json!({})));
        let e = session(&svc, &[], &["pay:charge@1.0.0"]);
        let inv = take(&svc, &e, &["invoke"])[0].clone();
        (inv.clone(), inv["credential"].clone(), e.id.clone())
    };
    // the engine restarts; within the grace period nothing is given up
    let svc = service(&d);
    svc.tick();
    let doc = svc.load("r9").unwrap();
    assert!(doc.state.journal.values().all(|i| format!("{:?}", i.st) == "Running"), "not given up during the grace period");
    // the worker reconnects under a new session and beats: the lease moves to it and is renewed
    let e = session(&svc, &[], &["pay:charge@1.0.0"]);
    let b = svc.beat(&e.id, &[json!({"run": "r9", "invocation": inv["invocation"], "credential": cred})]).unwrap();
    assert!(b["drop"].as_array().unwrap().is_empty());
    let doc = svc.load("r9").unwrap();
    assert!(doc.invs.values().all(|l| l.session == e.id));
    let _ = sid;
    // and it reports normally
    assert_eq!(run_effect(&svc, &inv, Some(json!("charged")))["recorded"], true);
}

#[test]
fn a_selection_by_ids_is_checked_never_emptied() {
    let d = dir("ids");
    let svc = service(&d);
    publish_basics(&svc);
    let w = session(&svc, &["t:sum@1.0.0"], &["math:add@1.0.0"]);
    let join_ids = |label: Value, ids: Value| json!({"kind": "join", "cond": {"comb": "and", "rules": [{"op": "all", "sel": {"label": label, "ids": ids}}]}});
    for (run, label, ids, want) in [
        ("i1", json!(null), json!(["i1/0.1", "i1/0.2"]), "committed"), // ids alone
        ("i2", json!("jobs"), json!(["i2/0.1", "i2/9.9"]), "invalid"), // an id that does not exist
        ("i3", json!(null), json!(["i1/0.1"]), "invalid"),             // another run's promise
        ("i4", json!(null), json!([]), "invalid"),                     // no label and no id: names nothing
        ("i5", json!("jobs"), json!([]), "committed"),                 // a label narrowed to nothing: All of nothing
    ] {
        svc.start(&json!({"agent": "t:sum", "run": run, "input": {}})).unwrap();
        let mine = |kind: &str| take(&svc, &w, &[kind]).into_iter().filter(|t| t["run"] == run).collect::<Vec<Value>>();
        let t = &mine("step")[0];
        let items = json!([{"kind": "effect", "import": "add", "args": {"a": 1}}, {"kind": "effect", "import": "add", "args": {"a": 2}}]);
        assert_eq!(complete(&svc, t, go("gather", json!({"kind": "emit", "label": "jobs", "items": items}), json!({})))["receipt"], "committed");
        let entered = &mine("step")[0]; // gather runs on entry: nothing resolved yet
        assert_eq!(complete(&svc, entered, json!({"kind": "pending"}))["receipt"], "pending");
        for inv in mine("invoke") {
            run_effect(&svc, &inv, Some(json!(1)));
        }
        let t = &mine("step")[0];
        let got = complete(&svc, t, go("done", join_ids(label, ids), json!({})));
        assert_eq!(got["receipt"], want, "{run}: {got}");
    }
}

#[test]
fn the_workspace_chain_never_widens() {
    let d = dir("wschain");
    let svc = service(&d);
    svc.publish(&json!({"kind": "effect", "name": "fs:write", "version": "1.0.0", "policy": "idempotent", "workspace": "write"})).unwrap();
    let agent = |name: &str, ws: &str, imports: Value| {
        json!({"kind": "agent", "name": name, "version": "1.0.0", "workspace": ws, "imports": imports, "start": "s",
               "states": {"s": {"to": ["finish"]}}})
    };
    let bad = svc.publish(&json!({"kind": "effect", "name": "fs:odd", "version": "1.0.0", "policy": "read_only", "workspace": "Write"}));
    assert!(bad.is_err(), "an unknown workspace access is refused at publish");
    let writes = json!({"w": {"effect": "fs:write", "range": "^1"}});
    svc.publish(&agent("t:reader", "read", writes.clone())).unwrap(); // imports more than it allows
    svc.publish(&agent("t:writer", "write", writes)).unwrap();
    svc.publish(&agent("t:narrow", "read", json!({"c": {"agent": "t:writer", "range": "^1"}}))).unwrap(); // a child wider than its parent
    svc.publish(&agent("t:wide", "write", json!({"c": {"agent": "t:writer", "range": "^1"}}))).unwrap();
    for (a, ok) in [("t:reader", false), ("t:narrow", false), ("t:writer", true), ("t:wide", true)] {
        let got = svc.start(&json!({"agent": a, "run": format!("w-{}", &a[2..]), "input": {}}));
        assert_eq!(got.is_ok(), ok, "{a}");
        if let Err(f) = got {
            assert_eq!((f.status, &*f.code), (409, "workspace"), "{a}: {}", f.message);
        }
    }
}
