//! Without an engine: canonical definitions (the same bytes as the Python SDK's) and the context.

mod common;

use entelia_sdk::{all, any, call, first, quorum, AgentDef, Context, Selection, StateDecl, TransitionError, FINISH};
use serde_json::{json, Value};
use std::collections::HashMap;

/// Expected canonical forms and digests, generated from the Python SDK (sdk/python/tests/demo.py:
/// `Agent.definition()` and `definition_of(effect).definition()` through `entelia.protocol.canonical`).
const EXPECTED: &[(&str, &str, &str)] = &[
    (
        "demo:add",
        r#"{"description":"Adds its two inputs with one effect call.","imports":{"plus":{"effect":"math:add","range":"^1"}},"input_schema":null,"kind":"agent","name":"demo:add","start":"add","states":{"add":{"to":["done"],"uses":{"plus":1}},"done":{"to":["finish","fail"],"uses":{}}},"version":"1.0.0","workspace":"none"}"#,
        "sha256:5655eb8a49c2aaf1872161224540b70acce68247e597a5ac29d7392163b01367",
    ),
    (
        "demo:total",
        r#"{"description":"Spawns two adders, joins both, asks for a factor, and multiplies.","imports":{"adder":{"agent":"demo:add","range":"^1"},"ask":{"effect":"human:ask","range":"^1"}},"input_schema":null,"kind":"agent","name":"demo:total","start":"split","states":{"gather":{"to":["scale"],"uses":{}},"multiply":{"to":["finish"],"uses":{}},"scale":{"to":["multiply"],"uses":{"ask":1}},"split":{"to":["gather"],"uses":{"adder":2}}},"version":"1.0.0","workspace":"none"}"#,
        "sha256:f94b8f106ba8769b6373b6393bc6e22ec401f715bfb8c2fc44e64b596d01a7b9",
    ),
    (
        "demo:race",
        r#"{"description":"First of three adders wins; a timer bounds the wait; the losers are cancelled.","imports":{"plus":{"effect":"math:add","range":"^1"}},"input_schema":null,"kind":"agent","name":"demo:race","start":"go","states":{"arm":{"to":["wait"],"uses":{}},"go":{"to":["arm"],"uses":{"plus":3}},"late":{"to":["fail"],"uses":{}},"take":{"to":["finish"],"uses":{}},"wait":{"to":["take","late"],"uses":{}}},"version":"1.0.0","workspace":"none"}"#,
        "sha256:d17ecd67df2418ff08fe394b4572b226aed2b96c9da7f22513d38466feee8923",
    ),
    (
        "math:add",
        r#"{"description":"Add two numbers.","input_schema":{"properties":{"a":{"title":"A","type":"number"},"b":{"title":"B","type":"number"}},"required":["a","b"],"type":"object"},"kind":"effect","name":"math:add","output_schema":{"type":"number"},"policy":"read_only","reconcile":false,"timeout":60,"version":"1.0.0","workspace":"none"}"#,
        "sha256:4915fdfdca1a0b7f81cf50692a481a6fb207d1bd79f838694e9169529caf7cee",
    ),
    (
        "files:note",
        r#"{"description":"Write a file in the run's workspace.","input_schema":{"properties":{"path":{"title":"Path","type":"string"},"text":{"title":"Text","type":"string"}},"required":["path","text"],"type":"object"},"kind":"effect","name":"files:note","output_schema":{"type":"string"},"policy":"idempotent","reconcile":false,"timeout":60,"version":"1.0.0","workspace":"write"}"#,
        "sha256:040a625025f0baa0113cf19b3b7974826393d84ca50f1c1c0946545ab1ed2993",
    ),
    (
        "demo:fail",
        r#"{"description":"","input_schema":{"properties":{"why":{"title":"Why","type":"string"}},"required":["why"],"type":"object"},"kind":"effect","name":"demo:fail","output_schema":{"type":"string"},"policy":"read_only","reconcile":false,"timeout":60,"version":"1.0.0","workspace":"none"}"#,
        "sha256:d360559db556201ae8820b5a570c42b806782f2046072e482b0181a983082f26",
    ),
];

/// (name, canonical, digest) of every demo definition built in Rust.
fn built() -> Vec<(String, String, String)> {
    let mut out: Vec<(String, String, String)> =
        [common::adder(), common::total(), common::race()].iter().map(|a| (a.name.clone(), a.canonical(), a.digest())).collect();
    out.extend([common::add(), common::note(), common::fail()].iter().map(|e| (e.name.clone(), e.canonical(), e.digest())));
    out
}

#[test]
fn definitions_are_the_python_sdks_bytes() {
    let built = built();
    for (name, canonical, digest) in EXPECTED {
        let (_, c, d) = built.iter().find(|(n, _, _)| n == name).unwrap_or_else(|| panic!("{name} is built"));
        assert_eq!(c, canonical, "{name}");
        assert_eq!(d, digest, "{name}");
    }
}

/// The shared fixture of every SDK (sdk/fixtures/definitions.json), when it is there.
#[test]
fn definitions_match_the_shared_fixture() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../fixtures/definitions.json");
    let Ok(text) = std::fs::read_to_string(&path) else {
        eprintln!("skipped: no {}", path.display());
        return;
    };
    let doc: Value = serde_json::from_str(&text).expect("the fixture is JSON");
    let entries: Vec<Value> = match &doc {
        Value::Array(a) => a.clone(),
        Value::Object(o) if o.get("definitions").is_some_and(Value::is_array) => o["definitions"].as_array().cloned().unwrap_or_default(),
        Value::Object(o) => o.values().cloned().collect(),
        _ => vec![],
    };
    let built = built();
    let mut checked = 0;
    for e in entries {
        let name = e["definition"]["name"].as_str().unwrap_or("");
        let Some((_, c, d)) = built.iter().find(|(n, _, _)| n == name) else { continue };
        assert_eq!(Some(c.as_str()), e["canonical"].as_str(), "{name}");
        assert_eq!(Some(d.as_str()), e["digest"].as_str(), "{name}");
        assert_eq!(&entelia_sdk::canonical(&e["definition"]), c, "{name}");
        checked += 1;
    }
    assert!(checked > 0, "the fixture names none of the demo definitions");
}

#[test]
fn a_definition_declares_only_what_may_happen() {
    let d = common::total().definition();
    assert_eq!(d["start"], "split");
    assert_eq!(d["states"]["split"], json!({"to": ["gather"], "uses": {"adder": 2}}));
    assert_eq!(d["imports"], json!({"adder": {"agent": "demo:add", "range": "^1"}, "ask": {"effect": "human:ask", "range": "^1"}}));
}

#[test]
fn a_definition_that_breaks_the_rules_is_refused() {
    let noop = |ctx: &mut Context| Ok(ctx.pending());
    let two_starts = AgentDef::new("x:y", "1.0.0").state("a", StateDecl::start().to([FINISH]), noop).state("b", StateDecl::start().to([FINISH]), noop);
    assert!(two_starts.try_definition().is_err());
    let reserved = AgentDef::new("x:y", "1.0.0").state("finish", StateDecl::start().to([FINISH]), noop);
    assert!(reserved.try_definition().is_err());
    let nowhere = AgentDef::new("x:y", "1.0.0").state("a", StateDecl::start().to(["b"]), noop);
    assert!(nowhere.try_definition().is_err());
    let no_import = AgentDef::new("x:y", "1.0.0").state("a", StateDecl::start().to([FINISH]).uses("web", 1), noop);
    assert!(no_import.try_definition().is_err());
}

fn task(promises: Value) -> Value {
    json!({"run": "r", "agent": "r", "state": "s", "step": 3, "input": {}, "data": {"k": 1},
           "declaration": {"to": ["next"], "uses": {"plus": 2}},
           "snapshot": {"seq": 1, "promises": promises, "messages": [{"id": "r#1", "body": "hi"}]}})
}

#[test]
fn the_context_checks_the_declaration_and_joins() {
    let ps = json!({
        "r/1.0": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 1}, "rs": 2, "joined": null},
        "r/1.1": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 2}, "rs": 1, "joined": null},
        "r/1.2": {"kind": "effect", "status": "pending", "label": "x", "rs": 0, "joined": null},
    });
    let ctx = Context::new(task(ps), HashMap::new());
    assert!(!ctx.joinable(&all("x")));
    assert_eq!(ctx.evaluate(&first("x")), (true, vec!["r/1.1".to_string()])); // resolved earliest
    assert_eq!(ctx.evaluate(&quorum(2, "x")), (true, vec!["r/1.1".to_string(), "r/1.0".to_string()]));
    assert_eq!(ctx.evaluate(&any("x")), (true, vec!["r/1.0".to_string(), "r/1.1".to_string()]));
    assert!(!ctx.joinable(&(all("x") & first("x"))));
    assert!(ctx.joinable(&(all("x") | first("x"))));
    assert!((all("x") & first("x")).or(any("x")).is_err()); // conditions are flat
    let t = ctx.join(&first("x"), "next").unwrap();
    assert_eq!(
        t.body,
        json!({"kind": "transition", "transition": {"to": "next", "ctx": {"k": 1}, "consume": [], "action": {"kind": "join", "cond": {"comb": "and", "rules": [
            {"op": "first", "sel": {"label": "x", "kind": null, "joined": "any", "ids": null}}]}}}})
    );
    assert!(matches!(ctx.go("elsewhere"), Err(TransitionError(_))));
    assert!(ctx.emit(vec![call("plus", json!({"a": 1, "b": 2})); 3], "y", "next").is_err()); // three of at most two
    assert!(ctx.emit([call("other", json!({}))], "y", "next").is_err()); // not declared
    assert!(ctx.join(&all("x"), "next").is_err()); // does not hold
    assert_eq!(ctx.promises("x").unjoined().resolved().ids(), vec!["r/1.0", "r/1.1"]);
    assert_eq!(ctx.promises("x").values(), vec![json!(1), json!(2), Value::Null]);
}

#[test]
fn a_join_records_only_the_members_not_joined_before() {
    let ps = json!({
        "r/1.0": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 1}, "rs": 1, "joined": 2},
        "r/1.1": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 2}, "rs": 2, "joined": null},
        "r/1.2": {"kind": "effect", "status": "ok", "label": "x", "value": {"inline": 3}, "rs": 3, "joined": null},
    });
    let ctx = Context::new(task(ps), HashMap::new());
    // the rule picks among all members (the joined r/1.0 is earliest), then the joined are left out
    assert_eq!(ctx.evaluate(&first("x")), (true, vec![]));
    assert_eq!(ctx.evaluate(&quorum(2, "x")), (true, vec!["r/1.1".to_string()]));
    assert_eq!(ctx.evaluate(&all("x")), (true, vec!["r/1.1".to_string(), "r/1.2".to_string()]));
    assert!(ctx.joinable(&first("x")));
}

#[test]
fn transitions_have_the_wire_bodies_of_every_sdk() {
    let mut ctx = Context::new(task(json!({})), HashMap::new());
    ctx.declaration = json!({"to": ["next", "finish", "fail"], "uses": {"plus": 2, "kid": 1}});
    ctx.data.insert("n".into(), json!(2));
    let emit = ctx.emit([call("plus", json!({"a": 1})), entelia_sdk::timer(1.5), entelia_sdk::timer(30.0)], "l", "next").unwrap();
    assert_eq!(
        emit.body["transition"]["action"],
        json!({"kind": "emit", "label": "l", "items": [{"kind": "effect", "import": "plus", "args": {"a": 1}},
                                                       {"kind": "timer", "seconds": 1.5}, {"kind": "timer", "seconds": 30}]})
    );
    assert_eq!(emit.body["transition"]["ctx"], json!({"k": 1, "n": 2}));
    let spawn = ctx.spawn([entelia_sdk::child("kid", json!({"q": 1}))], "kids", "next").unwrap();
    assert_eq!(spawn.body["transition"]["action"], json!({"kind": "spawn", "label": "kids", "children": [{"import": "kid", "input": {"q": 1}}]}));
    let narrowed = Selection { ids: Some(vec!["r/10.0".into(), "r/2.0".into()]), ..Selection::new("kids") };
    let cancel = ctx.cancel(narrowed, "next").unwrap();
    assert_eq!(cancel.body["transition"]["action"]["sel"], json!({"label": "kids", "kind": null, "joined": "any", "ids": ["r/2.0", "r/10.0"]}));
    let signal = ctx.signal(ctx.promises("kids").children().unjoined(), "TERM", "next").unwrap();
    assert_eq!(signal.body["transition"]["action"], json!({"kind": "signal", "sig": "TERM", "sel": {"label": "kids", "kind": "child", "joined": "unjoined", "ids": null}}));
    assert!(ctx.signal("kids", "HUP", "next").is_err());
    let quorum = ctx.join(&quorum(1, "none"), "next");
    assert!(quorum.is_err());
    assert_eq!(ctx.drop("kids", "next").unwrap().body["transition"]["action"]["kind"], "drop");
    assert_eq!(ctx.finish(json!({"r": 1})).unwrap().body["transition"]["action"], json!({"kind": "finish", "result": {"r": 1}}));
    let consumed = ctx.fail(json!("no")).unwrap().consume([ctx.messages[0].clone()]);
    assert_eq!(consumed.body["transition"]["to"], "fail");
    assert_eq!(consumed.body["transition"]["consume"], json!(["r#1"]));
    assert_eq!(ctx.pending().body, json!({"kind": "pending"}));
    assert_eq!(quorum_wire(), json!({"op": "quorum", "n": 2, "sel": {"label": "x", "kind": null, "joined": "any", "ids": null}}));
}

fn quorum_wire() -> Value {
    quorum(2, "x").rules[0].wire()
}

/// sdk/fixtures/canonical.json: numbers as ECMAScript writes them, keys by UTF-16 code units.
#[test]
fn canonical_json_matches_the_shared_fixture() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../fixtures/canonical.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).expect("the fixture")).expect("JSON");
    for case in doc["cases"].as_array().expect("cases") {
        let given: Value = serde_json::from_str(case["json"].as_str().unwrap()).expect("a case is JSON");
        assert_eq!(entelia_sdk::canonical(&given), case["canonical"].as_str().unwrap(), "{}", case["json"]);
    }
}

#[test]
fn ids_select_across_labels_and_results_are_promise_views() {
    let ps = json!({
        "r/1.1": {"kind": "effect", "status": "ok", "label": "a", "value": {"inline": 1}, "rs": 2, "joined": 3},
        "r/1.2": {"kind": "effect", "status": "fail", "label": "a", "error": {"class": "x"}, "rs": 3, "joined": 3},
        "r/2.1": {"kind": "timer", "status": "ok", "label": "b", "rs": 4, "joined": null},
    });
    let mut t = task(ps);
    t["snapshot"]["events"] = json!([{"kind": "resolved", "promise": "r/2.1", "status": "ok", "seq": 4}]);
    let ctx = Context::new(t, HashMap::new());
    assert!(ctx.promises_by_ids(["r/1.2", "r/9.9"]).is_err(), "an id the run cannot see is an error");
    let both = ctx.promises_by_ids(["r/2.1", "r/1.2"]).unwrap();
    let wire = json!({"label": null, "kind": null, "joined": "any", "ids": ["r/1.2", "r/2.1"]});
    assert_eq!(both.selection().wire(), wire);
    assert_eq!(Selection::ids(["r/2.1", "r/1.2"]).wire(), wire);
    assert_eq!(ctx.evaluate(&all(&both)), (true, vec!["r/2.1".to_string()])); // r/1.2 was joined before
    let cancel = ctx.cancel(&both, "next").unwrap();
    assert_eq!(cancel.body["transition"]["action"], json!({"kind": "cancel", "sel": wire}));
    assert!(ctx.all_promises().try_selection().is_err()); // neither a label nor ids
    let rs = ctx.results("a");
    assert_eq!(rs.iter().filter(|r| r.ok()).map(|r| r.value.clone()).collect::<Vec<_>>(), vec![json!(1)]);
    assert_eq!(rs.iter().filter(|r| !r.ok()).map(|r| r.error.clone()).collect::<Vec<_>>(), vec![json!({"class": "x"})]);
    assert_eq!(ctx.events, vec![json!({"kind": "resolved", "promise": "r/2.1", "status": "ok", "seq": 4})]);
    assert!(Context::new(task(json!({})), HashMap::new()).events.is_empty());
}
