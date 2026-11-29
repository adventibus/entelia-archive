//! The state store on SQLite, in the format the Python engine writes (format 3: the same
//! tables, the same JSON bodies): either engine opens a store the other wrote.
//!
//! Every operation is one transaction (`BEGIN IMMEDIATE` for writes). Fencing: a step commits
//! only under the lease (owner, epoch) it read in its own transaction. Each record change bumps
//! the revision and writes the record, its history entry and its durable event together.

use crate::pyjson::dumps;
use entelia_kernel::{
    apply_outcome, has_work, KernelError, Lease, Obj, Outcome, Record,
};
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde_json::{json, Value};
use std::path::Path;
use std::sync::Mutex;

pub const FORMAT: i64 = 3;

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS agents  (id TEXT PRIMARY KEY, work INTEGER NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS agents_work ON agents(work);
CREATE TABLE IF NOT EXISTS leases  (id TEXT PRIMARY KEY, owner TEXT, epoch INTEGER NOT NULL,
                                    expires REAL);
CREATE TABLE IF NOT EXISTS inbox   (agent TEXT NOT NULL, n INTEGER NOT NULL, id TEXT NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (agent, id));
CREATE INDEX IF NOT EXISTS inbox_n ON inbox(agent, n);
CREATE TABLE IF NOT EXISTS events  (root TEXT NOT NULL, seq INTEGER NOT NULL, id TEXT NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (root, seq), UNIQUE (root, id));
CREATE TABLE IF NOT EXISTS history (agent TEXT NOT NULL, revision INTEGER NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (agent, revision));
CREATE TABLE IF NOT EXISTS calls   (key TEXT PRIMARY KEY, agent TEXT NOT NULL, n INTEGER NOT NULL,
                                    body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS calls_agent ON calls(agent, n);
CREATE TABLE IF NOT EXISTS meta    (key TEXT PRIMARY KEY, value TEXT NOT NULL);
";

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
            | StoreError::Db(m) => write!(f, "{m}"),
            StoreError::Kernel(e) => write!(f, "{e}"),
        }
    }
}

impl From<rusqlite::Error> for StoreError {
    fn from(e: rusqlite::Error) -> Self {
        StoreError::Db(e.to_string())
    }
}

impl From<KernelError> for StoreError {
    fn from(e: KernelError) -> Self {
        StoreError::Kernel(e)
    }
}

/// A test an inbox message must pass against the record, in the append's transaction.
pub type Check<'a> = dyn Fn(&Record) -> std::result::Result<(), String> + 'a;

pub type Result<T> = std::result::Result<T, StoreError>;

pub fn root_of(agent_id: &str) -> &str {
    agent_id.split('/').next().unwrap_or(agent_id)
}

pub struct Store {
    conn: Mutex<Connection>,
}

fn get(tx: &Transaction, id: &str) -> Result<Option<Record>> {
    let body: Option<String> = tx
        .query_row("SELECT body FROM agents WHERE id = ?", [id], |r| r.get(0))
        .optional()?;
    match body {
        None => Ok(None),
        Some(text) => {
            let value: Value = serde_json::from_str(&text).map_err(|e| StoreError::Db(e.to_string()))?;
            Ok(Some(Record::from_value(value).map_err(|e| StoreError::Db(e.to_string()))?))
        }
    }
}

fn put(tx: &Transaction, record: &Record) -> Result<()> {
    tx.execute(
        "INSERT OR REPLACE INTO agents (id, work, body) VALUES (?, ?, ?)",
        params![record.id, has_work(record) as i64, dumps(&record.to_value())],
    )?;
    Ok(())
}

fn get_lease(tx: &Transaction, id: &str) -> Result<(Option<Lease>, i64)> {
    let row: Option<(Option<String>, i64, Option<f64>)> = tx
        .query_row("SELECT owner, epoch, expires FROM leases WHERE id = ?", [id], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?))
        })
        .optional()?;
    Ok(match row {
        None => (None, 0),
        Some((Some(owner), epoch, expires)) => {
            (Some(Lease { owner, epoch, expires: expires.unwrap_or(0.0) }), epoch)
        }
        Some((None, epoch, _)) => (None, epoch),
    })
}

fn put_lease(tx: &Transaction, id: &str, lease: Option<&Lease>, epoch: i64) -> Result<()> {
    tx.execute(
        "INSERT OR REPLACE INTO leases (id, owner, epoch, expires) VALUES (?, ?, ?, ?)",
        params![id, lease.map(|l| l.owner.clone()), epoch, lease.map(|l| l.expires)],
    )?;
    Ok(())
}

fn event_append(tx: &Transaction, root: &str, id: &str, event: &Value) -> Result<i64> {
    let found: Option<i64> = tx
        .query_row("SELECT seq FROM events WHERE root = ? AND id = ?", [root, id], |r| r.get(0))
        .optional()?;
    if let Some(seq) = found {
        return Ok(seq);
    }
    let seq: i64 = tx.query_row(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE root = ?",
        [root],
        |r| r.get(0),
    )?;
    let mut body = event.clone();
    body["seq"] = json!(seq);
    tx.execute(
        "INSERT INTO events (root, seq, id, body) VALUES (?, ?, ?, ?)",
        params![root, seq, id, dumps(&body)],
    )?;
    Ok(seq)
}

fn inbox_read(tx: &Transaction, agent: &str, after: i64) -> Result<Vec<Value>> {
    let mut statement =
        tx.prepare("SELECT n, id, body FROM inbox WHERE agent = ? AND n > ? ORDER BY n")?;
    let rows = statement.query_map(params![agent, after], |r| {
        Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?))
    })?;
    let mut out = vec![];
    for row in rows {
        let (n, id, body) = row?;
        let message: Value = serde_json::from_str(&body).unwrap_or(Value::Null);
        out.push(json!({"n": n, "id": id, "message": message}));
    }
    Ok(out)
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
    tx: &Transaction,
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
    let seq = event_append(tx, &root, &format!("{}@{}", after.id, after.revision), &event)?;
    if let Some(parent_id) = after.parent.clone() {
        if child_news(before, &after) {
            let parent = get(tx, &parent_id)?;
            let news = json!({
                "id": format!("{}@{}/CHLD", after.id, after.revision),
                "kind": "CHLD",
                "agent": parent_id,
                "status": parent.map(|p| json!(p.status)).unwrap_or(Value::Null),
                "child": after.id,
                "child_status": after.status,
                "fault": after.reason("fault").is_some(),
            });
            event_append(tx, &root, &format!("{}@{}/CHLD", after.id, after.revision), &news)?;
        }
    }
    for reference in after.published.values_mut() {
        if let Value::Object(map) = reference {
            if !map.contains_key("seq") {
                map.insert("seq".into(), json!(seq));
            }
        }
    }
    put(tx, &after)?;
    // every entry a checkpoint: readers of either engine rebuild a record from any entry
    let mut entry = json!({"kind": kind, "record": after.to_value()});
    if !detail.is_empty() {
        entry["detail"] = Value::Object(detail);
    }
    if !crossings.is_empty() {
        entry["crossings"] = json!(crossings);
    }
    tx.execute(
        "INSERT INTO history (agent, revision, body) VALUES (?, ?, ?)",
        params![after.id, after.revision, dumps(&entry)],
    )?;
    Ok(after)
}

impl Store {
    pub fn open(path: &Path) -> Result<Store> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| StoreError::Db(e.to_string()))?;
        }
        let conn = Connection::open(path)?;
        conn.busy_timeout(std::time::Duration::from_secs(10))?;
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.execute_batch(SCHEMA)?;
        let format: Option<String> = conn
            .query_row("SELECT value FROM meta WHERE key = 'format'", [], |r| r.get(0))
            .optional()?;
        match format {
            None => {
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('format', ?)",
                    [FORMAT.to_string()],
                )?;
            }
            Some(f) if f.parse::<i64>().ok() == Some(FORMAT) => {}
            Some(f) => {
                return Err(StoreError::Refused(format!(
                    "the store's data format is {f}; this engine reads format {FORMAT}"
                )))
            }
        }
        Ok(Store { conn: Mutex::new(conn) })
    }

    fn write<T>(&self, body: impl FnOnce(&Transaction) -> Result<T>) -> Result<T> {
        let mut conn = self.conn.lock().unwrap();
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let out = body(&tx)?;
        tx.commit()?;
        Ok(out)
    }

    fn read<T>(&self, body: impl FnOnce(&Transaction) -> Result<T>) -> Result<T> {
        let mut conn = self.conn.lock().unwrap();
        let tx = conn.transaction()?;
        body(&tx)
    }

    pub fn find(&self, id: &str) -> Result<Option<Record>> {
        self.read(|tx| get(tx, id))
    }

    pub fn load(&self, id: &str) -> Result<Record> {
        self.find(id)?.ok_or_else(|| StoreError::NotFound(format!("no agent {id}")))
    }

    pub fn lease(&self, id: &str) -> Result<Option<Lease>> {
        self.read(|tx| Ok(get_lease(tx, id)?.0))
    }

    pub fn ids(&self, sql: &str, args: &[&dyn rusqlite::ToSql]) -> Result<Vec<String>> {
        self.read(|tx| {
            let mut statement = tx.prepare(sql)?;
            let rows = statement.query_map(args, |r| r.get::<_, String>(0))?;
            Ok(rows.filter_map(|r| r.ok()).collect())
        })
    }

    pub fn scan_work(&self) -> Result<Vec<Record>> {
        let ids = self.ids("SELECT id FROM agents WHERE work = 1 ORDER BY id", &[])?;
        Ok(ids.iter().filter_map(|i| self.find(i).ok().flatten()).collect())
    }

    pub fn tree(&self, root: &str) -> Result<Vec<Record>> {
        let prefix = format!("{root}/");
        let ids = self.ids(
            "SELECT id FROM agents WHERE id = ? OR substr(id, 1, ?) = ? ORDER BY id",
            &[&root, &(root.len() as i64 + 1), &prefix],
        )?;
        Ok(ids.iter().filter_map(|i| self.find(i).ok().flatten()).collect())
    }

    pub fn roots(&self) -> Result<Vec<Record>> {
        let ids = self.ids("SELECT id FROM agents WHERE instr(id, '/') = 0 ORDER BY id", &[])?;
        Ok(ids.iter().filter_map(|i| self.find(i).ok().flatten()).collect())
    }

    /// Create-only: a spawn carried out twice creates one record.
    pub fn create(&self, record: Record) -> Result<bool> {
        self.write(|tx| {
            if get(tx, &record.id)?.is_some() {
                return Ok(false);
            }
            let mut fresh = record;
            fresh.revision = 0;
            save(tx, None, fresh, "created", Obj::new(), &[])?;
            Ok(true)
        })
    }

    pub fn try_acquire(&self, id: &str, owner: &str, ttl: f64, now: f64) -> Result<Option<Lease>> {
        self.write(|tx| {
            let record = get(tx, id)?;
            let (lease, epoch) = get_lease(tx, id)?;
            if record.as_ref().map(|r| r.ended()).unwrap_or(true)
                || lease.as_ref().is_some_and(|l| l.valid(now))
            {
                return Ok(None);
            }
            let new = Lease { owner: owner.into(), epoch: epoch + 1, expires: now + ttl };
            put_lease(tx, id, Some(&new), new.epoch)?;
            Ok(Some(new))
        })
    }

    pub fn renew(&self, id: &str, lease: &Lease, ttl: f64, now: f64) -> Result<Option<Lease>> {
        self.write(|tx| {
            let (current, epoch) = get_lease(tx, id)?;
            if current.as_ref() != Some(lease) || !lease.valid(now) {
                return Ok(None);
            }
            let new = Lease { owner: lease.owner.clone(), epoch: lease.epoch, expires: now + ttl };
            put_lease(tx, id, Some(&new), epoch)?;
            Ok(Some(new))
        })
    }

    pub fn release(&self, id: &str, lease: &Lease) -> Result<()> {
        self.write(|tx| {
            let (current, epoch) = get_lease(tx, id)?;
            if let Some(current) = current {
                if current.owner == lease.owner && current.epoch == lease.epoch {
                    put_lease(tx, id, None, epoch)?;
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
            let (current, epoch) = get_lease(tx, id)?;
            let current_ok = current
                .as_ref()
                .is_some_and(|c| c.owner == lease.owner && c.epoch == lease.epoch && c.valid(now));
            if !current_ok {
                return Err(StoreError::Fenced(format!(
                    "{id}: lease {}#{} is not current",
                    lease.owner, lease.epoch
                )));
            }
            let before = get(tx, id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            if before.step != expected_step {
                return Err(StoreError::Conflict(format!("{id}: expected step {expected_step}")));
            }
            let after = apply_outcome(&before, outcome, now)?;
            if after.ended() && !inbox_read(tx, id, before.inbox_applied)?.is_empty() {
                return Err(StoreError::Unread(format!("{id}: messages arrived before it could end")));
            }
            let (kind, crossings) = match outcome {
                Outcome::Fault(f) => ("fault", f.crossings.clone()),
                Outcome::Transition(t) => ("step", t.crossings.clone()),
            };
            let mut detail = Obj::new();
            detail.insert("from_state".into(), json!(before.state));
            let saved = save(tx, Some(&before), after, kind, detail, &crossings)?;
            put_lease(tx, id, None, epoch)?;
            Ok(saved)
        })
    }

    pub fn commit_control(
        &self,
        id: &str,
        expected_revision: i64,
        change: impl FnOnce(&Record) -> std::result::Result<Record, KernelError>,
        now: f64,
        kind: &str,
        detail: Obj,
    ) -> Result<Record> {
        self.write(|tx| {
            let before = get(tx, id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            if before.revision != expected_revision {
                return Err(StoreError::Conflict(format!("{id}: expected revision {expected_revision}")));
            }
            let (lease, _) = get_lease(tx, id)?;
            if lease.as_ref().is_some_and(|l| l.valid(now)) {
                return Err(StoreError::Busy(format!("{id} is running")));
            }
            let after = change(&before)?;
            if after == before {
                return Ok(before);
            }
            save(tx, Some(&before), after, kind, detail, &[])
        })
    }

    pub fn kill(&self, id: &str) -> Result<Record> {
        self.write(|tx| {
            let before = get(tx, id)?.ok_or_else(|| StoreError::NotFound(id.into()))?;
            let (_, epoch) = get_lease(tx, id)?;
            put_lease(tx, id, None, epoch + 1)?;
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
        self.write(|tx| {
            let record = get(tx, agent)?.ok_or_else(|| StoreError::NotFound(agent.into()))?;
            if record.ended() {
                return Err(StoreError::Ended(format!(
                    "{agent} has ended ({}); it takes no more messages",
                    record.status
                )));
            }
            if let Some(check) = check {
                check(&record).map_err(StoreError::Refused)?;
            }
            let exists: Option<i64> = tx
                .query_row("SELECT 1 FROM inbox WHERE agent = ? AND id = ?", [agent, message_id], |r| r.get(0))
                .optional()?;
            if exists.is_some() {
                return Ok(false);
            }
            let n: i64 = tx.query_row(
                "SELECT COALESCE(MAX(n), 0) + 1 FROM inbox WHERE agent = ?",
                [agent],
                |r| r.get(0),
            )?;
            tx.execute(
                "INSERT INTO inbox (agent, n, id, body) VALUES (?, ?, ?, ?)",
                params![agent, n, message_id, dumps(message)],
            )?;
            Ok(true)
        })
    }

    pub fn read_inbox(&self, agent: &str, after: i64) -> Result<Vec<Value>> {
        self.read(|tx| inbox_read(tx, agent, after))
    }

    pub fn setting(&self, name: &str) -> Result<Option<Value>> {
        self.read(|tx| {
            let value: Option<String> = tx
                .query_row("SELECT value FROM meta WHERE key = ?", [format!("setting:{name}")], |r| r.get(0))
                .optional()?;
            Ok(value.and_then(|v| serde_json::from_str(&v).ok()))
        })
    }

    pub fn set_setting(&self, name: &str, value: &Value) -> Result<()> {
        self.write(|tx| {
            tx.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                params![format!("setting:{name}"), dumps(value)],
            )?;
            Ok(())
        })
    }

    pub fn call_get(&self, key: &str) -> Result<Option<Value>> {
        self.read(|tx| {
            let body: Option<String> = tx
                .query_row("SELECT body FROM calls WHERE key = ?", [key], |r| r.get(0))
                .optional()?;
            Ok(body.and_then(|b| serde_json::from_str(&b).ok()))
        })
    }

    pub fn call_put(&self, key: &str, agent: &str, entry: &Value) -> Result<()> {
        self.write(|tx| {
            let mut body = entry.clone();
            body["agent"] = json!(agent);
            let exists: Option<i64> = tx
                .query_row("SELECT 1 FROM calls WHERE key = ?", [key], |r| r.get(0))
                .optional()?;
            if exists.is_some() {
                tx.execute("UPDATE calls SET body = ? WHERE key = ?", params![dumps(&body), key])?;
                return Ok(());
            }
            let n: i64 = tx.query_row(
                "SELECT COALESCE(MAX(n), 0) + 1 FROM calls WHERE agent = ?",
                [agent],
                |r| r.get(0),
            )?;
            tx.execute(
                "INSERT INTO calls (key, agent, n, body) VALUES (?, ?, ?, ?)",
                params![key, agent, n, dumps(&body)],
            )?;
            Ok(())
        })
    }
}
