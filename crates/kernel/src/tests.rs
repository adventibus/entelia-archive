use super::*;

fn spawn_join() -> Transition {
    Transition {
        wait: Some(obj(json!({"kind": "join", "children": ["a"], "on_fault": "decide"}))),
        then: Some("after".into()),
        spawns: vec![("a".into(), "worker".into(), obj(json!({"n": 1})))],
        ..Default::default()
    }
}

#[test]
fn a_spawn_and_a_join_make_an_intent_and_a_reason() {
    let r = Record::new("r1", "parent", "start");
    let out = apply_transition(&r, &spawn_join(), 10.0).unwrap();
    assert_eq!(out.step, 1);
    assert_eq!(out.state, "after");
    assert_eq!(out.children["a"], json!("r1/a"));
    assert_eq!(out.intents[0]["kind"], json!("spawn"));
    assert_eq!(out.reasons[0]["kind"], json!("join"));
    assert!(!is_runnable(&out, None, 11.0));
}

#[test]
fn a_faulted_child_wakes_the_parent_in_its_fault_state() {
    let r = Record::new("r1", "parent", "start");
    let waiting = apply_transition(&r, &spawn_join(), 0.0).unwrap();
    let mut views = BTreeMap::new();
    views.insert("a".into(), ChildView { status: "active".into(), fault: Some("boom".into()) });
    let woke = resolve_wait(&waiting, &views, 1.0);
    assert_eq!(woke.state, "decide");
    assert_eq!(woke.wake.as_ref().unwrap()["by"], json!("fault"));
    views.insert("a".into(), ChildView { status: "succeeded".into(), fault: None });
    let joined = resolve_wait(&waiting, &views, 1.0);
    assert_eq!(joined.state, "after");
    assert_eq!(joined.wake.as_ref().unwrap()["by"], json!("children"));
}

#[test]
fn an_answer_is_checked_against_its_question() {
    let r = Record::new("q1", "asker", "ask");
    let t = Transition {
        wait: Some(obj(json!({"kind": "answer", "name": "approve", "question": "ok?",
                              "schema": {"enum": ["yes", "no"]}}))),
        then: Some("after".into()),
        ..Default::default()
    };
    let asked = apply_transition(&r, &t, 0.0).unwrap();
    let qid = "q1/0/ask/question/approve";
    assert!(apply_answer(&asked, qid, &json!("maybe"), "person").is_err());
    let answered = apply_answer(&asked, qid, &json!("yes"), "person").unwrap();
    assert_eq!(answered.wake.unwrap()["answer"], json!("yes"));
    assert!(apply_answer(&asked, "other", &json!("yes"), "person").is_err());
}

#[test]
fn signals_change_the_lifecycle() {
    let r = Record::new("s1", "a", "start");
    let stopped = apply_signal(&r, &json!("STOP")).unwrap();
    assert!(stopped.reason("stopped").is_some());
    assert!(apply_signal(&stopped, &json!("CONT")).unwrap().reasons.is_empty());
    assert_eq!(apply_signal(&r, &json!("KILL")).unwrap().status, "terminated");
    let mailed = apply_signal(&r, &json!(["USR", "hi"])).unwrap();
    assert_eq!(mailed.mailbox[0]["message"], json!("hi"));
    assert!(signal_problem(&json!("NOPE")).is_some());
}

#[test]
fn done_ends_and_a_fault_suspends() {
    let r = Record::new("d1", "a", "start");
    let t = Transition { done: true, ..Default::default() };
    assert_eq!(apply_transition(&r, &t, 0.0).unwrap().status, "succeeded");
    let faulted = apply_fault(&r, "boom").unwrap();
    assert_eq!(faulted.error.as_deref(), Some("boom"));
    assert!(apply_transition(&faulted, &t, 0.0).is_err());
}

#[test]
fn a_record_keeps_the_python_field_order() {
    let r = Record::new("o1", "a", "start");
    let keys: Vec<String> = match r.to_value() {
        Value::Object(map) => map.keys().cloned().collect(),
        _ => vec![],
    };
    assert_eq!(keys.first().map(String::as_str), Some("id"));
    assert_eq!(keys.last().map(String::as_str), Some("undelivered"));
    assert_eq!(keys.len(), 29);
}
