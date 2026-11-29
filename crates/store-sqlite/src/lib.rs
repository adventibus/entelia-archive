//! The state store on SQLite (`store: {provider: sqlite, path}`): the tables and JSON bodies
//! the Python `SqliteStore` writes. Writes run `BEGIN IMMEDIATE`.

use entelia_kernel::{has_work, Lease, Record};
use entelia_store::pyjson::dumps;
use entelia_store::{
    inbox_row, lease_of, parse_record, stamped, Backend, Body, Ids, OrDb, Result, Store, StoreError, Tx,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;
use std::path::Path;
use std::sync::Mutex;

const SQLITE_SCHEMA: &str = "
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
CREATE TABLE IF NOT EXISTS docs    (kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                                    PRIMARY KEY (kind, id));
";

// ---- SQLite --------------------------------------------------------------------------------
struct SqliteTx<'a>(&'a rusqlite::Transaction<'a>);

impl Tx for SqliteTx<'_> {
    fn get(&mut self, id: &str) -> Result<Option<Record>> {
        let body: Option<String> = self.0
            .query_row("SELECT body FROM agents WHERE id = ?", [id], |r| r.get(0))
            .optional().db()?;
        body.map(|b| parse_record(&b)).transpose()
    }
    fn put(&mut self, record: &Record) -> Result<()> {
        self.0.execute(
            "INSERT OR REPLACE INTO agents (id, work, body) VALUES (?, ?, ?)",
            params![record.id, has_work(record) as i64, dumps(&record.to_value())],
        ).db()?;
        Ok(())
    }
    fn get_lease(&mut self, id: &str) -> Result<(Option<Lease>, i64)> {
        let row: Option<(Option<String>, i64, Option<f64>)> = self.0
            .query_row("SELECT owner, epoch, expires FROM leases WHERE id = ?", [id], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?))
            })
            .optional().db()?;
        Ok(lease_of(row))
    }
    fn put_lease(&mut self, id: &str, lease: Option<&Lease>, epoch: i64) -> Result<()> {
        self.0.execute(
            "INSERT OR REPLACE INTO leases (id, owner, epoch, expires) VALUES (?, ?, ?, ?)",
            params![id, lease.map(|l| l.owner.clone()), epoch, lease.map(|l| l.expires)],
        ).db()?;
        Ok(())
    }
    fn event_append(&mut self, root: &str, id: &str, event: &Value) -> Result<i64> {
        let found: Option<i64> = self.0
            .query_row("SELECT seq FROM events WHERE root = ? AND id = ?", [root, id], |r| r.get(0))
            .optional().db()?;
        if let Some(seq) = found {
            return Ok(seq);
        }
        let seq: i64 = self.0.query_row(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE root = ?", [root], |r| r.get(0),
        ).db()?;
        self.0.execute(
            "INSERT INTO events (root, seq, id, body) VALUES (?, ?, ?, ?)",
            params![root, seq, id, stamped(event, seq)],
        ).db()?;
        Ok(seq)
    }
    fn inbox_read(&mut self, agent: &str, after: i64) -> Result<Vec<Value>> {
        let mut statement =
            self.0.prepare("SELECT n, id, body FROM inbox WHERE agent = ? AND n > ? ORDER BY n").db()?;
        let rows = statement.query_map(params![agent, after], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?))
        }).db()?;
        let mut out = vec![];
        for row in rows {
            let (n, id, body) = row.db()?;
            out.push(inbox_row(n, id, &body));
        }
        Ok(out)
    }
    fn inbox_append(&mut self, agent: &str, id: &str, body: &str) -> Result<bool> {
        let exists: Option<i64> = self.0
            .query_row("SELECT 1 FROM inbox WHERE agent = ? AND id = ?", [agent, id], |r| r.get(0))
            .optional().db()?;
        if exists.is_some() {
            return Ok(false);
        }
        let n: i64 = self.0.query_row(
            "SELECT COALESCE(MAX(n), 0) + 1 FROM inbox WHERE agent = ?", [agent], |r| r.get(0),
        ).db()?;
        self.0.execute(
            "INSERT INTO inbox (agent, n, id, body) VALUES (?, ?, ?, ?)",
            params![agent, n, id, body],
        ).db()?;
        Ok(true)
    }
    fn history_append(&mut self, agent: &str, revision: i64, body: &str) -> Result<()> {
        self.0.execute(
            "INSERT INTO history (agent, revision, body) VALUES (?, ?, ?)",
            params![agent, revision, body],
        ).db()?;
        Ok(())
    }
    fn meta_get(&mut self, key: &str) -> Result<Option<String>> {
        self.0.query_row("SELECT value FROM meta WHERE key = ?", [key], |r| r.get(0)).optional().db()
    }
    fn meta_put(&mut self, key: &str, value: &str) -> Result<()> {
        self.0.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", params![key, value]).db()?;
        Ok(())
    }
    fn call_get(&mut self, key: &str) -> Result<Option<String>> {
        self.0.query_row("SELECT body FROM calls WHERE key = ?", [key], |r| r.get(0)).optional().db()
    }
    fn call_put(&mut self, key: &str, agent: &str, body: &str) -> Result<()> {
        let exists: Option<i64> = self.0
            .query_row("SELECT 1 FROM calls WHERE key = ?", [key], |r| r.get(0))
            .optional().db()?;
        if exists.is_some() {
            self.0.execute("UPDATE calls SET body = ? WHERE key = ?", params![body, key]).db()?;
            return Ok(());
        }
        let n: i64 = self.0.query_row(
            "SELECT COALESCE(MAX(n), 0) + 1 FROM calls WHERE agent = ?", [agent], |r| r.get(0),
        ).db()?;
        self.0.execute(
            "INSERT INTO calls (key, agent, n, body) VALUES (?, ?, ?, ?)",
            params![key, agent, n, body],
        ).db()?;
        Ok(())
    }
    fn history_read(&mut self, agent: &str) -> Result<Vec<(i64, String)>> {
        let mut statement = self.0.prepare("SELECT revision, body FROM history WHERE agent = ? ORDER BY revision").db()?;
        let rows = statement.query_map([agent], |r| Ok((r.get(0)?, r.get(1)?))).db()?;
        rows.collect::<std::result::Result<Vec<_>, _>>().db()
    }
    fn events_read(&mut self, root: &str, after: i64) -> Result<Vec<String>> {
        let mut statement = self.0.prepare("SELECT body FROM events WHERE root = ? AND seq > ? ORDER BY seq").db()?;
        let rows = statement.query_map(params![root, after], |r| r.get(0)).db()?;
        rows.collect::<std::result::Result<Vec<String>, _>>().db()
    }
    fn calls_of(&mut self, agent: &str) -> Result<Vec<String>> {
        let mut statement = self.0.prepare("SELECT body FROM calls WHERE agent = ? ORDER BY n").db()?;
        let rows = statement.query_map([agent], |r| r.get(0)).db()?;
        rows.collect::<std::result::Result<Vec<String>, _>>().db()
    }
    fn doc_get(&mut self, kind: &str, id: &str) -> Result<Option<String>> {
        self.0.query_row("SELECT body FROM docs WHERE kind = ? AND id = ?", [kind, id], |r| r.get(0)).optional().db()
    }
    fn doc_put(&mut self, kind: &str, id: &str, body: &str) -> Result<()> {
        self.0.execute("INSERT OR REPLACE INTO docs (kind, id, body) VALUES (?, ?, ?)", params![kind, id, body]).db()?;
        Ok(())
    }
    fn doc_delete(&mut self, kind: &str, id: &str) -> Result<()> {
        self.0.execute("DELETE FROM docs WHERE kind = ? AND id = ?", [kind, id]).db()?;
        Ok(())
    }
    fn doc_list(&mut self, kind: &str, prefix: &str) -> Result<Vec<(String, String)>> {
        let mut statement = self.0.prepare("SELECT id, body FROM docs WHERE kind = ? AND substr(id, 1, ?) = ? ORDER BY id").db()?;
        let rows = statement.query_map(params![kind, prefix.len() as i64, prefix], |r| Ok((r.get(0)?, r.get(1)?))).db()?;
        rows.collect::<std::result::Result<Vec<_>, _>>().db()
    }
    fn ids(&mut self, which: Ids) -> Result<Vec<String>> {
        let collect = |mut statement: rusqlite::Statement, args: &[&dyn rusqlite::ToSql]| -> Result<Vec<String>> {
            let rows = statement.query_map(args, |r| r.get::<_, String>(0)).db()?;
            Ok(rows.filter_map(|r| r.ok()).collect())
        };
        match which {
            Ids::Work => collect(self.0.prepare("SELECT id FROM agents WHERE work = 1 ORDER BY id").db()?, &[]),
            Ids::Roots => collect(self.0.prepare("SELECT id FROM agents WHERE instr(id, '/') = 0 ORDER BY id").db()?, &[]),
            Ids::Tree(root) => {
                let prefix = format!("{root}/");
                collect(
                    self.0.prepare("SELECT id FROM agents WHERE id = ? OR substr(id, 1, ?) = ? ORDER BY id").db()?,
                    &[&root, &(root.len() as i64 + 1), &prefix],
                )
            }
        }
    }
}



struct Sqlite {
    conn: Mutex<Connection>,
    path: String,
}

impl Backend for Sqlite {
    fn run(&self, write: bool, body: &mut Body<'_>) -> Result<()> {
        let mut conn = self.conn.lock().unwrap();
        let behavior = if write {
            rusqlite::TransactionBehavior::Immediate
        } else {
            rusqlite::TransactionBehavior::Deferred
        };
        let tx = conn.transaction_with_behavior(behavior).db()?;
        body(&mut SqliteTx(&tx))?;
        tx.commit().db()
    }

    fn describe(&self) -> String {
        self.path.clone()
    }
}

/// A SQLite store at `path` (created when missing).
pub fn open(path: &Path) -> Result<Store> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| StoreError::Db(e.to_string()))?;
    }
    let conn = Connection::open(path).db()?;
    conn.busy_timeout(std::time::Duration::from_secs(10)).db()?;
    conn.pragma_update(None, "journal_mode", "WAL").db()?;
    conn.execute_batch(SQLITE_SCHEMA).db()?;
    Store::new(Box::new(Sqlite { conn: Mutex::new(conn), path: path.display().to_string() }))
}

/// `store: {provider: sqlite, path?}`: `path` relative to the configuration's folder.
pub fn factory(settings: &serde_json::Map<String, Value>, base: &Path) -> Result<Store> {
    entelia_store::known_settings(settings, &["path", "busy_timeout"])?;
    let path = settings.get("path").and_then(Value::as_str).unwrap_or("entelia.db");
    let path = if Path::new(path).is_absolute() { Path::new(path).to_path_buf() } else { base.join(path) };
    open(&path)
}
