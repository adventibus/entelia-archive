//! entelia's execution rules as pure functions (docs/protocol.md, section 16): a record and a
//! command in, a record out. No store, no network, no clock: time is passed in.
//!
//! This is a port of the Python reference kernel (`entelia/kernel/process.py` and
//! `transitions.py`); a record serializes to the same JSON, field for field and in the same
//! order, so both engines read and write one store format.

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

pub type Obj = Map<String, Value>;

pub const ENDED: [&str; 2] = ["succeeded", "terminated"];
pub const SIGNALS: [&str; 5] = ["STOP", "CONT", "TERM", "KILL", "USR"];

/// Execution ownership: only the holder of the current epoch, before `expires`, may commit.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Lease {
    pub owner: String,
    pub epoch: i64,
    pub expires: f64,
}

impl Lease {
    pub fn valid(&self, now: f64) -> bool {
        now < self.expires
    }
}

/// The authoritative execution context of one agent (the same fields, in the same order, as
/// the Python `Record`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Record {
    pub id: String,
    pub agent: String,
    pub state: String,
    #[serde(default)]
    pub parent: Option<String>,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub input: Obj,
    #[serde(default)]
    pub code: String,
    #[serde(default = "one")]
    pub schema_version: i64,
    #[serde(default)]
    pub term_state: Option<String>,
    #[serde(default)]
    pub revision: i64,
    #[serde(default)]
    pub step: i64,
    #[serde(default = "active")]
    pub status: String,
    #[serde(default)]
    pub terminating: bool,
    #[serde(default)]
    pub data: Obj,
    #[serde(default)]
    pub reasons: Vec<Obj>,
    #[serde(default)]
    pub wake: Option<Obj>,
    #[serde(default)]
    pub intents: Vec<Obj>,
    #[serde(default)]
    pub children: Map<String, Value>,
    #[serde(default)]
    pub published: Map<String, Value>,
    #[serde(default)]
    pub mailbox: Vec<Obj>,
    #[serde(default)]
    pub inbox_applied: i64,
    #[serde(default)]
    pub notes: Obj,
    #[serde(default)]
    pub workspace: Option<String>,
    #[serde(default = "ro")]
    pub workspace_mode: String,
    #[serde(default)]
    pub definition: Obj,
    #[serde(default)]
    pub bindings: Map<String, Value>,
    #[serde(default)]
    pub inherits: Option<Obj>,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub undelivered: Vec<Obj>,
}

fn one() -> i64 {
    1
}
fn active() -> String {
    "active".into()
}
fn ro() -> String {
    "ro".into()
}

impl Record {
    pub fn new(id: &str, agent: &str, state: &str) -> Record {
        Record {
            id: id.into(),
            agent: agent.into(),
            state: state.into(),
            parent: None,
            name: None,
            input: Obj::new(),
            code: String::new(),
            schema_version: 1,
            term_state: None,
            revision: 0,
            step: 0,
            status: "active".into(),
            terminating: false,
            data: Obj::new(),
            reasons: vec![],
            wake: None,
            intents: vec![],
            children: Map::new(),
            published: Map::new(),
            mailbox: vec![],
            inbox_applied: 0,
            notes: Obj::new(),
            workspace: None,
            workspace_mode: "ro".into(),
            definition: Obj::new(),
            bindings: Map::new(),
            inherits: None,
            error: None,
            undelivered: vec![],
        }
    }

    pub fn ended(&self) -> bool {
        ENDED.contains(&self.status.as_str())
    }

    pub fn reason(&self, kind: &str) -> Option<&Obj> {
        self.reasons.iter().find(|r| r.get("kind").and_then(Value::as_str) == Some(kind))
    }

    pub fn pending_intents(&self) -> Vec<&Obj> {
        self.intents
            .iter()
            .filter(|i| !i.get("done").and_then(Value::as_bool).unwrap_or(false))
            .collect()
    }

    /// `<agent>/<step>/<state>/<parts...>`: stable across retries of this state.
    pub fn key(&self, parts: &[&str]) -> String {
        let mut all = vec![self.id.clone(), self.step.to_string(), self.state.clone()];
        all.extend(parts.iter().map(|p| p.to_string()));
        all.join("/")
    }

    pub fn staging(&self, epoch: i64) -> String {
        format!("home/{}/staging/{}/{}", self.id, self.step, epoch)
    }

    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).expect("a record is JSON")
    }

    pub fn from_value(value: Value) -> Result<Record, serde_json::Error> {
        serde_json::from_value(value)
    }
}

/// What a state that finished asks for: exactly one of `state`, `wait`, `done`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Transition {
    pub state: Option<String>,
    pub wait: Option<Obj>,
    pub then: Option<String>,
    pub done: bool,
    pub data: Obj,
    /// child name -> (agent type, input), in the order the state gave them
    pub spawns: Vec<(String, String, Obj)>,
    pub attach: Obj,
    pub signals: Vec<(String, Value)>,
    pub published: Map<String, Value>,
    pub signals_seen: usize,
    pub notes: Obj,
    pub schema_version: Option<i64>,
    pub crossings: Vec<Value>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Fault {
    pub error: String,
    pub crossings: Vec<Value>,
}

/// One step's result; a transition is the common case, so it is not boxed.
#[allow(clippy::large_enum_variant)]
#[derive(Debug, Clone, PartialEq)]
pub enum Outcome {
    Transition(Transition),
    Fault(Fault),
}

#[derive(Debug, Clone, PartialEq)]
pub struct ChildView {
    pub status: String,
    pub fault: Option<String>,
}

impl ChildView {
    pub fn of(record: &Record) -> ChildView {
        let fault = record
            .reason("fault")
            .and_then(|r| r.get("error"))
            .and_then(Value::as_str)
            .map(String::from);
        ChildView { status: record.status.clone(), fault }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum KernelError {
    InvalidTransition(String),
    InvalidAnswer(String),
}

impl std::fmt::Display for KernelError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            KernelError::InvalidTransition(m) => write!(f, "invalid transition: {m}"),
            KernelError::InvalidAnswer(m) => write!(f, "invalid answer: {m}"),
        }
    }
}

impl std::error::Error for KernelError {}

fn invalid(message: impl Into<String>) -> KernelError {
    KernelError::InvalidTransition(message.into())
}

fn obj(value: Value) -> Obj {
    match value {
        Value::Object(map) => map,
        _ => Obj::new(),
    }
}

fn kind_of(reason: &Obj) -> &str {
    reason.get("kind").and_then(Value::as_str).unwrap_or("")
}

pub fn signal_name(signal: &Value) -> String {
    match signal {
        Value::Array(items) => items.first().and_then(Value::as_str).unwrap_or("").to_string(),
        Value::String(s) => s.clone(),
        _ => String::new(),
    }
}

fn term_children(record: &Record) -> Vec<Obj> {
    let existing: Vec<&str> =
        record.intents.iter().filter_map(|i| i.get("id").and_then(Value::as_str)).collect();
    let mut out = vec![];
    for (name, child) in &record.children {
        let id = format!("{}/end/term/{}", record.id, name);
        if !existing.contains(&id.as_str()) {
            out.push(obj(json!({
                "id": id, "kind": "signal", "target": child, "signal": "TERM", "done": false
            })));
        }
    }
    out
}

fn unread(mailbox: &[Obj]) -> Vec<Obj> {
    mailbox
        .iter()
        .map(|m| {
            let mut m = m.clone();
            m.insert("reason".into(), json!("unread when it ended"));
            m
        })
        .collect()
}

/// Account for an accepted message the agent will never receive.
pub fn undeliver(record: &Record, message: Value, reason: &str, n: Option<i64>) -> Record {
    let mut kept = record.clone();
    kept.undelivered.push(obj(json!({"message": message, "reason": reason})));
    if let Some(n) = n {
        kept.inbox_applied = n;
    }
    kept
}

fn end(record: &Record, status: &str) -> Record {
    let mut ended = record.clone();
    ended.status = status.into();
    ended.reasons = vec![];
    ended.wake = None;
    ended.terminating = false;
    let lost = unread(&ended.mailbox);
    ended.undelivered.extend(lost);
    ended.mailbox = vec![];
    let terms = term_children(&ended);
    ended.intents.extend(terms);
    ended
}

// ---- a state's outcome --------------------------------------------------------------------------

pub fn apply_outcome(record: &Record, outcome: &Outcome, now: f64) -> Result<Record, KernelError> {
    match outcome {
        Outcome::Fault(fault) => apply_fault(record, &fault.error),
        Outcome::Transition(t) => apply_transition(record, t, now),
    }
}

/// The state raised: suspended with a fault; step, state, data and wake stay as they were.
pub fn apply_fault(record: &Record, error: &str) -> Result<Record, KernelError> {
    if record.ended() {
        return Err(invalid(format!("{} has ended", record.id)));
    }
    let mut out = record.clone();
    out.reasons.retain(|r| kind_of(r) != "fault");
    out.reasons.push(obj(json!({"kind": "fault", "error": error, "state": record.state})));
    out.error = Some(error.into());
    Ok(out)
}

fn attached(target: Option<&Value>) -> Obj {
    match target {
        None | Some(Value::Null) => obj(json!({"workspace": null})),
        Some(Value::Object(t)) => obj(json!({
            "workspace": t.get("root").cloned().unwrap_or(Value::Null),
            "workspace_mode": t.get("mode").cloned().unwrap_or(json!("ro")),
        })),
        Some(other) => obj(json!({"workspace": other, "workspace_mode": "ro"})),
    }
}

pub fn apply_transition(record: &Record, t: &Transition, now: f64) -> Result<Record, KernelError> {
    if record.ended() {
        return Err(invalid(format!("{} has ended", record.id)));
    }
    if !record.reasons.is_empty() {
        return Err(invalid(format!("{} is suspended", record.id)));
    }
    let chosen = [t.state.is_some(), t.wait.is_some(), t.done].iter().filter(|b| **b).count();
    if chosen != 1 {
        return Err(invalid("a transition has exactly one of state, wait, done"));
    }
    let mut intents = record.intents.clone();
    let mut children = record.children.clone();
    for (name, agent, input) in &t.spawns {
        let child_id = format!("{}/{}", record.id, name);
        if children.contains_key(name) {
            return Err(invalid(format!("{} already has a child named {name}", record.id)));
        }
        children.insert(name.clone(), json!(child_id));
        let mut intent = obj(json!({
            "id": child_id, "kind": "spawn", "done": false, "agent": agent, "name": name,
        }));
        for (k, v) in attached(t.attach.get(name)) {
            intent.insert(k, v);
        }
        intent.insert("parent".into(), json!(record.id));
        intent.insert("input".into(), Value::Object(input.clone()));
        intents.push(intent);
    }
    for (n, (target, signal)) in t.signals.iter().enumerate() {
        intents.push(obj(json!({
            "id": record.key(&["signal", &n.to_string()]),
            "kind": "signal", "done": false, "target": target, "signal": signal,
        })));
    }
    let mut base = record.clone();
    base.step = record.step + 1;
    base.data = t.data.clone();
    base.wake = None;
    base.intents = intents;
    base.children = children;
    for (k, v) in &t.published {
        base.published.insert(k.clone(), v.clone());
    }
    base.mailbox = record.mailbox.iter().skip(t.signals_seen).cloned().collect();
    for (k, v) in &t.notes {
        base.notes.insert(k.clone(), v.clone());
    }
    base.schema_version = t.schema_version.unwrap_or(record.schema_version);
    base.error = None;
    if record.terminating {
        return Ok(end(&base, "terminated"));
    }
    if t.done {
        return Ok(end(&base, "succeeded"));
    }
    if let Some(state) = &t.state {
        base.state = state.clone();
        return Ok(base);
    }
    let reason = wait_reason(record, t, now)?;
    base.state = t.then.clone().unwrap_or_default();
    base.reasons = vec![reason];
    Ok(base)
}

fn wait_reason(record: &Record, t: &Transition, now: f64) -> Result<Obj, KernelError> {
    let wait = t.wait.clone().unwrap_or_default();
    if t.then.is_none() {
        return Err(invalid("a wait names the state that runs when it clears"));
    }
    match wait.get("kind").and_then(Value::as_str) {
        Some("join") => {
            let names: Vec<String> = wait
                .get("children")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
                .unwrap_or_default();
            let spawned: Vec<&String> = t.spawns.iter().map(|(n, _, _)| n).collect();
            let missing: Vec<&String> = names
                .iter()
                .filter(|c| !record.children.contains_key(*c) && !spawned.contains(c))
                .collect();
            if !missing.is_empty() {
                return Err(invalid(format!(
                    "join names children that were never spawned: {missing:?}"
                )));
            }
            let mut reason = obj(json!({
                "kind": "join", "children": names,
                "on_fault": wait.get("on_fault").cloned().unwrap_or(Value::Null),
            }));
            if let Some(timeout) = wait.get("timeout").and_then(Value::as_f64) {
                reason.insert("until".into(), json!(now + timeout));
            }
            if wait.get("messages").and_then(Value::as_bool).unwrap_or(false) {
                reason.insert("messages".into(), json!(true));
            }
            Ok(reason)
        }
        Some("answer") => {
            let name = wait.get("name").and_then(Value::as_str).unwrap_or("").to_string();
            let deadline = match wait.get("timeout").and_then(Value::as_f64) {
                Some(timeout) => json!(now + timeout),
                None => Value::Null,
            };
            Ok(obj(json!({
                "kind": "answer",
                "question_id": record.key(&["question", &name]),
                "name": name,
                "question": wait.get("question").cloned().unwrap_or(json!("")),
                "schema": wait.get("schema").cloned().filter(|v| !v.is_null()).unwrap_or(json!({})),
                "default": wait.get("default").cloned().unwrap_or(Value::Null),
                "deadline": deadline,
            })))
        }
        Some("sleep") => {
            let seconds = wait.get("seconds").and_then(Value::as_f64).unwrap_or(0.0);
            Ok(obj(json!({"kind": "sleep", "until": now + seconds})))
        }
        other => Err(invalid(format!("unknown wait: {other:?}"))),
    }
}

// ---- control: signals, answers, waits, intents -------------------------------------------------

/// Why a value is not a signal, or None: STOP, CONT, TERM, KILL, or ["USR", message].
pub fn signal_problem(signal: &Value) -> Option<String> {
    match signal {
        Value::String(s) if ["STOP", "CONT", "TERM", "KILL"].contains(&s.as_str()) => None,
        Value::String(s) => Some(format!("unknown signal {s:?}; signals are {}", SIGNALS.join(", "))),
        Value::Array(a) if a.len() == 2 && a[0] == json!("USR") => None,
        other => Some(format!("not a signal: {other} (a USR signal is [\"USR\", message])")),
    }
}

/// STOP, CONT, TERM, KILL change the lifecycle; ["USR", message] goes to the mailbox.
pub fn apply_signal(record: &Record, signal: &Value) -> Result<Record, KernelError> {
    let name = signal_name(signal);
    if record.ended() {
        if name == "USR" {
            if let Value::Array(a) = signal {
                if a.len() == 2 {
                    return Ok(undeliver(record, a[1].clone(), "arrived as it ended", None));
                }
            }
        }
        return Ok(record.clone());
    }
    let mut out = record.clone();
    match name.as_str() {
        "STOP" => {
            if record.reason("stopped").is_none() {
                out.reasons.push(obj(json!({"kind": "stopped"})));
            }
            Ok(out)
        }
        "CONT" => {
            out.reasons.retain(|r| !matches!(kind_of(r), "stopped" | "fault"));
            Ok(out)
        }
        "TERM" => {
            if record.terminating {
                return Ok(out);
            }
            match &record.term_state {
                None => Ok(end(record, "terminated")),
                Some(state) => {
                    out.state = state.clone();
                    out.terminating = true;
                    out.reasons = vec![];
                    out.wake = Some(obj(json!({"kind": "term"})));
                    let lost = unread(&out.mailbox);
                    out.undelivered.extend(lost);
                    out.mailbox = vec![];
                    Ok(out)
                }
            }
        }
        "KILL" => Ok(end(record, "terminated")),
        "USR" => {
            let message = match signal {
                Value::Array(a) if a.len() == 2 => a[1].clone(),
                _ => Value::Null,
            };
            out.mailbox.push(obj(json!({"message": message})));
            Ok(out)
        }
        _ => Err(invalid(format!("unknown signal: {signal}"))),
    }
}

fn check_schema(schema: &Value, answer: &Value) -> Result<(), KernelError> {
    if let Some(options) = schema.get("enum").and_then(Value::as_array) {
        if !options.contains(answer) {
            return Err(KernelError::InvalidAnswer(format!("{answer} is not one of {options:?}")));
        }
    }
    let ok = match schema.get("type").and_then(Value::as_str) {
        Some("string") => answer.is_string(),
        Some("integer") => answer.is_i64() || answer.is_u64(),
        Some("number") => answer.is_number(),
        Some("boolean") => answer.is_boolean(),
        Some("object") => answer.is_object(),
        Some("array") => answer.is_array(),
        _ => true,
    };
    if !ok {
        return Err(KernelError::InvalidAnswer(format!(
            "{answer} is not of type {}",
            schema["type"]
        )));
    }
    Ok(())
}

/// Checked atomically with the store's write: open, unanswered, valid. `stopped` remains.
pub fn apply_answer(
    record: &Record,
    question_id: &str,
    answer: &Value,
    by: &str,
) -> Result<Record, KernelError> {
    let reason = record.reason("answer").cloned();
    let open = matches!(&reason, Some(r) if r.get("question_id") == Some(&json!(question_id)));
    if record.ended() || !open {
        return Err(KernelError::InvalidAnswer(format!("{question_id} is not open on {}", record.id)));
    }
    let reason = reason.unwrap();
    if Some(answer) != reason.get("default") {
        check_schema(reason.get("schema").unwrap_or(&json!({})), answer)?;
    }
    let mut out = record.clone();
    out.reasons.retain(|r| *r != reason);
    out.wake = Some(obj(json!({
        "kind": "answer", "question_id": question_id,
        "name": reason.get("name").cloned().unwrap_or(Value::Null),
        "answer": answer, "by": by,
    })));
    Ok(out)
}

fn clear(record: &Record, reason: &Obj, wake: Value, state: Option<String>) -> Record {
    let mut out = record.clone();
    out.reasons.retain(|r| r != reason);
    out.wake = Some(obj(wake));
    if let Some(state) = state {
        out.state = state;
    }
    out
}

/// Clear a join, sleep or answer deadline that is decided; otherwise the record unchanged.
pub fn resolve_wait(record: &Record, children: &BTreeMap<String, ChildView>, now: f64) -> Record {
    if record.ended() {
        return record.clone();
    }
    for reason in &record.reasons {
        match kind_of(reason) {
            "join" => {
                let names: Vec<String> = reason
                    .get("children")
                    .and_then(Value::as_array)
                    .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
                    .unwrap_or_default();
                let mut statuses = Map::new();
                let mut live = vec![];
                let mut faulted = vec![];
                for name in &names {
                    let view = children.get(name);
                    let status = view.map(|v| v.status.clone()).unwrap_or("active".into());
                    statuses.insert(name.clone(), json!(status));
                    if view.map(|v| !ENDED.contains(&v.status.as_str())).unwrap_or(true) {
                        live.push(json!(name));
                    }
                    if let Some(v) = view {
                        if v.status == "active" {
                            if let Some(error) = &v.fault {
                                faulted.push(json!({
                                    "child": name,
                                    "id": record.children.get(name).cloned().unwrap_or(Value::Null),
                                    "error": error,
                                }));
                            }
                        }
                    }
                }
                let on_fault = reason.get("on_fault").and_then(Value::as_str);
                if !faulted.is_empty() && on_fault.is_some() {
                    return clear(
                        record,
                        reason,
                        json!({"kind": "join", "by": "fault", "faulted": faulted,
                               "children": statuses, "live": live}),
                        on_fault.map(String::from),
                    );
                }
                if live.is_empty() {
                    return clear(
                        record,
                        reason,
                        json!({"kind": "join", "by": "children", "faulted": [],
                               "children": statuses}),
                        None,
                    );
                }
                let by = if reason.get("messages").and_then(Value::as_bool).unwrap_or(false)
                    && !record.mailbox.is_empty()
                {
                    "message"
                } else if reason.get("until").and_then(Value::as_f64).is_some_and(|u| now >= u) {
                    "timeout"
                } else {
                    continue;
                };
                return clear(
                    record,
                    reason,
                    json!({"kind": "join", "by": by, "faulted": [], "children": statuses,
                           "live": live}),
                    None,
                );
            }
            "sleep" => {
                if reason.get("until").and_then(Value::as_f64).is_some_and(|u| now >= u) {
                    return clear(record, reason, json!({"kind": "sleep"}), None);
                }
            }
            "answer" => {
                if reason.get("deadline").and_then(Value::as_f64).is_some_and(|d| now >= d) {
                    return clear(
                        record,
                        reason,
                        json!({"kind": "answer", "question_id": reason["question_id"],
                               "name": reason["name"], "answer": reason["default"],
                               "by": "timeout"}),
                        None,
                    );
                }
            }
            _ => {}
        }
    }
    record.clone()
}

pub fn mark_intent_done(record: &Record, intent_id: &str) -> Result<Record, KernelError> {
    if !record.intents.iter().any(|i| i.get("id") == Some(&json!(intent_id))) {
        return Err(invalid(format!("{} has no intent {intent_id}", record.id)));
    }
    let mut out = record.clone();
    for intent in out.intents.iter_mut() {
        if intent.get("id") == Some(&json!(intent_id)) {
            intent.insert("done".into(), json!(true));
        }
    }
    Ok(out)
}

/// A spawn that cannot be carried out faults its parent (the intent is tried again after CONT).
pub fn spawn_fault(record: &Record, error: &str, intent_id: &str) -> Record {
    if record.ended() {
        return record.clone();
    }
    let mut out = record.clone();
    out.reasons.retain(|r| kind_of(r) != "fault");
    out.reasons.push(obj(json!({
        "kind": "fault", "error": error, "state": record.state, "intent": intent_id
    })));
    out.error = Some(error.into());
    out
}

// ---- derived views ------------------------------------------------------------------------------

pub fn is_runnable(record: &Record, lease: Option<&Lease>, now: f64) -> bool {
    record.status == "active"
        && record.reasons.is_empty()
        && record.pending_intents().is_empty()
        && lease.map(|l| !l.valid(now)).unwrap_or(true)
}

/// What the executor's scan visits: active agents, and ended ones with intents left.
pub fn has_work(record: &Record) -> bool {
    record.status == "active" || !record.pending_intents().is_empty()
}

pub fn view(record: &Record, lease: Option<&Lease>, now: f64) -> String {
    if record.ended() {
        return record.status.clone();
    }
    if lease.map(|l| l.valid(now)).unwrap_or(false) {
        return "running".into();
    }
    if !record.reasons.is_empty() {
        return "suspended".into();
    }
    if record.pending_intents().is_empty() {
        "runnable".into()
    } else {
        "pending".into()
    }
}

#[cfg(test)]
mod tests;
