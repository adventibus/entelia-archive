//! The state store on PostgreSQL (`store: {provider: postgres, dsn, schema}`): the tables and
//! JSON bodies the Python `PostgresStore` writes, in a schema of their own. Writes run
//! `SERIALIZABLE` and run again from the start on a serialization conflict or a deadlock; reads
//! run `REPEATABLE READ READ ONLY`. The client is synchronous and keeps a runtime of its own, so
//! every operation runs on a thread of its own, never on an async worker thread.

use entelia_kernel::{has_work, Lease, Record};
use entelia_store::pyjson::dumps;
use entelia_store::{
    inbox_row, lease_of, parse_record, stamped, Backend, Body, Ids, Result, Store, StoreError, Tx,
};
use serde_json::Value;
use std::sync::Mutex;

/// How many times a write runs again after a serialization conflict.
const RETRIES: u32 = 40;

/// The same tables as the Python `PostgresStore` (entelia/providers/store/postgres).
const POSTGRES_SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS agents  (id TEXT PRIMARY KEY, work BOOLEAN NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS agents_work ON agents(work) WHERE work;
CREATE TABLE IF NOT EXISTS leases  (id TEXT PRIMARY KEY, owner TEXT, epoch BIGINT NOT NULL,
                                    expires DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS inbox   (agent TEXT NOT NULL, n BIGINT NOT NULL, id TEXT NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (agent, id));
CREATE INDEX IF NOT EXISTS inbox_n ON inbox(agent, n);
CREATE TABLE IF NOT EXISTS events  (root TEXT NOT NULL, seq BIGINT NOT NULL, id TEXT NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (root, seq), UNIQUE (root, id));
CREATE TABLE IF NOT EXISTS history (agent TEXT NOT NULL, revision BIGINT NOT NULL,
                                    body TEXT NOT NULL, PRIMARY KEY (agent, revision));
CREATE TABLE IF NOT EXISTS calls   (key TEXT PRIMARY KEY, agent TEXT NOT NULL, n BIGINT NOT NULL,
                                    body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS calls_agent ON calls(agent, n);
CREATE TABLE IF NOT EXISTS meta    (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS docs    (kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                                    PRIMARY KEY (kind, id))
";

/// A conflict (serialization failure, deadlock) is `Retry`: the operation runs again.
fn pg(e: postgres::Error) -> StoreError {
    let code = e.code();
    if code == Some(&postgres::error::SqlState::T_R_SERIALIZATION_FAILURE)
        || code == Some(&postgres::error::SqlState::T_R_DEADLOCK_DETECTED)
    {
        return StoreError::Retry(e.to_string());
    }
    StoreError::Db(e.to_string())
}

// ---- PostgreSQL ----------------------------------------------------------------------------
struct PgTx<'a, 'b>(&'a mut postgres::Transaction<'b>);

impl Tx for PgTx<'_, '_> {
    fn get(&mut self, id: &str) -> Result<Option<Record>> {
        let row = self.0.query_opt("SELECT body FROM agents WHERE id = $1", &[&id]).map_err(pg)?;
        row.map(|r| parse_record(&r.get::<_, String>(0))).transpose()
    }
    fn put(&mut self, record: &Record) -> Result<()> {
        self.0.execute(
            "INSERT INTO agents (id, work, body) VALUES ($1, $2, $3) \
             ON CONFLICT (id) DO UPDATE SET work = EXCLUDED.work, body = EXCLUDED.body",
            &[&record.id, &has_work(record), &dumps(&record.to_value())],
        ).map_err(pg)?;
        Ok(())
    }
    fn get_lease(&mut self, id: &str) -> Result<(Option<Lease>, i64)> {
        let row = self.0.query_opt("SELECT owner, epoch, expires FROM leases WHERE id = $1", &[&id]).map_err(pg)?;
        Ok(lease_of(row.map(|r| (r.get(0), r.get(1), r.get(2)))))
    }
    fn put_lease(&mut self, id: &str, lease: Option<&Lease>, epoch: i64) -> Result<()> {
        self.0.execute(
            "INSERT INTO leases (id, owner, epoch, expires) VALUES ($1, $2, $3, $4) \
             ON CONFLICT (id) DO UPDATE SET owner = EXCLUDED.owner, epoch = EXCLUDED.epoch, \
             expires = EXCLUDED.expires",
            &[&id, &lease.map(|l| l.owner.clone()), &epoch, &lease.map(|l| l.expires)],
        ).map_err(pg)?;
        Ok(())
    }
    fn event_append(&mut self, root: &str, id: &str, event: &Value) -> Result<i64> {
        if let Some(row) = self.0.query_opt("SELECT seq FROM events WHERE root = $1 AND id = $2", &[&root, &id]).map_err(pg)? {
            return Ok(row.get(0));
        }
        let seq: i64 = self.0
            .query_one("SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE root = $1", &[&root]).map_err(pg)?
            .get(0);
        self.0.execute(
            "INSERT INTO events (root, seq, id, body) VALUES ($1, $2, $3, $4)",
            &[&root, &seq, &id, &stamped(event, seq)],
        ).map_err(pg)?;
        Ok(seq)
    }
    fn inbox_read(&mut self, agent: &str, after: i64) -> Result<Vec<Value>> {
        let rows = self.0.query("SELECT n, id, body FROM inbox WHERE agent = $1 AND n > $2 ORDER BY n", &[&agent, &after]).map_err(pg)?;
        Ok(rows.iter().map(|r| inbox_row(r.get(0), r.get(1), &r.get::<_, String>(2))).collect())
    }
    fn inbox_append(&mut self, agent: &str, id: &str, body: &str) -> Result<bool> {
        if self.0.query_opt("SELECT 1 FROM inbox WHERE agent = $1 AND id = $2", &[&agent, &id]).map_err(pg)?.is_some() {
            return Ok(false);
        }
        let n: i64 = self.0
            .query_one("SELECT COALESCE(MAX(n), 0) + 1 FROM inbox WHERE agent = $1", &[&agent]).map_err(pg)?
            .get(0);
        self.0.execute("INSERT INTO inbox (agent, n, id, body) VALUES ($1, $2, $3, $4)", &[&agent, &n, &id, &body]).map_err(pg)?;
        Ok(true)
    }
    fn history_append(&mut self, agent: &str, revision: i64, body: &str) -> Result<()> {
        self.0.execute("INSERT INTO history (agent, revision, body) VALUES ($1, $2, $3)", &[&agent, &revision, &body]).map_err(pg)?;
        Ok(())
    }
    fn meta_get(&mut self, key: &str) -> Result<Option<String>> {
        Ok(self.0.query_opt("SELECT value FROM meta WHERE key = $1", &[&key]).map_err(pg)?.map(|r| r.get(0)))
    }
    fn meta_put(&mut self, key: &str, value: &str) -> Result<()> {
        self.0.execute(
            "INSERT INTO meta (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            &[&key, &value],
        ).map_err(pg)?;
        Ok(())
    }
    fn call_get(&mut self, key: &str) -> Result<Option<String>> {
        Ok(self.0.query_opt("SELECT body FROM calls WHERE key = $1", &[&key]).map_err(pg)?.map(|r| r.get(0)))
    }
    fn call_put(&mut self, key: &str, agent: &str, body: &str) -> Result<()> {
        if self.0.query_opt("SELECT 1 FROM calls WHERE key = $1", &[&key]).map_err(pg)?.is_some() {
            self.0.execute("UPDATE calls SET body = $1 WHERE key = $2", &[&body, &key]).map_err(pg)?;
            return Ok(());
        }
        let n: i64 = self.0
            .query_one("SELECT COALESCE(MAX(n), 0) + 1 FROM calls WHERE agent = $1", &[&agent]).map_err(pg)?
            .get(0);
        self.0.execute("INSERT INTO calls (key, agent, n, body) VALUES ($1, $2, $3, $4)", &[&key, &agent, &n, &body]).map_err(pg)?;
        Ok(())
    }
    fn history_read(&mut self, agent: &str) -> Result<Vec<(i64, String)>> {
        let rows = self.0.query("SELECT revision, body FROM history WHERE agent = $1 ORDER BY revision", &[&agent]).map_err(pg)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1))).collect())
    }
    fn events_read(&mut self, root: &str, after: i64) -> Result<Vec<String>> {
        let rows = self.0.query("SELECT body FROM events WHERE root = $1 AND seq > $2 ORDER BY seq", &[&root, &after]).map_err(pg)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }
    fn calls_of(&mut self, agent: &str) -> Result<Vec<String>> {
        let rows = self.0.query("SELECT body FROM calls WHERE agent = $1 ORDER BY n", &[&agent]).map_err(pg)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }
    fn doc_get(&mut self, kind: &str, id: &str) -> Result<Option<String>> {
        Ok(self.0.query_opt("SELECT body FROM docs WHERE kind = $1 AND id = $2", &[&kind, &id]).map_err(pg)?.map(|r| r.get(0)))
    }
    fn doc_put(&mut self, kind: &str, id: &str, body: &str) -> Result<()> {
        self.0.execute(
            "INSERT INTO docs (kind, id, body) VALUES ($1, $2, $3) ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body",
            &[&kind, &id, &body],
        ).map_err(pg)?;
        Ok(())
    }
    fn doc_delete(&mut self, kind: &str, id: &str) -> Result<()> {
        self.0.execute("DELETE FROM docs WHERE kind = $1 AND id = $2", &[&kind, &id]).map_err(pg)?;
        Ok(())
    }
    fn doc_list(&mut self, kind: &str, prefix: &str) -> Result<Vec<(String, String)>> {
        let length = prefix.chars().count() as i32;
        let rows = self.0.query("SELECT id, body FROM docs WHERE kind = $1 AND left(id, $2) = $3 ORDER BY id", &[&kind, &length, &prefix]).map_err(pg)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1))).collect())
    }
    fn ids(&mut self, which: Ids) -> Result<Vec<String>> {
        let rows = match which {
            Ids::Work => self.0.query("SELECT id FROM agents WHERE work ORDER BY id", &[]).map_err(pg)?,
            Ids::Roots => self.0.query("SELECT id FROM agents WHERE strpos(id, '/') = 0 ORDER BY id", &[]).map_err(pg)?,
            Ids::Tree(root) => {
                let prefix = format!("{root}/");
                let length = root.chars().count() as i32 + 1;
                self.0.query("SELECT id FROM agents WHERE id = $1 OR left(id, $2) = $3 ORDER BY id", &[&root, &length, &prefix]).map_err(pg)?
            }
        };
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }
}


struct Postgres {
    client: Mutex<postgres::Client>,
    schema: String,
}

impl Backend for Postgres {
    fn run(&self, write: bool, body: &mut Body<'_>) -> Result<()> {
        let mut guard = self.client.lock().unwrap();
        let client: &mut postgres::Client = &mut guard;
        std::thread::scope(|s| {
            s.spawn(move || {
                let level = if write {
                    postgres::IsolationLevel::Serializable
                } else {
                    postgres::IsolationLevel::RepeatableRead
                };
                let mut last = None;
                for attempt in 0..RETRIES {
                    let mut tx = client.build_transaction().isolation_level(level).read_only(!write).start().map_err(pg)?;
                    let done = match body(&mut PgTx(&mut tx)) {
                        Ok(()) => tx.commit().map_err(pg),
                        Err(e) => Err(e),
                    };
                    match done {
                        Err(StoreError::Retry(m)) => {
                            last = Some(m);
                            let pause = (0.002 * 2f64.powi(attempt as i32)).min(0.1) * rand::random::<f64>();
                            std::thread::sleep(std::time::Duration::from_secs_f64(pause));
                        }
                        other => return other,
                    }
                }
                Err(StoreError::Db(format!("PostgreSQL: still conflicting after {RETRIES} tries: {}", last.unwrap_or_default())))
            })
            .join()
            .map_err(|_| StoreError::Db("a PostgreSQL operation panicked".into()))?
        })
    }

    fn describe(&self) -> String {
        format!("postgres (schema {})", self.schema)
    }
}

/// A store in `schema` (created when missing, under an advisory lock so that concurrent openers
/// never see half a schema).
pub fn open(dsn: &str, schema: &str) -> Result<Store> {
    let client = std::thread::scope(|s| {
        s.spawn(|| -> Result<postgres::Client> {
            let mut client = postgres::Client::connect(dsn, postgres::NoTls)
                .map_err(|e| StoreError::Db(format!("cannot connect to PostgreSQL: {e}")))?;
            let quoted = format!("\"{}\"", schema.replace('"', "\"\""));
            let mut tx = client.transaction().map_err(pg)?;
            tx.execute("SELECT pg_advisory_xact_lock(hashtext($1))", &[&format!("entelia:{schema}")]).map_err(pg)?;
            tx.batch_execute(&format!("CREATE SCHEMA IF NOT EXISTS {quoted}; SET LOCAL search_path TO {quoted};")).map_err(pg)?;
            tx.batch_execute(POSTGRES_SCHEMA).map_err(pg)?;
            tx.commit().map_err(pg)?;
            client.batch_execute(&format!("SET search_path TO {quoted}")).map_err(pg)?;
            Ok(client)
        })
        .join()
        .map_err(|_| StoreError::Db("the PostgreSQL connection thread failed".into()))?
    })?;
    Store::new(Box::new(Postgres { client: Mutex::new(client), schema: schema.into() }))
}

/// `store: {provider: postgres, dsn, schema?}`.
pub fn factory(settings: &serde_json::Map<String, Value>, _base: &std::path::Path) -> Result<Store> {
    entelia_store::known_settings(settings, &["dsn", "schema", "connect_timeout"])?;
    let Some(dsn) = settings.get("dsn").and_then(Value::as_str) else {
        return Err(StoreError::Refused("a postgres store needs a dsn".into()));
    };
    open(dsn, settings.get("schema").and_then(Value::as_str).unwrap_or("entelia"))
}
