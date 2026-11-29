//! The state store's rules, written once over the table operations a backend offers (`Tx`), in
//! the format the Python engine writes (format 3: the same tables, the same JSON bodies), so
//! either engine opens a store the other wrote. Backends are separate crates, chosen by the
//! engine's features as the Python engine's extras choose providers: `entelia-store-sqlite`,
//! `entelia-store-postgres`.
//!
//! Every operation is one transaction; a backend may run an operation's body again from the
//! start (a serialization conflict) because the body reads and writes only through it.
//! Fencing: a step commits only under the lease (owner, epoch) it read in its own transaction.
//! Each record change bumps the revision and writes the record, its history entry and its
//! durable event together.

pub mod pyjson;

use entelia_kernel::{apply_outcome, KernelError, Lease, Obj, Outcome, Record};
use pyjson::dumps;
use serde_json::{json, Value};

/// Format 4 adds the `docs` table (definitions, invocations, workspaces, grants, tokens);
/// a format 3 store is upgraded on open (the change only adds a table).
pub const FORMAT: i64 = 4;

#[derive(Debug)]
pub enum StoreError {
    Fenced(String),
    Conflict(String),
    Busy(String),
    Ended(String),
    Unread(String),
    NotFound(String),
    Refused(String),
    Kernel(KernelError),
    Db(String),
    /// A PostgreSQL serialization conflict or deadlock: the transaction runs again.
    Retry(String),
}

impl std::fmt::Display for StoreError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StoreError::Fenced(m)
            | StoreError::Conflict(m)
            | StoreError::Busy(m)
            | StoreError::Ended(m)
            | StoreError::Unread(m)
            | StoreError::NotFound(m)
            | StoreError::Refused(m)
            | StoreError::Db(m)
            | StoreError::Retry(m) => write!(f, "{m}"),
            StoreError::Kernel(e) => write!(f, "{e}"),
        }
    }
}

impl From<KernelError> for StoreError {
    fn from(e: KernelError) -> Self {
        StoreError::Kernel(e)
    }
}

/// A test an inbox message must pass against the record, in the append's transaction.
pub type Check<'a> = dyn Fn(&Record) -> std::result::Result<(), String> + Send + Sync + 'a;

pub type Result<T> = std::result::Result<T, StoreError>;

pub fn root_of(agent_id: &str) -> &str {
    agent_id.split('/').next().unwrap_or(agent_id)
}

/// Turns a backend's own error into `StoreError::Db` (`.db()?`).
pub trait OrDb<T> {
    fn db(self) -> Result<T>;
}

impl<T, E: std::fmt::Display> OrDb<T> for std::result::Result<T, E> {
    fn db(self) -> Result<T> {
        self.map_err(|e| StoreError::Db(e.to_string()))
    }
}

/// Which agents a listing asks for.
pub enum Ids<'a> {
    Work,
    Tree(&'a str),
    Roots,
}

/// The table operations one transaction offers; the store's rules are written once over them.
pub trait Tx {
    fn get(&mut self, id: &str) -> Result<Option<Record>>;
    fn put(&mut self, record: &Record) -> Result<()>;
    fn get_lease(&mut self, id: &str) -> Result<(Option<Lease>, i64)>;
    fn put_lease(&mut self, id: &str, lease: Option<&Lease>, epoch: i64) -> Result<()>;
    /// The event's sequence in its root (the one it already has, when the id was written).
    fn event_append(&mut self, root: &str, id: &str, event: &Value) -> Result<i64>;
    fn inbox_read(&mut self, agent: &str, after: i64) -> Result<Vec<Value>>;
    /// Append unless that id is there (false then).
    fn inbox_append(&mut self, agent: &str, id: &str, body: &str) -> Result<bool>;
    fn history_append(&mut self, agent: &str, revision: i64, body: &str) -> Result<()>;
    fn meta_get(&mut self, key: &str) -> Result<Option<String>>;
    fn meta_put(&mut self, key: &str, value: &str) -> Result<()>;
    fn call_get(&mut self, key: &str) -> Result<Option<String>>;
    fn call_put(&mut self, key: &str, agent: &str, body: &str) -> Result<()>;
    fn ids(&mut self, which: Ids) -> Result<Vec<String>>;
    /// The agent's history rows: (revision, body), in revision order.
    fn history_read(&mut self, agent: &str) -> Result<Vec<(i64, String)>>;
    /// The root's event bodies after `after`, in sequence order.
    fn events_read(&mut self, root: &str, after: i64) -> Result<Vec<String>>;
    /// The agent's journaled call bodies, in the order they were first written.
    fn calls_of(&mut self, agent: &str) -> Result<Vec<String>>;
    /// A JSON document of a kind (`definition`, `invocation`, `workspace`, `grant`, `token`).
    fn doc_get(&mut self, kind: &str, id: &str) -> Result<Option<String>>;
    fn doc_put(&mut self, kind: &str, id: &str, body: &str) -> Result<()>;
    fn doc_delete(&mut self, kind: &str, id: &str) -> Result<()>;
    /// Documents of a kind whose id starts with `prefix`, in id order.
    fn doc_list(&mut self, kind: &str, prefix: &str) -> Result<Vec<(String, String)>>;
}

/// A history delta applied to the record before it (the Python engine writes deltas between
/// checkpoints: `{"=": value}`, `{"+": items}`, `{"-": keys, "{": {key: delta}}`).
pub fn patch(old: &Value, delta: &Value) -> Value {
    if delta.is_null() {
        return old.clone();
    }
    if let Some(v) = delta.get("=") {
        return v.clone();
    }
    if let Some(Value::Array(more)) = delta.get("+") {
        let mut items = old.as_array().cloned().unwrap_or_default();
        items.extend(more.iter().cloned());
        return Value::Array(items);
    }
    let base = old.as_object().cloned().unwrap_or_default();
    let removed: Vec<&str> = delta.get("-").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
    let mut result: serde_json::Map<String, Value> = base.iter().filter(|(k, _)| !removed.contains(&k.as_str())).map(|(k, v)| (k.clone(), v.clone())).collect();
    if let Some(Value::Object(inner)) = delta.get("{") {
        for (k, d) in inner {
            result.insert(k.clone(), patch(base.get(k).unwrap_or(&Value::Null), d));
        }
    }
    Value::Object(result)
}

pub fn parse_record(text: &str) -> Result<Record> {
    let value: Value = serde_json::from_str(text).map_err(|e| StoreError::Db(e.to_string()))?;
    Record::from_value(value).map_err(|e| StoreError::Db(e.to_string()))
}

pub fn stamped(event: &Value, seq: i64) -> String {
    let mut body = event.clone();
    body["seq"] = json!(seq);
    dumps(&body)
}

pub fn inbox_row(n: i64, id: String, body: &str) -> Value {
    let message: Value = serde_json::from_str(body).unwrap_or(Value::Null);
    json!({"n": n, "id": id, "message": message})
}

pub fn lease_of(row: Option<(Option<String>, i64, Option<f64>)>) -> (Option<Lease>, i64) {
    match row {
        None => (None, 0),
        Some((Some(owner), epoch, expires)) => (Some(Lease { owner, epoch, expires: expires.unwrap_or(0.0) }), epoch),
        Some((None, epoch, _)) => (None, epoch),
    }
}

/// A body run in one transaction (possibly more than once: see the crate's documentation).
pub type Body<'a> = dyn FnMut(&mut dyn Tx) -> Result<()> + Send + 'a;

/// What a backend crate provides: transactions over its tables.
pub trait Backend: Send + Sync {
    /// Run `body` in one transaction (`write`: a writing one) and commit it.
    fn run(&self, write: bool, body: &mut Body<'_>) -> Result<()>;
    /// For the startup line: which store this is.
    fn describe(&self) -> String;
}

pub struct Store {
    backend: Box<dyn Backend>,
}

/// A store provider's factory: its configuration section (without `provider`) and the folder
/// relative paths resolve against. The distribution registers it under a name.
pub type StoreFactory = fn(&serde_json::Map<String, Value>, &std::path::Path) -> Result<Store>;

/// Settings a factory does not take are refused (a typo would otherwise be silent).
pub fn known_settings(settings: &serde_json::Map<String, Value>, keys: &[&str]) -> Result<()> {
    match settings.keys().find(|k| !keys.contains(&k.as_str())) {
        Some(unknown) => Err(StoreError::Refused(format!("unknown setting {unknown:?}; known: {keys:?}"))),
        None => Ok(()),
    }
}

fn child_news(before: Option<&Record>, after: &Record) -> bool {
    match before {
        None => false,
        Some(before) => {
            (after.ended() && !before.ended())
                || (after.reason("fault").is_some() && before.reason("fault").is_none())
        }
    }
}

/// Bump the revision; write the record, its history entry and its durable event in the
/// caller's transaction. New publications are stamped with that event's sequence.
fn save(
    tx: &mut dyn Tx,
    before: Option<&Record>,
    after: Record,
    kind: &str,
    detail: Obj,
    crossings: &[Value],
) -> Result<Record> {
    let mut after = after;
    after.revision = before.map(|b| b.revision).unwrap_or(0) + 1;
    let mut event = json!({
        "id": format!("{}@{}", after.id, after.revision),
        "agent": after.id,
        "kind": kind,
        "revision": after.revision,
        "step": after.step,
        "state": after.state,
        "status": after.status,
        "reasons": after.reasons.iter().map(|r| r.get("kind").cloned().unwrap_or(Value::Null)).collect::<Vec<_>>(),
    });
    for (k, v) in &detail {
        event[k] = v.clone();
    }
    let root = root_of(&after.id).to_string();
    let seq = tx.event_append(&root, &format!("{}@{}", after.id, after.revision), &event)?;
    if let Some(parent_id) = after.parent.clone() {
        if child_news(before, &after) {
            let parent = tx.get(&parent_id)?;
            let news = json!({
                "id": format!("{}@{}/CHLD", after.id, after.revision),
                "kind": "CHLD",
                "agent": parent_id,
                "status": parent.map(|p| json!(p.status)).unwrap_or(Value::Null),
                "child": after.id,
                "child_status": after.status,
                "fault": after.reason("fault").is_some(),
            });
            tx.event_append(&root, &format!("{}@{}/CHLD", after.id, after.revision), &news)?;
        }
    }
    for reference in after.published.values_mut() {
        if let Value::Object(map) = reference {
            if !map.contains_key("seq") {
                map.insert("seq".into(), json!(seq));
            }
        }
    }
    tx.put(&after)?;
    // every entry a checkpoint: readers of either engine rebuild a record from any entry
    let mut entry = json!({"kind": kind, "record": after.to_value()});
    if !detail.is_empty() {
        entry["detail"] = Value::Object(detail);
    }
    if !crossings.is_empty() {
        entry["crossings"] = json!(crossings);
    }
    tx.history_append(&after.id, after.revision, &dumps(&entry))?;
    Ok(after)
}

impl Store {
    /// A store on a backend; checks (or writes) the data format.
    pub fn new(backend: Box<dyn Backend>) -> Result<Store> {
        let store = Store { backend };
        store.write(|tx| match tx.meta_get("format")? {
            None => tx.meta_put("format", &FORMAT.to_string()),
            Some(f) if f.parse::<i64>().ok() == Some(FORMAT) => Ok(()),
            // format 3 → 4 only added the docs table, which the backend created on open
            Some(f) if f.parse::<i64>().ok() == Some(3) => tx.meta_put("format", &FORMAT.to_string()),
            Some(f) => Err(StoreError::Refused(format!(
                "the store's data format is {f}; this engine reads format {FORMAT}"
            ))),
        })?;
        Ok(store)
    }

    pub fn describe(&self) -> String {
        self.backend.describe()
    }

    fn run<T: Send>(&self, write: bool, body: impl Fn(&mut dyn Tx) -> Result<T> + Send + Sync) -> Result<T> {
        let mut slot = None;
        self.backend.run(write, &mut |tx| {
            slot = Some(body(tx)?);
            Ok(())
        })?;
        slot.ok_or_else(|| StoreError::Db("the backend did not run the operation".into()))
    }

    fn write<T: Send>(&self, body: impl Fn(&mut dyn Tx) -> Result<T> + Send + Sync) -> Result<T> {
        self.run(true, body)
    }

    fn read<T: Send>(&self, body: impl Fn(&mut dyn Tx) -> Result<T> + Send + Sync) -> Result<T> {
        self.run(false, body)
    }

    pub fn find(&self, id: &str) -> Result<Option<Record>> {
        self.read(|tx| tx.get(id))
    }

    pub fn load(&self, id: &str) -> Result<Record> {
        self.find(id)?.ok_or_else(|| StoreError::NotFound(format!("no agent {id}")))
    }

    pub fn lease(&self, id: &str) -> Result<Option<Lease>> {
        self.read(|tx| Ok(tx.get_lease(id)?.0))
    }

    fn records(&self, which: impl Fn() -> Ids<'static> + Send + Sync) -> Result<Vec<Record>> {
        self.read(|tx| {
            let mut out = vec![];
            for id in tx.ids(which())? {
                if let Some(r) = tx.get(&id)? {
                    out.push(r);
                }
            }
            Ok(out)
        })
    }

    pub fn scan_work(&self) -> Result<Vec<Record>> {
        self.records(|| Ids::Work)
    }

    pub fn tree(&self, root: &str) -> Result<Vec<Record>> {
        self.read(|tx| {
            let mut out = vec![];
            for id in tx.ids(Ids::Tree(root))? {
                if let Some(r) = tx.get(&id)? {
                    out.push(r);
                }
            }
            Ok(out)
        })
    }

    pub fn roots(&self) -> Result<Vec<Record>> {
        self.records(|| Ids::Roots)
    }

    /// Create-only: a spawn carried out twice creates one record.
    pub fn create(&self, record: Record) -> Result<bool> {
        self.write(|tx| {
            if tx.get(&record.id)?.is_some() {
                return Ok(false);
            }
            let mut fresh = record.clone();
            fresh.revision = 0;
            save(tx, None, fresh, "created", Obj::new(), &[])?;
            Ok(true)
        })
    }

    pub fn try_acquire(&self, id: &str, owner: &str, ttl: f64, now: f64) -> Result<Option<Lease>> {
        self.write(|tx| {
            let record = tx.get(id)?;
            let (lease, epoch) = tx.get_lease(id)?;
            if record.as_ref().map(|r| r.ended()).unwrap_or(true)
                || lease.as_ref().is_some_and(|l| l.valid(now))
            {
                return Ok(None);
            }
            let new = Lease { owner: owner.into(), epoch: epoch + 1, expires: now + ttl };
            tx.put_lease(id, Some(&new), new.epoch)?;
            Ok(Some(new))
        })
    }

    pub fn renew(&self, id: &str, lease: &Lease, ttl: f64, now: f64) -> Result<Option<Lease>> {
        self.write(|tx| {
            let (current, epoch) = tx.get_lease(id)?;
            if current.as_ref() != Some(lease) || !lease.valid(now) {
                return Ok(None);
            }
            let new = Lease { owner: lease.owner.clone(), epoch: lease.epoch, expires: now + ttl };
            tx.put_lease(id, Some(&new), epoch)?;
            Ok(Some(new))
        })
    }

    pub fn release(&self, id: &str, lease: &Lease) -> Result<()> {
        self.write(|tx| {
            let (current, epoch) = tx.get_lease(id)?;
            if let Some(current) = current {
                if current.owner == lease.owner && current.epoch == lease.epoch {
                    tx.put_lease(id, None, epoch)?;
                }
            }
            Ok(())
        })
    }

    pub fn commit_step(
        &self,
        id: &str,
        lease: &Lease,
        expected_step: i64,
        outcome: &Outcome,
        now: f64,
    ) -> Result<Record> {
        self.write(|tx| {
            let (current, epoch) = tx.get_lease(id)?;
            let current_ok = current
                .as_ref()
                .is_some_and(|c| c.owner == lease.owner && c.epoch == lease.epoch && c.valid(now));
            if !current_ok {
                return Err(StoreError::Fenced(format!(
                    "{id}: lease {}#{} is not current",
                    lease.owner, lease.epoch
                )));
            }
            let before = tx.get(id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            if before.step != expected_step {
                return Err(StoreError::Conflict(format!("{id}: expected step {expected_step}")));
            }
            let after = apply_outcome(&before, outcome, now)?;
            if after.ended() && !tx.inbox_read(id, before.inbox_applied)?.is_empty() {
                return Err(StoreError::Unread(format!("{id}: messages arrived before it could end")));
            }
            let (kind, crossings) = match outcome {
                Outcome::Fault(f) => ("fault", f.crossings.clone()),
                Outcome::Transition(t) => ("step", t.crossings.clone()),
            };
            let mut detail = Obj::new();
            detail.insert("from_state".into(), json!(before.state));
            let saved = save(tx, Some(&before), after, kind, detail, &crossings)?;
            tx.put_lease(id, None, epoch)?;
            Ok(saved)
        })
    }

    pub fn commit_control(
        &self,
        id: &str,
        expected_revision: i64,
        change: impl Fn(&Record) -> std::result::Result<Record, KernelError> + Send + Sync,
        now: f64,
        kind: &str,
        detail: Obj,
    ) -> Result<Record> {
        self.write(|tx| {
            let before = tx.get(id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            if before.revision != expected_revision {
                return Err(StoreError::Conflict(format!("{id}: expected revision {expected_revision}")));
            }
            let (lease, _) = tx.get_lease(id)?;
            if lease.as_ref().is_some_and(|l| l.valid(now)) {
                return Err(StoreError::Busy(format!("{id} is running")));
            }
            let after = change(&before)?;
            if after == before {
                return Ok(before);
            }
            save(tx, Some(&before), after, kind, detail.clone(), &[])
        })
    }

    pub fn kill(&self, id: &str) -> Result<Record> {
        self.write(|tx| {
            let before = tx.get(id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            let (_, epoch) = tx.get_lease(id)?;
            tx.put_lease(id, None, epoch + 1)?;
            let after = entelia_kernel::apply_signal(&before, &json!("KILL"))?;
            if after == before {
                return Ok(before);
            }
            let mut detail = Obj::new();
            detail.insert("signal".into(), json!("KILL"));
            save(tx, Some(&before), after, "signal", detail, &[])
        })
    }

    /// Append if that id is not there yet; `check(record)` runs in the same transaction.
    pub fn append_inbox(
        &self,
        agent: &str,
        message_id: &str,
        message: &Value,
        check: Option<&Check<'_>>,
    ) -> Result<bool> {
        let body = dumps(message);
        self.write(|tx| {
            let record = tx.get(agent)?.ok_or_else(|| StoreError::NotFound(agent.into()))?;
            if record.ended() {
                return Err(StoreError::Ended(format!(
                    "{agent} has ended ({}); it takes no more messages",
                    record.status
                )));
            }
            if let Some(check) = check {
                check(&record).map_err(StoreError::Refused)?;
            }
            tx.inbox_append(agent, message_id, &body)
        })
    }

    /// Each history entry with its full record (from checkpoints and deltas), and `revision`.
    pub fn history(&self, agent: &str) -> Result<Vec<Value>> {
        let rows = self.read(|tx| tx.history_read(agent))?;
        let mut record = Value::Null;
        let mut out = vec![];
        for (revision, body) in rows {
            let mut entry: Value = serde_json::from_str(&body).map_err(|e| StoreError::Db(e.to_string()))?;
            if let Some(full) = entry.get("record") {
                record = full.clone();
            } else {
                let delta = entry.as_object_mut().and_then(|e| e.remove("delta")).unwrap_or(Value::Null);
                record = patch(&record, &delta);
                entry["record"] = record.clone();
            }
            let mut ordered = serde_json::Map::new();
            ordered.insert("revision".into(), json!(revision));
            if let Value::Object(fields) = entry {
                ordered.extend(fields);
            }
            out.push(Value::Object(ordered));
        }
        Ok(out)
    }

    pub fn read_events(&self, root: &str, after: i64) -> Result<Vec<Value>> {
        let rows = self.read(|tx| tx.events_read(root, after))?;
        Ok(rows.iter().filter_map(|b| serde_json::from_str(b).ok()).collect())
    }

    pub fn calls(&self, agent: &str) -> Result<Vec<Value>> {
        let rows = self.read(|tx| tx.calls_of(agent))?;
        Ok(rows.iter().filter_map(|b| serde_json::from_str(b).ok()).collect())
    }

    /// Journal a keyed call before it is sent, or return its existing entry; and whether it was
    /// created now. Refused when the key names another request or agent, or when the agent has
    /// a call to the same effect with an unknown outcome under another key (the Python engine's
    /// `begin_call`: the same entries, either engine reads them).
    pub fn begin_call(&self, agent: &str, key: &str, effect: &str, digest: &str, now: f64) -> Result<(Value, bool)> {
        self.write(|tx| {
            let existing: Option<Value> = tx.call_get(key)?.and_then(|b| serde_json::from_str(&b).ok());
            if let Some(found) = &existing {
                if found["agent"] != json!(agent) {
                    return Err(StoreError::Refused(format!("call {key} belongs to {}", found["agent"])));
                }
                if found["digest"] != json!(digest) {
                    return Err(StoreError::Refused(format!("call {key} was made with a different request; an identity names one request (effect, operation, arguments, workspace and scope)")));
                }
            }
            for other in tx.calls_of(agent)? {
                let other: Value = serde_json::from_str(&other).unwrap_or(Value::Null);
                if other["key"] != json!(key) && other["effect"] == json!(effect) && other["status"] == json!("indeterminate") {
                    return Err(StoreError::Refused(format!("an earlier call to {effect} ({}) has an unknown outcome; it must be settled first (CONT reconciles it, or an operator resolves it)", other["key"].as_str().unwrap_or(""))));
                }
            }
            if let Some(found) = existing {
                return Ok((found, false));
            }
            let entry = json!({"key": key, "agent": agent, "effect": effect, "digest": digest, "status": "sent", "since": now});
            tx.call_put(key, agent, &dumps(&entry))?;
            Ok((entry, true))
        })
    }

    /// Settle or mark a journaled call (`completed`, `failed`, `indeterminate`, `sent`, or
    /// `replay`); with `expected`, only when the call is in that state now.
    pub fn end_call(&self, key: &str, status: &str, expected: Option<&str>, detail: &serde_json::Map<String, Value>) -> Result<Value> {
        self.write(|tx| {
            let mut entry: serde_json::Map<String, Value> = tx
                .call_get(key)?
                .and_then(|b| serde_json::from_str(&b).ok())
                .ok_or_else(|| StoreError::NotFound(format!("no call {key}")))?;
            if let Some(expected) = expected {
                if entry.get("status") != Some(&json!(expected)) {
                    return Err(StoreError::Refused(format!("call {key} is {}, not {expected}", entry.get("status").cloned().unwrap_or(Value::Null))));
                }
            }
            for k in ["clear_by", "error", "result"] {
                entry.remove(k);
            }
            for (k, v) in detail {
                entry.insert(k.clone(), v.clone());
            }
            entry.insert("status".into(), json!(status));
            let agent = entry.get("agent").and_then(Value::as_str).unwrap_or("").to_string();
            let body = Value::Object(entry);
            tx.call_put(key, &agent, &dumps(&body))?;
            Ok(body)
        })
    }

    /// Append an event to a root's durable log (progress, audit); the same id is written once.
    pub fn append_event(&self, root: &str, id: &str, event: &Value) -> Result<i64> {
        self.write(|tx| tx.event_append(root, id, event))
    }

    pub fn doc(&self, kind: &str, id: &str) -> Result<Option<Value>> {
        self.read(|tx| Ok(tx.doc_get(kind, id)?.and_then(|b| serde_json::from_str(&b).ok())))
    }

    pub fn put_doc(&self, kind: &str, id: &str, body: &Value) -> Result<()> {
        let text = dumps(body);
        self.write(|tx| tx.doc_put(kind, id, &text))
    }

    pub fn delete_doc(&self, kind: &str, id: &str) -> Result<()> {
        self.write(|tx| tx.doc_delete(kind, id))
    }

    pub fn docs(&self, kind: &str, prefix: &str) -> Result<Vec<Value>> {
        let rows = self.read(|tx| tx.doc_list(kind, prefix))?;
        Ok(rows.iter().filter_map(|(_, b)| serde_json::from_str(b).ok()).collect())
    }

    /// Change one document in one transaction: `change` gets the current body (or None) and
    /// returns the new one (None: leave it), or refuses.
    pub fn update_doc<T: Send>(
        &self,
        kind: &str,
        id: &str,
        change: impl Fn(Option<Value>) -> Result<(Option<Value>, T)> + Send + Sync,
    ) -> Result<T> {
        self.write(|tx| {
            let current = tx.doc_get(kind, id)?.and_then(|b| serde_json::from_str(&b).ok());
            let (next, out) = change(current)?;
            if let Some(next) = next {
                tx.doc_put(kind, id, &dumps(&next))?;
            }
            Ok(out)
        })
    }

    pub fn read_inbox(&self, agent: &str, after: i64) -> Result<Vec<Value>> {
        self.read(|tx| tx.inbox_read(agent, after))
    }

    pub fn setting(&self, name: &str) -> Result<Option<Value>> {
        let key = format!("setting:{name}");
        self.read(|tx| Ok(tx.meta_get(&key)?.and_then(|v| serde_json::from_str(&v).ok())))
    }

    pub fn set_setting(&self, name: &str, value: &Value) -> Result<()> {
        let key = format!("setting:{name}");
        let body = dumps(value);
        self.write(|tx| tx.meta_put(&key, &body))
    }

    pub fn call_get(&self, key: &str) -> Result<Option<Value>> {
        self.read(|tx| Ok(tx.call_get(key)?.and_then(|b| serde_json::from_str(&b).ok())))
    }

    pub fn call_put(&self, key: &str, agent: &str, entry: &Value) -> Result<()> {
        let mut body = entry.clone();
        body["agent"] = json!(agent);
        let body = dumps(&body);
        self.write(|tx| tx.call_put(key, agent, &body))
    }
}
