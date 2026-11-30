//! Definitions (docs/plans/0.0.5.md §2): publishing, compiling, and linking at run start.
//!
//! An agent definition declares, per state, the states it may go to and the imports it may start
//! (`to`, `uses`); the engine compiles it to the kernel's `Def` and refuses it with every problem at
//! once. An effect definition declares its policy. Publishing stores both, immutable per
//! (kind, name, version); serving is a worker session's business.

use crate::versions;
use entelia_kernel::exec::{Def, Import, StateDecl, Target};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

use super::exec::{EffectInfo, Policy};

/// Canonical JSON (RFC 8785, JCS): no whitespace, object keys sorted by their UTF-16 code units,
/// numbers as ECMAScript writes them (`1`, `0.5`, `1e-7`, `1e+21`) — the same bytes in every SDK.
pub fn canonical(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort_by_cached_key(|k| k.encode_utf16().collect::<Vec<u16>>());
            let parts: Vec<String> = keys.iter().map(|k| format!("{}:{}", Value::String((*k).clone()), canonical(&m[*k]))).collect();
            format!("{{{}}}", parts.join(","))
        }
        Value::Array(a) => format!("[{}]", a.iter().map(canonical).collect::<Vec<_>>().join(",")),
        Value::Number(n) => number(n),
        _ => v.to_string(),
    }
}

/// A JSON number as ECMAScript's `Number.prototype.toString` writes the double it denotes.
pub fn number(n: &serde_json::Number) -> String {
    const SAFE: f64 = 9007199254740992.0;
    if let Some(i) = n.as_i64() {
        if (i as f64).abs() < SAFE {
            return i.to_string();
        }
    }
    es_number(n.as_f64().unwrap_or(0.0))
}

fn es_number(f: f64) -> String {
    if f == 0.0 || !f.is_finite() {
        return "0".into();
    }
    if f < 0.0 {
        return format!("-{}", es_number(-f));
    }
    // the shortest digits that round-trip, and the exponent: f = 0.d1d2..dk × 10^n
    let sci = format!("{f:e}");
    let (mantissa, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let all: String = mantissa.chars().filter(|c| *c != '.').collect();
    let digits = match all.trim_end_matches('0') {
        "" => "0",
        d => d,
    };
    let k = digits.len() as i32;
    let n = exp.parse::<i32>().unwrap_or(0) + 1;
    if k <= n && n <= 21 {
        format!("{digits}{}", "0".repeat((n - k) as usize))
    } else if 0 < n && n <= 21 {
        format!("{}.{}", &digits[..n as usize], &digits[n as usize..])
    } else if -6 < n && n <= 0 {
        format!("0.{}{digits}", "0".repeat((-n) as usize))
    } else {
        let e = n - 1;
        let sign = if e < 0 { "-" } else { "+" };
        if k == 1 {
            format!("{digits}e{sign}{}", e.abs())
        } else {
            format!("{}.{}e{sign}{}", &digits[..1], &digits[1..], e.abs())
        }
    }
}

#[cfg(test)]
mod canonical_tests {
    use super::*;

    #[test]
    fn numbers_and_keys_follow_ecmascript() {
        let cases = [
            ("1", "1"), ("2.0", "2"), ("-0.0", "0"), ("0.1", "0.1"), ("0.5", "0.5"), ("1e-7", "1e-7"),
            ("0.000001", "0.000001"), ("1e-6", "0.000001"), ("1e20", "100000000000000000000"), ("1e21", "1e+21"),
            ("123.456", "123.456"), ("1000000000000000.5", "1000000000000000.5"), ("1.5e300", "1.5e+300"),
            ("18446744073709551616", "18446744073709552000"), ("-1e-7", "-1e-7"), ("9007199254740993", "9007199254740992"),
        ];
        for (given, want) in cases {
            let v: Value = serde_json::from_str(given).unwrap();
            assert_eq!(canonical(&v), want, "{given}");
        }
        let v: Value = serde_json::from_str(r#"{"\ufb01":1,"\ud83d\ude00":2,"b":3,"a":4}"#).unwrap();
        assert_eq!(canonical(&v), "{\"a\":4,\"b\":3,\"😀\":2,\"ﬁ\":1}");
    }
}

/// `sha256:<hex>` of the canonical form without the `digest` field.
pub fn digest(def: &Value) -> String {
    let mut d = def.clone();
    if let Some(m) = d.as_object_mut() {
        m.remove("digest");
    }
    format!("sha256:{}", hex::encode(Sha256::digest(canonical(&d).as_bytes())))
}

pub fn id_of(name: &str, version: &str) -> String {
    format!("{name}@{version}")
}

fn names_ok(n: &str) -> bool {
    !n.is_empty() && n.len() <= 128 && n.chars().all(|c| c.is_ascii_alphanumeric() || "._:-".contains(c))
}

/// Compile an agent definition: the kernel `Def` (imports not yet linked: agent imports name a
/// definition *name* and a range) and the list of problems (empty if it compiles).
pub fn compile_agent(d: &Value) -> (Option<Def>, Vec<String>) {
    let mut problems = vec![];
    let name = d["name"].as_str().unwrap_or("");
    if !names_ok(name) {
        problems.push(format!("name {name:?} is not a valid name"));
    }
    if versions::parse(d["version"].as_str().unwrap_or("")).is_err() {
        problems.push(format!("version {:?} is not a version", d["version"]));
    }
    let mut imports = BTreeMap::new();
    if let Some(m) = d["imports"].as_object() {
        for (alias, spec) in m {
            if let Some(e) = spec["effect"].as_str() {
                imports.insert(alias.clone(), Import::Effect { effect: e.into() });
            } else if let Some(a) = spec["agent"].as_str() {
                imports.insert(alias.clone(), Import::Agent { def: a.into() });
            } else {
                problems.push(format!("imports.{alias}: names neither an effect nor an agent"));
            }
            if spec["range"].as_str().is_none() {
                problems.push(format!("imports.{alias}: no version range"));
            }
        }
    }
    workspace_ok(d, &mut problems);
    let states_v = d["states"].as_object().cloned().unwrap_or_default();
    if states_v.is_empty() {
        problems.push("states: an agent has at least one state".into());
    }
    let start = d["start"].as_str().unwrap_or("").to_string();
    if !states_v.contains_key(&start) {
        problems.push(format!("start: {start:?} is not a state"));
    }
    let mut states = BTreeMap::new();
    for s in states_v.keys() {
        if s == "finish" || s == "fail" || !names_ok(s) {
            problems.push(format!("states: {s:?} is not a state name (finish and fail are reserved)"));
        }
    }
    for (s, decl) in &states_v {
        let mut to = BTreeSet::new();
        for t in decl["to"].as_array().cloned().unwrap_or_default() {
            match t.as_str() {
                Some("finish") => {
                    to.insert(Target::Finish);
                }
                Some("fail") => {
                    to.insert(Target::Fail);
                }
                Some(x) if states_v.contains_key(x) => {
                    to.insert(Target::State(x.into()));
                }
                other => problems.push(format!("states.{s}.to: {other:?} is not a state, finish or fail")),
            }
        }
        if to.is_empty() {
            problems.push(format!("states.{s}.to: a state goes somewhere"));
        }
        let mut uses = BTreeMap::new();
        if let Some(u) = decl["uses"].as_object() {
            for (imp, max) in u {
                if !imports.contains_key(imp) {
                    problems.push(format!("states.{s}.uses: {imp} is not an import"));
                }
                match max.as_u64() {
                    Some(n) if n >= 1 => {
                        uses.insert(imp.clone(), n as u32);
                    }
                    _ => problems.push(format!("states.{s}.uses.{imp}: the maximum is a number of at least 1")),
                }
            }
        }
        states.insert(s.clone(), StateDecl { to, uses });
    }
    if !problems.is_empty() {
        return (None, problems);
    }
    (Some(Def { start, states, imports }), problems)
}

/// Warnings kept with a compiled agent: unreachable states, states that cannot reach finish.
pub fn analyse(def: &Def) -> Value {
    let mut reach = BTreeSet::from([def.start.clone()]);
    let mut frontier = vec![def.start.clone()];
    while let Some(s) = frontier.pop() {
        for t in &def.states[&s].to {
            if let Target::State(x) = t {
                if reach.insert(x.clone()) {
                    frontier.push(x.clone());
                }
            }
        }
    }
    let unreachable: Vec<&String> = def.states.keys().filter(|s| !reach.contains(*s)).collect();
    // states that can reach finish or fail
    let mut ends: BTreeSet<String> =
        def.states.iter().filter(|(_, d)| d.to.iter().any(|t| matches!(t, Target::Finish | Target::Fail))).map(|(s, _)| s.clone()).collect();
    loop {
        let more: Vec<String> = def
            .states
            .iter()
            .filter(|(s, d)| !ends.contains(*s) && d.to.iter().any(|t| matches!(t, Target::State(x) if ends.contains(x))))
            .map(|(s, _)| s.clone())
            .collect();
        if more.is_empty() {
            break;
        }
        ends.extend(more);
    }
    let stuck: Vec<&String> = def.states.keys().filter(|s| !ends.contains(*s)).collect();
    let edges: Vec<Value> = def
        .states
        .iter()
        .flat_map(|(s, d)| d.to.iter().map(move |t| json!({"from": s, "to": match t { Target::State(x) => x.as_str(), Target::Finish => "finish", Target::Fail => "fail" }})))
        .collect();
    json!({"unreachable": unreachable, "cannot_finish": stuck, "edges": edges})
}

/// Check an effect definition; its run-time info.
/// `workspace` is absent (none) or one of none, read, write.
fn workspace_ok(d: &Value, problems: &mut Vec<String>) {
    match &d["workspace"] {
        Value::Null => {}
        Value::String(w) if ["none", "read", "write"].contains(&w.as_str()) => {}
        other => problems.push(format!("workspace {other} is not none, read or write")),
    }
}

pub fn compile_effect(d: &Value) -> Result<EffectInfo, Vec<String>> {
    let mut problems = vec![];
    if !names_ok(d["name"].as_str().unwrap_or("")) {
        problems.push("name is not a valid effect name".into());
    }
    if versions::parse(d["version"].as_str().unwrap_or("")).is_err() {
        problems.push("version is not a version".into());
    }
    let policy = match d["policy"].as_str().or_else(|| d["policy"]["kind"].as_str()) {
        Some("read_only") => Policy::ReadOnly,
        Some("idempotent") => Policy::Idempotent,
        Some("deduplicated") => Policy::Deduplicated,
        Some("non_repeatable") => Policy::NonRepeatable,
        other => {
            problems.push(format!("policy {other:?} is not read_only, idempotent, deduplicated or non_repeatable"));
            Policy::NonRepeatable
        }
    };
    workspace_ok(d, &mut problems);
    if !problems.is_empty() {
        return Err(problems);
    }
    Ok(EffectInfo { policy, reconcilable: d["reconcile"].as_bool().unwrap_or(false) })
}

/// The highest published version of `name` matching `range` among `versions`.
pub fn pick(versions_of: &[String], range: &str) -> Option<String> {
    let mut best: Option<String> = None;
    for v in versions_of {
        if versions::matches(v, range).unwrap_or(false) && best.as_ref().is_none_or(|b| versions::compare(v, b).map(|o| o.is_gt()).unwrap_or(false)) {
            best = Some(v.clone());
        }
    }
    best
}

/// The built-in effects the engine serves itself.
pub fn builtin_effects() -> Vec<Value> {
    vec![json!({
        "kind": "effect", "name": "human:ask", "version": "1.0.0", "policy": "deduplicated", "reconcile": false,
        "description": "Ask a person; the answer is the result. Served by the engine.",
        "input_schema": {"type": "object", "properties": {"question": {"type": "string"}, "schema": {"type": "object"},
                          "default": {}}, "required": ["question"]}
    })]
}
