//! The protocol-3 engine service (docs/plans/0.0.5.md §5, §6): runs, the scheduler, worker sessions
//! and tasks, over the engine logic of `crate::exec` (formal/specs/Engine.tla).
//!
//! A run is one document (its definitions, the engine state K + D, timer deadlines, leases and the
//! credentials issued for them); every engine action is one store write transaction that loads it,
//! applies the action through `crate::exec`, and stores it only if it changed (the body may run
//! again on a retry; it depends only on the transaction and its inputs). Notifications follow the
//! commit.
//!
//! Authority. A worker's report is authenticated by the credential issued with its task (kept after
//! the lease ends, so a lost worker's late report of the current epoch is still journaled), never by
//! its session or a path. A report that is not for the current run or epoch gets the first answer
//! for it and changes nothing.

pub mod api;
pub mod defs;

use crate::exec::{self, EffectInfo, EffectReport, InvSt, MemState, Outcome, Receipt, Report, RunConfig, State as _};
use entelia_kernel::exec::{Def, Defs, Env, KView, Kind, Life, Mem, MsgId, Obs, Pid, Sig};
use entelia_store::{Store, StoreError, Tx};
use entelia_workspace::Workspace;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex, MutexGuard};
use tokio::sync::Notify;

pub const RUN: &str = "run3";
pub const DEF: &str = "def3";
pub const EVENT: &str = "ev3";
pub const EVENT_RUN: &str = "ev3r";
/// Arguments, contexts and inline values above this are refused (larger data goes by reference).
pub const INLINE_LIMIT: usize = 64 * 1024;

pub fn now() -> f64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn token() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// An error with an HTTP status, a stable code and details.
#[derive(Debug, Clone)]
pub struct Fail {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
    pub details: Value,
}

pub fn fail(status: u16, code: &'static str, message: impl Into<String>) -> Fail {
    Fail { status, code, message: message.into(), details: Value::Null }
}

impl Fail {
    pub fn with(mut self, details: Value) -> Fail {
        self.details = details;
        self
    }
}

impl From<exec::Refused> for Fail {
    fn from(e: exec::Refused) -> Fail {
        fail(409, "refused", e.0)
    }
}

impl From<StoreError> for Fail {
    fn from(e: StoreError) -> Fail {
        match e {
            StoreError::NotFound(m) => fail(404, "not_found", m),
            other => {
                eprintln!("store error: {other}");
                fail(500, "store", "the store failed; see the engine's log")
            }
        }
    }
}

// ---------------------------------------------------------------------------------------------
// Runs

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StepLease {
    pub ep: u32,
    pub deadline: f64,
    pub credential: String,
    pub session: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InvLease {
    pub ep: u32,
    pub deadline: f64,
    pub credential: String,
    pub session: String,
}

/// The credential issued with an invocation's latest epoch (kept after the lease ends).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Issued {
    pub ep: u32,
    pub credential: String,
    pub result: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Asked {
    pub credential: String,
    pub session: String,
    pub deadline: f64,
    pub result: String,
}

/// One run: definitions, engine state, deadlines, leases, issued credentials, answers to replay.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunDoc {
    pub id: String,
    pub agent: String,
    pub input: Value,
    pub created: f64,
    pub defs: BTreeMap<String, Def>,
    pub state: MemState,
    pub timers: BTreeMap<Pid, f64>,
    pub steps: BTreeMap<String, StepLease>,
    pub invs: BTreeMap<Pid, InvLease>,
    pub issued: BTreeMap<Pid, Issued>,
    /// The answer given to the report of an invocation's epoch (replayed to a repeat).
    pub answered: BTreeMap<Pid, (u32, Value)>,
    /// Errors reported with failed invocations (data; the kernel keeps only the resolution).
    pub errors: BTreeMap<Pid, Value>,
    /// Why an agent's run faulted or was refused: {step, ep, kind, reason}.
    pub faults: BTreeMap<String, Value>,
    pub asked: BTreeMap<Pid, Asked>,
    /// Reconcile answers recorded, by the credential of their task (a resend is answered again).
    #[serde(default)]
    pub reconciled: BTreeMap<Pid, String>,
    /// Operation id -> the first answer (management actions), newest last.
    pub ops: Vec<(String, Value)>,
    pub msgs: u64,
    pub workspace: Option<String>,
    pub updated: f64,
    /// Effect symbol -> the workspace access it declares (none, read, write).
    #[serde(default)]
    pub needs: BTreeMap<String, String>,
}

impl RunDoc {
    pub fn ended(&self) -> bool {
        self.state.k.agents.get(&self.id).is_some_and(|a| a.life.ended())
    }
    pub fn status(&self) -> &'static str {
        match self.state.k.agents.get(&self.id) {
            None => "unknown",
            Some(a) => match (a.life, a.how) {
                (Life::Done, entelia_kernel::exec::How::Finish) => "done",
                (Life::Done, entelia_kernel::exec::How::Fail) => "failed",
                (Life::Done, _) | (Life::Killed, _) => "ended",
                _ => {
                    if self.state.k.agents.values().any(|x| x.life == Life::Faulted)
                        || self.state.journal.values().any(|i| i.st == InvSt::Unknown)
                        || self.state.journal.iter().any(|(p, i)| i.st == InvSt::Running && self.effect_of(p) == Some("human:ask"))
                    {
                        "attention"
                    } else if self.state.k.agents.values().any(|x| x.life == Life::Stopped) {
                        "stopped"
                    } else {
                        "running"
                    }
                }
            },
        }
    }
    pub fn effect_of(&self, p: &Pid) -> Option<&str> {
        self.state.k.proms.get(p).and_then(|r| r.effect.as_deref())
    }
    /// The input of an agent: the run's for the root, the spawn promise's arguments for a child.
    pub fn input_of(&self, a: &str) -> Value {
        match self.state.k.agents.get(a).and_then(|x| x.pp.clone()) {
            Some(pp) => self.state.k.proms.get(&pp).and_then(|r| r.args.clone()).unwrap_or(Value::Null),
            None => self.input.clone(),
        }
    }
    fn op(&self, op: &str) -> Option<Value> {
        self.ops.iter().find(|(k, _)| k == op).map(|(_, v)| v.clone())
    }
    fn remember(&mut self, op: Option<&str>, answer: &Value) {
        if let Some(op) = op {
            self.ops.push((op.into(), answer.clone()));
            if self.ops.len() > 500 {
                self.ops.remove(0);
            }
        }
    }
}

/// The engine's environment: a child's id is its spawn promise's id, unless a limit refuses it.
pub struct ProdEnv {
    pub max_agents: usize,
    pub agents: usize,
}

impl Env for ProdEnv {
    fn child_for(&self, p: &Pid, _def: &str) -> Option<String> {
        (self.agents < self.max_agents).then(|| p.to_string())
    }
}

pub fn env_of(doc: &RunDoc) -> ProdEnv {
    ProdEnv { max_agents: 1000, agents: doc.state.k.agents.len() }
}

/// After any action: new timer promises get their absolute deadline; resolved timers, released
/// leases and old receipts are forgotten.
fn sync(doc: &mut RunDoc, now: f64) {
    for (p, r) in &doc.state.k.proms {
        if r.kind == Kind::Timer && r.obs == Obs::Pending && !doc.timers.contains_key(p) {
            let secs = r.args.as_ref().and_then(Value::as_f64).unwrap_or(0.0).max(0.0);
            doc.timers.insert(p.clone(), now + secs);
        }
    }
    let proms = &doc.state.k.proms;
    doc.timers.retain(|p, _| proms.get(p).is_some_and(|r| r.obs == Obs::Pending));
    let lease = doc.state.lease.clone();
    doc.steps.retain(|a, l| lease.get(a).is_some_and(|x| x.held && x.ep == l.ep));
    let journal = doc.state.journal.clone();
    doc.invs.retain(|p, l| journal.get(p).is_some_and(|i| i.ep == l.ep && matches!(i.st, InvSt::Running | InvSt::CancelReq)));
    doc.asked.retain(|p, _| journal.get(p).is_some_and(|i| i.st == InvSt::Unknown));
    // a receipt is needed only to answer a resend of an agent's latest runs
    let steps: BTreeMap<String, u32> = doc.state.k.agents.iter().map(|(a, x)| (a.clone(), x.step)).collect();
    doc.state.receipts.retain(|(a, k, _), _| steps.get(a).is_none_or(|s| k + 2 >= *s));
}

// ---------------------------------------------------------------------------------------------
// Sessions

#[derive(Debug, Clone, Serialize)]
pub struct Session {
    pub id: String,
    pub worker: String,
    pub language: String,
    /// Agent definitions served (name@version).
    pub agents: BTreeSet<String>,
    /// Effects served (name@version).
    pub effects: BTreeSet<String>,
    pub last: f64,
    pub started: f64,
}

pub struct Service {
    pub store: Store,
    pub files: Box<dyn Workspace>,
    pub token: Option<String>,
    pub sessions: Mutex<BTreeMap<String, Session>>,
    /// Sessions known to have ended (closed, or missed their beats).
    pub closed: Mutex<BTreeSet<String>>,
    /// Poll operation -> the tasks it was answered with (per session, newest few).
    pub polls: Mutex<BTreeMap<String, Vec<(String, Vec<Value>)>>>,
    /// Taking tasks and recording a poll's answer happen under this lock, one poll at a time.
    pub poll_lock: Mutex<()>,
    pub notify: Notify,
    pub started: f64,
    pub step_ttl: f64,
    pub inv_ttl: f64,
    pub beat_ttl: f64,
    pub store_kind: String,
    pub workspace_kind: String,
    /// The runtime manager that attached last (its API URL, and when): process management.
    pub runtime: Mutex<Option<(String, f64)>>,
}

pub type Svc = Arc<Service>;

/// Workspace access, ordered: none < read < write.
fn access(a: &str) -> u8 {
    match a {
        "write" => 2,
        "read" => 1,
        _ => 0,
    }
}

/// A run or workspace id: one path segment, 1 to 128 of A-Z a-z 0-9 . _ -, not only dots.
fn id_ok(id: &str) -> bool {
    !id.is_empty() && id.len() <= 128 && id.chars().all(|c| c.is_ascii_alphanumeric() || "._-".contains(c)) && !id.chars().all(|c| c == '.')
}

/// A lease length in seconds from the environment (tests shorten them), else the default.
fn secs(var: &str, default: f64) -> f64 {
    std::env::var(var).ok().and_then(|v| v.parse::<f64>().ok()).filter(|v| *v > 0.0).unwrap_or(default)
}

impl Service {
    pub fn new(store: Store, files: Box<dyn Workspace>, token: Option<String>, store_kind: &str, workspace_kind: &str) -> Svc {
        let s = Arc::new(Service {
            store, files, token, sessions: Mutex::new(BTreeMap::new()), closed: Mutex::new(BTreeSet::new()),
            polls: Mutex::new(BTreeMap::new()), poll_lock: Mutex::new(()), notify: Notify::new(), started: now(),
            step_ttl: secs("ENTELIA_STEP_TTL", 60.0), inv_ttl: secs("ENTELIA_INVOCATION_TTL", 300.0), beat_ttl: secs("ENTELIA_BEAT_TTL", 30.0), store_kind: store_kind.into(), workspace_kind: workspace_kind.into(),
            runtime: Mutex::new(None),
        });
        for e in defs::builtin_effects() {
            let _ = s.publish(&e);
        }
        s
    }

    /// A lease's session is dead only if it is known to have ended, or if it is unknown after the
    /// restart grace period (workers reconnect within a beat).
    fn dead(&self, session: &str, t: f64) -> bool {
        lock(&self.closed).contains(session) || (!lock(&self.sessions).contains_key(session) && t - self.started > self.beat_ttl)
    }

    // ---- events ------------------------------------------------------------------------------
    fn event(tx: &mut dyn Tx, kind: &str, run: &str, detail: Value, at: f64) -> Result<u64, StoreError> {
        let n: u64 = tx.meta_get("ev3_seq")?.and_then(|s| s.parse().ok()).unwrap_or(0) + 1;
        tx.meta_put("ev3_seq", &n.to_string())?;
        let body = json!({"seq": n, "kind": kind, "run": run, "at": at, "time": rfc3339(at), "detail": detail}).to_string();
        tx.doc_put(EVENT, &format!("{n:016}"), &body)?;
        if !run.is_empty() {
            tx.doc_put(EVENT_RUN, &format!("{run}/{n:016}"), &body)?;
        }
        Ok(n)
    }

    /// Events after `since` (all, or one run's), at most `limit`.
    /// The newest event's number (0 before any).
    pub fn events_head(&self) -> Result<u64, Fail> {
        Ok(self.store.read(|tx| tx.meta_get("ev3_seq"))?.and_then(|s| s.parse().ok()).unwrap_or(0))
    }

    pub fn events(&self, since: u64, run: Option<&str>, limit: usize) -> Result<Vec<Value>, Fail> {
        let rows = match run {
            Some(r) => self.store.read({
                let p = format!("{r}/");
                move |tx| tx.doc_list(EVENT_RUN, &p)
            })?,
            None => self.store.read(|tx| tx.doc_list(EVENT, ""))?,
        };
        Ok(rows
            .into_iter()
            .filter_map(|(_, t)| serde_json::from_str::<Value>(&t).ok())
            .filter(|e| e["seq"].as_u64().unwrap_or(0) > since)
            .take(limit)
            .collect())
    }

    // ---- definitions -------------------------------------------------------------------------
    /// Publish (and compile) a definition; the same version with another digest is refused.
    pub fn publish(&self, d: &Value) -> Result<Value, Fail> {
        let kind = d["kind"].as_str().unwrap_or("");
        let (name, version) = (d["name"].as_str().unwrap_or(""), d["version"].as_str().unwrap_or(""));
        let dig = defs::digest(d);
        if let Some(given) = d["digest"].as_str() {
            if given != dig {
                return Err(fail(400, "digest", format!("digest {given} does not match the definition")).with(json!({"engine": dig})));
            }
        }
        let (compiled, analysis) = match kind {
            "agent" => {
                let (def, problems) = defs::compile_agent(d);
                match def {
                    Some(def) => {
                        let a = defs::analyse(&def);
                        (serde_json::to_value(def).unwrap_or_default(), a)
                    }
                    None => return Err(fail(400, "compile", format!("{name}@{version} does not compile")).with(json!({"problems": problems}))),
                }
            }
            "effect" => match defs::compile_effect(d) {
                Ok(info) => (serde_json::to_value(info).unwrap_or_default(), Value::Null),
                Err(p) => return Err(fail(400, "compile", format!("{name}@{version} does not compile")).with(json!({"problems": p}))),
            },
            _ => return Err(fail(400, "bad_request", "kind is agent or effect")),
        };
        let id = format!("{kind}:{}", defs::id_of(name, version));
        let mut def = d.clone();
        def["digest"] = json!(dig);
        let row = json!({"kind": kind, "name": name, "version": version, "digest": dig, "definition": def,
                         "compiled": compiled, "analysis": analysis, "lifecycle": "active", "published": now()});
        let out = self.tx(|tx, _slot| {
            if let Some(old) = tx.doc_get(DEF, &id).map_err(Ok)? {
                let old: Value = serde_json::from_str(&old).unwrap_or(Value::Null);
                if old["digest"] != row["digest"] {
                    return Err(Err(fail(409, "digest", format!("{id} is already published with another digest")).with(json!({"published": old["digest"]}))));
                }
                return Ok(json!({"id": id, "digest": dig, "analysis": analysis, "new": false}));
            }
            tx.doc_put(DEF, &id, &row.to_string()).map_err(Ok)?;
            Service::event(tx, "definition.published", "", json!({"id": id}), now()).map_err(Ok)?;
            Ok(json!({"id": id, "digest": dig, "analysis": analysis, "new": true}))
        })?;
        Ok(out)
    }

    pub fn definitions(&self, kind: &str) -> Result<Vec<Value>, Fail> {
        Ok(self.store.docs(DEF, &format!("{kind}:"))?)
    }

    pub fn definition(&self, kind: &str, name: &str, version: &str) -> Result<Value, Fail> {
        self.store.doc(DEF, &format!("{kind}:{}", defs::id_of(name, version)))?.ok_or_else(|| fail(404, "not_found", format!("no {kind} {name}@{version}")))
    }

    fn versions_of(&self, kind: &str, name: &str) -> Result<Vec<String>, Fail> {
        Ok(self
            .definitions(kind)?
            .into_iter()
            .filter(|d| d["name"].as_str() == Some(name) && d["lifecycle"].as_str() != Some("retired"))
            .filter_map(|d| d["version"].as_str().map(String::from))
            .collect())
    }

    /// Link a run: the closure of agent imports from the root, effects pinned to versions.
    pub fn link(&self, agent: &str, range: &str) -> Result<(String, BTreeMap<String, Def>, RunConfig, BTreeMap<String, String>), Fail> {
        let v = defs::pick(&self.versions_of("agent", agent)?, range).ok_or_else(|| fail(409, "unlinked", format!("no agent {agent} matches {range}")))?;
        let root = defs::id_of(agent, &v);
        let mut out: BTreeMap<String, Def> = BTreeMap::new();
        let mut cfg = RunConfig { link: BTreeMap::new(), effects: BTreeMap::new(), observe_unknown: true };
        let mut needs = BTreeMap::new();
        let mut todo = vec![root.clone()];
        while let Some(id) = todo.pop() {
            if out.contains_key(&id) {
                continue;
            }
            let (n, ver) = id.split_once('@').unwrap_or((&id, ""));
            let row = self.definition("agent", n, ver)?;
            let mut def: Def = serde_json::from_value(row["compiled"].clone()).map_err(|e| fail(500, "store", e.to_string()))?;
            // the workspace chain: run (write) -> agent -> child agent -> effect, never widening
            let allows = row["definition"]["workspace"].as_str().unwrap_or("none").to_string();
            let specs = row["definition"]["imports"].clone();
            for (alias, imp) in def.imports.iter_mut() {
                let range = specs[alias]["range"].as_str().unwrap_or("*");
                match imp {
                    entelia_kernel::exec::Import::Agent { def: target } => {
                        let tv = defs::pick(&self.versions_of("agent", target)?, range)
                            .ok_or_else(|| fail(409, "unlinked", format!("{id} imports {alias}: no agent {target} matches {range}")))?;
                        let tid = defs::id_of(target, &tv);
                        let (cn, cv) = tid.split_once('@').unwrap_or((&tid, ""));
                        let child = self.definition("agent", cn, cv)?;
                        let wants = child["definition"]["workspace"].as_str().unwrap_or("none");
                        if access(wants) > access(&allows) {
                            return Err(fail(409, "workspace", format!("{tid} needs workspace {wants}; {id}, which spawns it, allows {allows}")));
                        }
                        *target = tid.clone();
                        todo.push(tid);
                    }
                    entelia_kernel::exec::Import::Effect { effect } => {
                        let ev = defs::pick(&self.versions_of("effect", effect)?, range)
                            .ok_or_else(|| fail(409, "unlinked", format!("{id} imports {alias}: no effect {effect} matches {range}")))?;
                        let erow = self.definition("effect", effect, &ev)?;
                        let info: EffectInfo = serde_json::from_value(erow["compiled"].clone()).map_err(|e| fail(500, "store", e.to_string()))?;
                        if let Some(prev) = cfg.link.get(effect.as_str()) {
                            if prev != &ev {
                                return Err(fail(409, "unlinked", format!("{effect} links to {prev} and {ev} in one run")));
                            }
                        }
                        let need = erow["definition"]["workspace"].as_str().unwrap_or("none").to_string();
                        if access(&need) > access(&allows) {
                            return Err(fail(409, "workspace", format!("{effect}@{ev} needs workspace {need}; {id}, which imports it, allows {allows}")));
                        }
                        needs.insert(effect.clone(), need);
                        cfg.link.insert(effect.clone(), ev);
                        cfg.effects.insert(effect.clone(), info);
                    }
                }
            }
            out.insert(id, def);
        }
        Ok((root, out, cfg, needs))
    }

    // ---- transactions ------------------------------------------------------------------------
    /// One write transaction carrying a typed failure out (`Err(Err(fail))`) or a store error
    /// (`Err(Ok(e))`) unchanged.
    fn tx<T: Send>(&self, f: impl Fn(&mut dyn Tx, ()) -> Result<T, Result<StoreError, Fail>> + Send + Sync) -> Result<T, Fail> {
        let slot: Mutex<Option<Fail>> = Mutex::new(None);
        let r = self.store.write(|tx| match f(tx, ()) {
            Ok(v) => Ok(v),
            Err(Ok(e)) => Err(e),
            Err(Err(failure)) => {
                *lock(&slot) = Some(failure);
                Err(StoreError::Refused("refused".into()))
            }
        });
        match r {
            Ok(v) => Ok(v),
            Err(e) => match lock(&slot).take() {
                Some(failure) => Err(failure),
                None => Err(e.into()),
            },
        }
    }

    // ---- runs --------------------------------------------------------------------------------
    pub fn start(&self, body: &Value) -> Result<Value, Fail> {
        let agent = body["agent"].as_str().ok_or_else(|| fail(400, "bad_request", "agent names the agent to run"))?;
        let range = body["version"].as_str().unwrap_or("*");
        let id = body["run"].as_str().map(String::from).unwrap_or_else(|| format!("run-{}", &token()[..10]));
        if !id_ok(&id) {
            return Err(fail(400, "bad_request", format!("run id {id:?} is not valid: use 1 to 128 of A-Z a-z 0-9 . _ - (not only dots)")));
        }
        if let Some(w) = body["workspace"].as_str().filter(|w| !id_ok(w)) {
            return Err(fail(400, "bad_request", format!("workspace {w:?} is not valid: use 1 to 128 of A-Z a-z 0-9 . _ - (not only dots)")));
        }
        let input = body.get("input").cloned().unwrap_or(json!({}));
        if input.to_string().len() > INLINE_LIMIT {
            return Err(fail(413, "too_large", "the input is above the inline limit"));
        }
        // a retried start of the same run is answered again, whatever was published since
        if let Ok(old) = self.load(&id) {
            if old.agent.split('@').next() == Some(agent) && old.input == input {
                return Ok(json!({"run": id, "new": false}));
            }
            return Err(fail(409, "exists", format!("run {id} exists")));
        }
        let (root, defs_, mut cfg, needs) = self.link(agent, range)?;
        if let Some(o) = body["observe_unknown"].as_bool() {
            cfg.observe_unknown = o;
        }
        let mem = Mem::start(&defs_, &id, &root, json!({})).map_err(|e| fail(400, "bad_request", e.0))?;
        let t = now();
        let doc = RunDoc {
            id: id.clone(), agent: root.clone(), input: input.clone(), created: t, defs: defs_, state: MemState::new(mem, cfg),
            timers: BTreeMap::new(), steps: BTreeMap::new(), invs: BTreeMap::new(), issued: BTreeMap::new(), answered: BTreeMap::new(),
            errors: BTreeMap::new(), faults: BTreeMap::new(), asked: BTreeMap::new(), reconciled: BTreeMap::new(), ops: vec![], msgs: 0,
            workspace: body["workspace"].as_str().map(String::from).or_else(|| Some(format!("ws-{id}"))), updated: t, needs,
        };
        let text = serde_json::to_string(&doc).map_err(|e| fail(500, "store", e.to_string()))?;
        let out = self.tx(|tx, _| {
            if let Some(old) = tx.doc_get(RUN, &id).map_err(Ok)? {
                // a retried start of the same run is answered again; another start under its name is refused
                let old: RunDoc = serde_json::from_str(&old).map_err(|e| Ok(StoreError::Refused(e.to_string())))?;
                if old.agent == root && old.input == input {
                    return Ok(json!({"run": id, "new": false}));
                }
                return Err(Err(fail(409, "exists", format!("run {id} exists"))));
            }
            tx.doc_put(RUN, &id, &text).map_err(Ok)?;
            active(tx, &id, true).map_err(Ok)?;
            Service::event(tx, "run.started", &id, json!({"agent": root}), t).map_err(Ok)?;
            Ok(json!({"run": id, "new": true}))
        })?;
        self.notify.notify_waiters();
        Ok(out)
    }

    pub fn load(&self, run: &str) -> Result<RunDoc, Fail> {
        let text = self.store.read({
            let r = run.to_string();
            move |tx| tx.doc_get(RUN, &r)
        })?;
        let text = text.ok_or_else(|| fail(404, "not_found", format!("no run {run}")))?;
        serde_json::from_str(&text).map_err(|e| fail(500, "store", format!("run {run} cannot be read: {e}")))
    }

    /// Every run (for the management API).
    pub fn runs(&self) -> Result<Vec<RunDoc>, Fail> {
        let rows = self.store.read(|tx| tx.doc_list(RUN, ""))?;
        Ok(rows
            .into_iter()
            .filter_map(|(id, t)| match serde_json::from_str(&t) {
                Ok(d) => Some(d),
                Err(e) => {
                    eprintln!("run {id} cannot be read: {e}");
                    None
                }
            })
            .collect())
    }

    /// The runs that have not ended (the scheduler's and the workers' working set).
    pub fn active(&self) -> Result<Vec<RunDoc>, Fail> {
        let ids: Vec<String> = self.store.read(|tx| tx.meta_get("active_runs"))?.and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default();
        let mut out = vec![];
        for id in ids {
            if let Ok(d) = self.load(&id) {
                out.push(d);
            }
        }
        Ok(out)
    }

    /// One engine action on a run: load, apply, store if changed, in one transaction; events with
    /// it; an operation id given replays the first answer.
    pub fn act<T: Send + Clone + Serialize + serde::de::DeserializeOwned>(
        &self,
        run: &str,
        op: Option<&str>,
        f: impl Fn(&mut RunDoc, f64) -> Result<(T, Vec<(String, Value)>), Fail> + Send + Sync,
    ) -> Result<T, Fail> {
        let t = now();
        let r = run.to_string();
        let (out, changed) = self.tx(|tx, _| {
            let text = tx.doc_get(RUN, &r).map_err(Ok)?.ok_or_else(|| Err(fail(404, "not_found", format!("no run {r}"))))?;
            let mut doc: RunDoc = serde_json::from_str(&text).map_err(|e| Err(fail(500, "store", format!("run {r} cannot be read: {e}"))))?;
            if let Some(prev) = op.and_then(|o| doc.op(o)) {
                let v: T = serde_json::from_value(prev).map_err(|e| Err(fail(500, "store", e.to_string())))?;
                return Ok((v, false));
            }
            let was_ended = doc.ended();
            let (out, evs) = f(&mut doc, t).map_err(Err)?;
            sync(&mut doc, t);
            doc.remember(op, &serde_json::to_value(&out).unwrap_or(Value::Null));
            let mut after = serde_json::to_string(&doc).map_err(|e| Err(fail(500, "store", e.to_string())))?;
            let changed = after != text;
            if changed {
                doc.updated = t;
                after = serde_json::to_string(&doc).map_err(|e| Err(fail(500, "store", e.to_string())))?;
                tx.doc_put(RUN, &r, &after).map_err(Ok)?;
                if doc.ended() && !was_ended {
                    active(tx, &r, false).map_err(Ok)?;
                }
            }
            for (k, d) in &evs {
                Service::event(tx, k, &r, d.clone(), t).map_err(Ok)?;
            }
            Ok((out, changed || !evs.is_empty()))
        })?;
        if changed {
            self.notify.notify_waiters();
        }
        Ok(out)
    }

    // ---- the scheduler -----------------------------------------------------------------------
    /// One pass over the active runs: leases and invocations past their deadline or of dead
    /// sessions, due timers, queued signals, agents to end, activation (freeze), people's questions.
    pub fn tick(&self) {
        let runs = match self.active() {
            Ok(r) => r,
            Err(_) => return,
        };
        for doc in runs {
            let t = now();
            if !self.has_work(&doc, t) {
                continue;
            }
            let dead: BTreeSet<String> = doc
                .steps
                .values()
                .map(|l| l.session.clone())
                .chain(doc.invs.values().map(|l| l.session.clone()))
                .chain(doc.asked.values().map(|l| l.session.clone()))
                .filter(|s| self.dead(s, t))
                .collect();
            if let Err(e) = self.act(&doc.id, None, move |d, t| {
                let mut evs = vec![];
                tick_run(d, t, &dead, &mut evs);
                Ok(((), evs))
            }) {
                eprintln!("run {}: {}", doc.id, e.message);
            }
        }
        // sessions that missed their beats end
        let gone: Vec<String> = lock(&self.sessions).values().filter(|x| now() - x.last > self.beat_ttl).map(|x| x.id.clone()).collect();
        for id in gone {
            self.close(&id);
        }
    }

    fn has_work(&self, d: &RunDoc, t: f64) -> bool {
        let s = &d.state;
        d.timers.values().any(|x| *x <= t)
            || d.steps.values().any(|l| l.deadline <= t || self.dead(&l.session, t))
            || d.invs.values().any(|l| l.deadline <= t || self.dead(&l.session, t))
            || d.asked.values().any(|l| l.deadline <= t || self.dead(&l.session, t))
            || s.k.sigq.values().any(|q| !q.is_empty())
            || s.k.agents.iter().any(|(a, x)| {
                (x.life == Life::Terminating && s.k.proms.iter().all(|(p, r)| p.agent != *a || r.obs.settled()))
                    || (x.life == Life::Active && s.snap(a).is_none() && x.seq > s.handled(a))
            })
            || s.journal.iter().any(|(p, i)| i.st == InvSt::Queued && d.effect_of(p) == Some("human:ask"))
    }

    /// A session ends: its leases go at the next tick (runs time out; invocations are given up).
    pub fn close(&self, id: &str) {
        lock(&self.sessions).remove(id);
        lock(&self.closed).insert(id.to_string());
        lock(&self.polls).remove(id);
        self.notify.notify_waiters();
    }
}

fn active(tx: &mut dyn Tx, run: &str, add: bool) -> Result<(), StoreError> {
    let mut ids: Vec<String> = tx.meta_get("active_runs")?.and_then(|t| serde_json::from_str(&t).ok()).unwrap_or_default();
    ids.retain(|x| x != run);
    if add {
        ids.push(run.into());
    }
    tx.meta_put("active_runs", &serde_json::to_string(&ids).unwrap_or_default())
}

fn rfc3339(t: f64) -> String {
    let secs = t.floor() as i64;
    let ms = ((t - t.floor()) * 1000.0) as u32;
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    // civil from days (Howard Hinnant)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}.{ms:03}Z", rem / 3600, rem % 3600 / 60, rem % 60)
}

fn tick_run(d: &mut RunDoc, t: f64, dead: &BTreeSet<String>, evs: &mut Vec<(String, Value)>) {
    let env = env_of(d);
    let expired: Vec<String> = d.steps.iter().filter(|(_, l)| l.deadline <= t || dead.contains(&l.session)).map(|(a, _)| a.clone()).collect();
    for a in expired {
        if exec::timeout_lease(&mut d.state, &a).is_ok() {
            evs.push(("run.lease_lost".into(), json!({"agent": a})));
        }
        d.steps.remove(&a);
    }
    let lost: Vec<Pid> = d.invs.iter().filter(|(_, l)| l.deadline <= t || dead.contains(&l.session)).map(|(p, _)| p.clone()).collect();
    for p in lost {
        if exec::give_up(&d.defs, &env, &mut d.state, &p).is_ok() {
            evs.push(("invocation.lost".into(), json!({"invocation": p, "status": d.state.journal.get(&p).map(|i| i.st)})));
        }
        d.invs.remove(&p);
    }
    // a reconcile task whose worker is gone or late is offered again
    d.asked.retain(|_, l| l.deadline > t && !dead.contains(&l.session));
    let due: Vec<Pid> = d.timers.iter().filter(|(_, x)| **x <= t).map(|(p, _)| p.clone()).collect();
    for p in due {
        if exec::fire_timer(&d.defs, &env, &mut d.state, &p).is_ok() {
            evs.push(("promise.settled".into(), json!({"promise": p, "status": "ok", "kind": "timer"})));
        }
        d.timers.remove(&p);
    }
    for _ in 0..8 {
        let mut moved = false;
        let agents: Vec<String> = d.state.k.agents.keys().cloned().collect();
        for a in &agents {
            while !d.state.k.sigq(a).is_empty() {
                let before = d.state.k.agents[a].life;
                if exec::apply_signal(&d.defs, &env, &mut d.state, a).is_err() {
                    break;
                }
                moved = true;
                let after = d.state.k.agents[a].life;
                if before != after {
                    evs.push(("agent.changed".into(), json!({"agent": a, "life": after})));
                }
            }
            if d.state.k.agents[a].life == Life::Terminating && exec::finish(&d.defs, &env, &mut d.state, a).is_ok() {
                moved = true;
                evs.push(("agent.ended".into(), json!({"agent": a, "how": d.state.k.agents[a].how})));
            }
        }
        if !moved {
            break;
        }
    }
    let agents: Vec<String> = d.state.k.agents.keys().cloned().collect();
    for a in &agents {
        let x = &d.state.k.agents[a];
        if x.life == Life::Active && d.state.snap(a).is_none() && x.seq > d.state.handled(a) && exec::freeze(&mut d.state, a).is_ok() {
            evs.push(("agent.activated".into(), json!({"agent": a, "seq": d.state.k.agents[a].seq})));
        }
    }
    let asks: Vec<Pid> = d.state.journal.iter().filter(|(p, i)| i.st == InvSt::Queued && d.effect_of(p) == Some("human:ask")).map(|(p, _)| p.clone()).collect();
    for p in asks {
        if exec::dispatch(&mut d.state, &p).is_ok() {
            evs.push(("task.opened".into(), json!({"invocation": p})));
        }
    }
    if d.ended() {
        evs.push(("run.ended".into(), json!({"status": d.status()})));
    }
}

/// What the scheduler loop runs.
pub async fn scheduler(svc: Svc) {
    loop {
        let notified = svc.notify.notified();
        let s = svc.clone();
        let _ = tokio::task::spawn_blocking(move || s.tick()).await;
        tokio::select! {
            _ = notified => {}
            _ = tokio::time::sleep(std::time::Duration::from_millis(250)) => {}
        }
    }
}

// ---------------------------------------------------------------------------------------------
// Values and tasks

fn result_path(run: &str, p: &Pid, ep: &str) -> String {
    let safe: String = p.to_string().chars().map(|c| if c.is_ascii_alphanumeric() || "-_".contains(c) { c } else { '_' }).collect();
    format!("results/{run}/{safe}/{ep}.json")
}

impl Service {
    /// A value as a worker or a client sees it: `{"inline": v}`, or `{"ref", "sha256", "read"}` for
    /// one stored by reference (an effect's result).
    pub fn value_view(&self, kind: Kind, val: &Option<Value>, grants: bool) -> Value {
        match val {
            None => Value::Null,
            Some(v) if kind == Kind::Effect && v.get("$ref").is_some() => {
                let path = v["$ref"].as_str().unwrap_or("");
                let read = if grants { self.files.object_grant("objects", path, "read", now() + 3600.0).ok() } else { None };
                json!({"ref": path, "sha256": v["sha256"], "read": read})
            }
            Some(v) if kind == Kind::Effect && v.get("inline").is_some() => json!({"inline": v["inline"]}),
            Some(v) => json!({"inline": v}),
        }
    }

    /// Render a promise: its three axes, its value, its error, where it came from.
    pub fn promise_view(&self, d: &RunDoc, p: &Pid, grants: bool) -> Value {
        let Some(r) = d.state.k.proms.get(p) else { return Value::Null };
        let failed_child = r.kind == Kind::Child && r.obs == Obs::Fail;
        let error = if failed_child { r.val.clone() } else { d.errors.get(p).cloned() };
        let value = if failed_child { Value::Null } else { self.value_view(r.kind, &r.val, grants) };
        json!({"id": p, "kind": r.kind, "owner": r.owner, "label": r.label, "import": r.import, "effect": r.effect,
               "child": r.child, "args": r.args, "status": r.obs, "value": value, "error": error,
               "rs": r.rs, "joined": r.joined, "created": {"step": p.step, "state": r.origin, "n": p.n},
               "invocation": d.state.journal.get(p)})
    }

    fn step_task(&self, d: &RunDoc, a: &str, task: &exec::Task, credential: &str) -> Value {
        let x = &d.state.k.agents[a];
        let (def_name, def_version) = x.def.split_once('@').unwrap_or((&x.def, ""));
        let snap = &task.snap;
        let mut labels: BTreeMap<String, Vec<&Pid>> = BTreeMap::new();
        for p in snap.obs.keys() {
            if let Some(r) = d.state.k.proms.get(p) {
                labels.entry(r.label.clone()).or_default().push(p);
            }
        }
        let promises: BTreeMap<String, Value> = snap
            .obs
            .iter()
            .map(|(p, o)| {
                let mut v = self.promise_view(d, p, true);
                // the snapshot's view, not a later one
                v["status"] = json!(o.st);
                v["joined"] = json!(o.joined);
                v["rs"] = json!(o.rs);
                if !o.st.settled() {
                    v["value"] = Value::Null;
                    v["error"] = Value::Null;
                }
                v.as_object_mut().map(|m| m.remove("invocation"));
                (p.to_string(), v)
            })
            .collect();
        let messages: Vec<Value> = snap.msgs.iter().map(|(m, b)| json!({"id": m, "body": b})).collect();
        // what activated this run: the resolutions since the last run the agent handled (by event
        // number); a run with none was activated by entering its state, a message or CONT
        let handled = d.state.handled.get(a).copied().unwrap_or(0);
        let mut resolved: Vec<(u64, &Pid, &entelia_kernel::exec::Obs)> =
            snap.obs.iter().filter(|(_, o)| o.st.settled() && o.rs > handled && o.rs <= snap.seq).map(|(p, o)| (o.rs, p, &o.st)).collect();
        resolved.sort();
        let events: Vec<Value> = resolved.iter().map(|(rs, p, st)| json!({"kind": "resolved", "promise": p, "status": st, "seq": rs})).collect();
        let def = &d.defs[&x.def];
        let imports: BTreeMap<&String, Value> = def
            .imports
            .iter()
            .map(|(alias, imp)| {
                let v = match imp {
                    entelia_kernel::exec::Import::Effect { effect } => {
                        let ver = d.state.run.link.get(effect).cloned().unwrap_or_default();
                        let row = self.definition("effect", effect, &ver).unwrap_or(Value::Null);
                        json!({"kind": "effect", "effect": effect, "version": ver, "description": row["definition"]["description"],
                               "input_schema": row["definition"]["input_schema"], "policy": row["definition"]["policy"]})
                    }
                    entelia_kernel::exec::Import::Agent { def } => {
                        let (n, v) = def.split_once('@').unwrap_or((def, ""));
                        let row = self.definition("agent", n, v).unwrap_or(Value::Null);
                        json!({"kind": "agent", "agent": n, "version": v, "description": row["definition"]["description"],
                               "input_schema": row["definition"]["input_schema"]})
                    }
                };
                (alias, v)
            })
            .collect();
        json!({"kind": "step", "run": d.id, "agent": a, "ep": task.ep, "step": task.step, "credential": credential,
               "definition": {"name": def_name, "version": def_version}, "state": task.state,
               "input": d.input_of(a), "data": x.ctx,
               "snapshot": {"seq": snap.seq, "handled": handled, "events": events, "promises": promises, "labels": labels, "messages": messages},
               "imports": imports, "workspace": d.workspace, "declaration": def.states.get(&task.state), "lease": self.step_ttl})
    }

    /// Hand out up to `max` tasks this session serves: runs (steps), invocations, reconciles.
    pub fn take(&self, session: &Session, max: usize, kinds: &BTreeSet<String>) -> Result<Vec<Value>, Fail> {
        let mut out = vec![];
        for doc in self.active()? {
            if out.len() >= max {
                break;
            }
            let serves = |e: &str| doc.state.run.link.get(e).is_some_and(|v| session.effects.contains(&format!("{e}@{v}")));
            let wants_steps = kinds.contains("step")
                && doc.state.k.agents.iter().any(|(a, x)| x.life == Life::Active && doc.state.snap(a).is_some() && !doc.state.lease(a).held && session.agents.contains(&x.def));
            let wants_inv = kinds.contains("invoke")
                && doc.state.journal.iter().any(|(p, i)| matches!(i.st, InvSt::Queued | InvSt::Retry) && doc.effect_of(p).is_some_and(|e| e != "human:ask" && serves(e)));
            let wants_rec = kinds.contains("reconcile")
                && doc.state.journal.iter().any(|(p, i)| {
                    i.st == InvSt::Unknown && !doc.asked.contains_key(p) && doc.effect_of(p).is_some_and(|e| serves(e) && doc.state.run.effects.get(e).is_some_and(|x| x.reconcilable))
                });
            if !(wants_steps || wants_inv || wants_rec) {
                continue;
            }
            let room = max - out.len();
            let ses = session.clone();
            let kinds = kinds.clone();
            let (step_ttl, inv_ttl) = (self.step_ttl, self.inv_ttl);
            let picked: Vec<(String, Value)> = self.act(&doc.id, None, move |d, t| {
                let mut got: Vec<(String, Value)> = vec![];
                if kinds.contains("step") {
                    let agents: Vec<String> = d.state.k.agents.keys().cloned().collect();
                    for a in agents {
                        if got.len() >= room {
                            break;
                        }
                        let x = d.state.k.agents[&a].clone();
                        if x.life == Life::Active && d.state.snap(&a).is_some() && !d.state.lease(&a).held && ses.agents.contains(&x.def) {
                            if let Ok(task) = exec::acquire_lease(&mut d.state, &a) {
                                let cred = token();
                                d.steps.insert(a.clone(), StepLease { ep: task.ep, deadline: t + step_ttl, credential: cred.clone(), session: ses.id.clone() });
                                got.push(("step".into(), json!({"agent": a, "task": task, "credential": cred})));
                            }
                        }
                    }
                }
                if kinds.contains("invoke") {
                    let pids: Vec<Pid> = d.state.journal.keys().cloned().collect();
                    for p in pids {
                        if got.len() >= room {
                            break;
                        }
                        let i = d.state.journal[&p].clone();
                        let Some(e) = d.effect_of(&p).map(String::from) else { continue };
                        let served = d.state.run.link.get(&e).is_some_and(|v| ses.effects.contains(&format!("{e}@{v}")));
                        if !served || e == "human:ask" {
                            continue;
                        }
                        let task = match i.st {
                            InvSt::Queued => exec::dispatch(&mut d.state, &p),
                            InvSt::Retry => exec::retry(&mut d.state, &p),
                            _ => continue,
                        };
                        if let Ok(task) = task {
                            let cred = token();
                            let path = result_path(&d.id, &p, &task.ep.to_string());
                            d.invs.insert(p.clone(), InvLease { ep: task.ep, deadline: t + inv_ttl, credential: cred.clone(), session: ses.id.clone() });
                            d.issued.insert(p.clone(), Issued { ep: task.ep, credential: cred.clone(), result: path.clone() });
                            let need = d.needs.get(&e).cloned().unwrap_or_else(|| "none".into());
                            got.push(("invoke".into(), json!({"task": task, "credential": cred, "result": path, "need": need})));
                        }
                    }
                }
                if kinds.contains("reconcile") {
                    let pids: Vec<Pid> = d.state.journal.keys().cloned().collect();
                    for p in pids {
                        if got.len() >= room {
                            break;
                        }
                        let i = d.state.journal[&p].clone();
                        let Some(e) = d.effect_of(&p).map(String::from) else { continue };
                        let ok = i.st == InvSt::Unknown
                            && !d.asked.contains_key(&p)
                            && d.state.run.effects.get(&e).is_some_and(|x| x.reconcilable)
                            && d.state.run.link.get(&e).is_some_and(|v| ses.effects.contains(&format!("{e}@{v}")));
                        if ok {
                            let cred = token();
                            let path = result_path(&d.id, &p, "reconcile");
                            d.asked.insert(p.clone(), Asked { credential: cred.clone(), session: ses.id.clone(), deadline: t + inv_ttl, result: path.clone() });
                            let args = d.state.k.proms[&p].args.clone();
                            got.push(("reconcile".into(), json!({"invocation": p, "ep": i.ep, "effect": e, "version": d.state.run.link[&e],
                                                                  "credential": cred, "result": path, "args": args})));
                        }
                    }
                }
                let evs = got
                    .iter()
                    .map(|(k, v)| {
                        let inv = if k == "reconcile" { v["invocation"].clone() } else { v["task"]["pid"].clone() };
                        (format!("lease.{k}"), json!({"agent": v["agent"], "invocation": inv, "session": ses.id}))
                    })
                    .collect();
                Ok((got, evs))
            })?;
            if picked.is_empty() {
                continue;
            }
            let doc = self.load(&doc.id)?;
            for (kind, v) in picked {
                match kind.as_str() {
                    "step" => {
                        let task: exec::Task = serde_json::from_value(v["task"].clone()).map_err(|e| fail(500, "store", e.to_string()))?;
                        out.push(self.step_task(&doc, v["agent"].as_str().unwrap_or(""), &task, v["credential"].as_str().unwrap_or("")));
                    }
                    "invoke" => {
                        let task: exec::EffectTask = serde_json::from_value(v["task"].clone()).map_err(|e| fail(500, "store", e.to_string()))?;
                        let path = v["result"].as_str().unwrap_or("");
                        let grant = self.files.object_grant("objects", path, "write", now() + self.inv_ttl).map_err(|e| fail(500, "workspace", e))?;
                        let need = v["need"].as_str().unwrap_or("none");
                        // the run's workspace, as the effect declares it needs it (`workspaces/<id>/files`)
                        let workspace = match (need, doc.workspace.as_ref()) {
                            ("read" | "write", Some(w)) => {
                                let mut g = self.files.grant("workspaces", &format!("{w}/files"), need, now() + self.inv_ttl, None).map_err(|e| fail(500, "workspace", e))?;
                                g["workspace"] = json!(w);
                                Some(g)
                            }
                            _ => None,
                        };
                        out.push(json!({"kind": "invoke", "run": doc.id, "invocation": task.pid, "ep": task.ep, "effect": task.effect,
                                        "version": task.version, "key": task.pid, "args": task.args, "credential": v["credential"],
                                        "result": {"ref": path, "grant": grant}, "workspace": workspace, "lease": self.inv_ttl}));
                    }
                    _ => {
                        let path = v["result"].as_str().unwrap_or("");
                        let grant = self.files.object_grant("objects", path, "write", now() + self.inv_ttl).map_err(|e| fail(500, "workspace", e))?;
                        let mut t = v.clone();
                        t["kind"] = json!("reconcile");
                        t["run"] = json!(doc.id);
                        t["key"] = v["invocation"].clone();
                        t["result"] = json!({"ref": path, "grant": grant});
                        out.push(t);
                    }
                }
            }
        }
        Ok(out)
    }

    /// A worker's report of a run (`complete`). For the current run it must carry the run's
    /// credential; a repeat or a stale report gets the first answer and changes nothing.
    pub fn complete(&self, run: &str, body: &Value) -> Result<Value, Fail> {
        let agent = body["agent"].as_str().ok_or_else(|| fail(400, "bad_request", "agent"))?.to_string();
        let step = body["step"].as_u64().ok_or_else(|| fail(400, "bad_request", "step"))? as u32;
        let ep = body["ep"].as_u64().ok_or_else(|| fail(400, "bad_request", "ep"))? as u32;
        let cred = body["credential"].as_str().unwrap_or("").to_string();
        let outcome: Outcome = serde_json::from_value(body["outcome"].clone()).map_err(|e| fail(400, "bad_request", format!("outcome: {e}")))?;
        let r = Report { agent: agent.clone(), ep, step, outcome };
        self.act(run, None, move |d, _t| {
            let env = env_of(d);
            let cur = exec::current(&d.state, &r);
            if !cur {
                // a resend or a stale report: the first answer, nothing else
                let receipt = d.state.receipt(&agent, step, ep).unwrap_or(Receipt::Rejected);
                return Ok((answer_of(d, &agent, step, ep, receipt), vec![]));
            }
            if !d.steps.get(&agent).is_some_and(|l| l.ep == ep && l.credential == cred) {
                return Err(fail(403, "credential", "not this run's credential"));
            }
            // why an invalid transition is refused (kept for the operator and the receipt)
            let mut reason = None;
            if let Outcome::Transition { transition } = &r.outcome {
                let snap = d.state.snap(&agent).ok_or_else(|| fail(409, "refused", "no frozen snapshot"))?;
                reason = exec::valid(&d.defs, &d.state, &agent, transition, &snap).err().map(|e| e.0);
                if reason.is_none() {
                    reason = too_large(transition);
                }
            }
            let from = d.state.k.agents[&agent].st.clone();
            let receipt = if reason.is_some() {
                // the engine's own fault path (lease released, snapshot kept), receipt `invalid`
                let rr = Report { agent: agent.clone(), ep, step, outcome: Outcome::Fault { message: String::new() } };
                exec::report(&d.defs, &env, &mut d.state, &rr)?;
                d.state.set_receipt(&agent, step, ep, Receipt::Invalid);
                Receipt::Invalid
            } else {
                exec::report(&d.defs, &env, &mut d.state, &r)?
            };
            d.steps.remove(&agent);
            let mut evs = vec![];
            match receipt {
                Receipt::Committed => {
                    d.faults.remove(&agent);
                    let x = &d.state.k.agents[&agent];
                    let ids: Vec<Pid> = d.state.k.proms.keys().filter(|p| p.agent == agent && p.step == step).cloned().collect();
                    let kind = match &r.outcome {
                        Outcome::Transition { transition } => transition.action.kind(),
                        _ => "",
                    };
                    evs.push(("step.committed".into(), json!({"agent": agent, "step": step, "from": from, "to": x.st, "life": x.life, "action": kind, "ids": ids})));
                }
                Receipt::Invalid | Receipt::Faulted => {
                    let why = match (&r.outcome, reason) {
                        (_, Some(why)) => why,
                        (Outcome::Fault { message }, None) => message.chars().take(4000).collect(),
                        _ => String::new(),
                    };
                    let kind = if receipt == Receipt::Invalid { "invalid" } else { "fault" };
                    d.faults.insert(agent.clone(), json!({"step": step, "ep": ep, "kind": kind, "reason": why}));
                    evs.push((format!("step.{kind}"), json!({"agent": agent, "step": step, "reason": why})));
                }
                Receipt::Pending => evs.push(("step.pending".into(), json!({"agent": agent, "step": step}))),
                Receipt::Rejected => {}
            }
            Ok((answer_of(d, &agent, step, ep, receipt), evs))
        })
    }

    /// An effect worker's result, authenticated by the credential issued with its epoch (also
    /// after the lease ended: a lost worker's late report of the current epoch is journaled). A repeat
    /// gets the first answer; a stale one is answered `stale` and changes nothing.
    pub fn report_result(&self, run: &str, body: &Value) -> Result<Value, Fail> {
        let pid = body["invocation"].as_str().and_then(Pid::parse).ok_or_else(|| fail(400, "bad_request", "invocation"))?;
        let ep = body["ep"].as_u64().ok_or_else(|| fail(400, "bad_request", "ep"))? as u32;
        let cred = body["credential"].as_str().unwrap_or("").to_string();
        let ok = match body["outcome"].as_str() {
            Some("ok") => true,
            Some("fail") => false,
            _ => return Err(fail(400, "bad_request", "outcome is ok or fail")),
        };
        // verify the result object before the transaction (its content does not change)
        let mut checked: Option<Value> = None;
        if ok {
            checked = Some(self.checked_result(&body["result"])?);
        }
        let body = body.clone();
        self.act(run, None, move |d, _t| {
            let env = env_of(d);
            let issued = d.issued.get(&pid).cloned().ok_or_else(|| fail(403, "credential", "no task was issued for this invocation"))?;
            if issued.ep != ep || issued.credential != cred {
                if issued.ep > ep {
                    return Ok((json!({"recorded": false, "status": "stale"}), vec![]));
                }
                return Err(fail(403, "credential", "not this invocation's credential"));
            }
            if let Some((aep, ans)) = d.answered.get(&pid) {
                if *aep == ep {
                    return Ok((ans.clone(), vec![]));
                }
            }
            if ok && checked.as_ref().and_then(|v| v["$ref"].as_str()) != Some(issued.result.as_str()) {
                return Err(fail(403, "result", "the result is not the object granted to this epoch"));
            }
            let inv = d.state.journal.get(&pid).cloned().ok_or_else(|| fail(404, "not_found", "no such invocation"))?;
            if !(inv.ep == ep && inv.st.live()) {
                let ans = json!({"recorded": false, "status": "stale"});
                d.answered.insert(pid.clone(), (ep, ans.clone()));
                return Ok((ans, vec![]));
            }
            if !ok {
                d.errors.insert(pid.clone(), bounded_error(&body["error"]));
            }
            let r = EffectReport { pid: pid.clone(), ep, r: if ok { exec::Res::Ok } else { exec::Res::Fail }, val: checked.clone() };
            exec::effect_report(&d.defs, &env, &mut d.state, &r)?;
            d.invs.remove(&pid);
            let st = d.state.journal.get(&pid).map(|i| i.st);
            let ans = json!({"recorded": true, "status": st});
            d.answered.insert(pid.clone(), (ep, ans.clone()));
            Ok((ans, vec![("invocation.reported".into(), json!({"invocation": pid, "ep": ep, "status": st}))]))
        })
    }

    /// A reported result object: `{ref, sha256}`, checked against the stored bytes where the
    /// provider gives the engine a path (the content does not change: objects are create-only).
    fn checked_result(&self, result: &Value) -> Result<Value, Fail> {
        let r = result["ref"].as_str().ok_or_else(|| fail(400, "bad_request", "an ok result names its object (result.ref)"))?;
        let sha = result["sha256"].as_str().filter(|s| s.len() == 64).ok_or_else(|| fail(400, "bad_request", "result.sha256 is the object's hex SHA-256"))?;
        if let Ok(g) = self.files.object_grant("objects", r, "read", now() + 60.0) {
            if let Some(path) = g["path"].as_str() {
                let bytes = std::fs::read(path).map_err(|_| fail(400, "result", "the result object was not written"))?;
                if hex::encode(Sha256::digest(&bytes)) != sha {
                    return Err(fail(400, "result", "the result object's sha256 does not match"));
                }
            }
        }
        Ok(json!({"$ref": r, "sha256": sha}))
    }

    /// A heartbeat: renews the leases this session lists (by credential; a lease moves to the
    /// beating session, so a worker that reconnects keeps its work), answers what to cancel and
    /// what it no longer holds.
    pub fn beat(&self, session: &str, running: &[Value]) -> Result<Value, Fail> {
        {
            let mut ss = lock(&self.sessions);
            let x = ss.get_mut(session).ok_or_else(|| fail(404, "session", "no such session: open a new one"))?;
            x.last = now();
        }
        let mut by_run: BTreeMap<String, Vec<Value>> = BTreeMap::new();
        for r in running {
            if let Some(run) = r["run"].as_str() {
                by_run.entry(run.into()).or_default().push(r.clone());
            }
        }
        let (step_ttl, inv_ttl) = (self.step_ttl, self.inv_ttl);
        let mut cancel = vec![];
        let mut drop = vec![];
        for (run, items) in by_run {
            let s = session.to_string();
            let got = self.act(&run, None, move |d, t| {
                let mut c = vec![];
                let mut dr = vec![];
                for it in &items {
                    let cred = it["credential"].as_str().unwrap_or("");
                    if let Some(a) = it["agent"].as_str() {
                        match d.steps.get_mut(a) {
                            Some(l) if l.credential == cred => {
                                l.deadline = t + step_ttl;
                                l.session = s.clone();
                            }
                            _ => dr.push(it.clone()),
                        }
                    } else if let Some(p) = it["invocation"].as_str().and_then(Pid::parse) {
                        match (d.invs.get_mut(&p), d.asked.get_mut(&p)) {
                            (Some(l), _) if l.credential == cred => {
                                l.deadline = t + inv_ttl;
                                l.session = s.clone();
                                if d.state.journal.get(&p).is_some_and(|i| i.st == InvSt::CancelReq) {
                                    c.push(it.clone());
                                }
                            }
                            // a reconcile task, renewed the same way
                            (_, Some(l)) if l.credential == cred => {
                                l.deadline = t + inv_ttl;
                                l.session = s.clone();
                            }
                            _ => dr.push(it.clone()),
                        }
                    }
                }
                Ok(((c, dr), vec![]))
            });
            match got {
                Ok((c, dr)) => {
                    cancel.extend(c);
                    drop.extend(dr);
                }
                Err(_) => drop.extend(running.iter().filter(|r| r["run"].as_str() == Some(&run)).cloned()),
            }
        }
        Ok(json!({"ok": true, "cancel": cancel, "drop": drop}))
    }

    pub fn progress(&self, run: &str, body: &Value) -> Result<Value, Fail> {
        let pid = body["invocation"].as_str().and_then(Pid::parse).ok_or_else(|| fail(400, "bad_request", "invocation"))?;
        let cred = body["credential"].as_str().unwrap_or("").to_string();
        let ttl = self.inv_ttl;
        let message = json!(body["message"].as_str().unwrap_or("").chars().take(2000).collect::<String>());
        self.act(run, None, move |d, t| {
            let l = d.invs.get_mut(&pid).ok_or_else(|| fail(409, "stale", "no running invocation with this credential"))?;
            if l.credential != cred {
                return Err(fail(403, "credential", "not this invocation's credential"));
            }
            l.deadline = t + ttl;
            Ok((json!({"ok": true}), vec![("invocation.progress".into(), json!({"invocation": pid, "message": message}))]))
        })
    }

    /// A provider's answer to a reconcile task, authenticated by the task's credential; an applied
    /// result comes by reference (the object granted to the task).
    pub fn reconciled(&self, run: &str, body: &Value) -> Result<Value, Fail> {
        let pid = body["invocation"].as_str().and_then(Pid::parse).ok_or_else(|| fail(400, "bad_request", "invocation"))?;
        let cred = body["credential"].as_str().unwrap_or("").to_string();
        let a = &body["answer"];
        let answer = if a["absent"].as_bool() == Some(true) {
            exec::ProviderAnswer::AbsentFenced
        } else if a["applied"].is_object() {
            match a["applied"]["outcome"].as_str() {
                Some("ok") => exec::ProviderAnswer::Applied { r: exec::Res::Ok, val: Some(self.checked_result(&a["applied"]["result"])?) },
                Some("fail") => exec::ProviderAnswer::Applied { r: exec::Res::Fail, val: None },
                _ => return Err(fail(400, "bad_request", "applied.outcome is ok or fail")),
            }
        } else {
            return Err(fail(400, "bad_request", "answer is {absent: true} or {applied: {outcome, result?}}"));
        };
        self.act(run, None, move |d, _t| {
            let env = env_of(d);
            let Some(asked) = d.asked.get(&pid).cloned() else {
                // a resend of an answer that was recorded gets the same answer
                if d.reconciled.get(&pid).is_some_and(|c| *c == cred) {
                    return Ok((json!({"recorded": true}), vec![]));
                }
                return Err(fail(409, "stale", "no reconcile task is open for this invocation"));
            };
            if asked.credential != cred {
                return Err(fail(403, "credential", "not this task's credential"));
            }
            if let exec::ProviderAnswer::Applied { val: Some(v), .. } = &answer {
                if v["$ref"].as_str() != Some(asked.result.as_str()) {
                    return Err(fail(403, "result", "the result is not the object granted to this task"));
                }
            }
            exec::reconcile(&d.defs, &env, &mut d.state, &pid, &answer)?;
            match &answer {
                exec::ProviderAnswer::AbsentFenced => {
                    d.errors.insert(pid.clone(), json!({"class": "absent", "message": "the provider never applied this invocation, and now refuses it"}));
                }
                exec::ProviderAnswer::Applied { r: exec::Res::Fail, .. } => {
                    d.errors.insert(pid.clone(), json!({"class": "failed", "message": "the provider reports that this execution failed"}));
                }
                _ => {}
            }
            d.asked.remove(&pid);
            d.reconciled.insert(pid.clone(), cred.clone());
            Ok((json!({"recorded": true}), vec![("invocation.reconciled".into(), json!({"invocation": pid}))]))
        })
    }

    /// An operator's decision on an Unknown the provider cannot reconcile.
    pub fn decide(&self, run: &str, op: Option<&str>, pid: &Pid, ok: bool, value: Option<Value>) -> Result<Value, Fail> {
        if value.as_ref().is_some_and(|v| v.to_string().len() > INLINE_LIMIT) {
            return Err(fail(413, "too_large", "a decided value is above the inline limit"));
        }
        let pid = pid.clone();
        self.act(run, op, move |d, _t| {
            let env = env_of(d);
            let r = if ok { exec::Res::Ok } else { exec::Res::Fail };
            let v = if ok { Some(json!({"inline": value.clone().unwrap_or(Value::Null)})) } else { None };
            exec::decide(&d.defs, &env, &mut d.state, &pid, r, v)?;
            Ok((json!({"decided": true}), vec![("invocation.decided".into(), json!({"invocation": pid}))]))
        })
    }

    /// A person's answer to a `human:ask` task (only those).
    pub fn answer(&self, run: &str, op: Option<&str>, pid: &Pid, value: Value) -> Result<Value, Fail> {
        if value.to_string().len() > INLINE_LIMIT {
            return Err(fail(413, "too_large", "the answer is above the inline limit"));
        }
        let pid = pid.clone();
        self.act(run, op, move |d, _t| {
            let env = env_of(d);
            if d.effect_of(&pid) != Some("human:ask") {
                return Err(fail(403, "not_a_task", "only a question to a person is answered here"));
            }
            let inv = d.state.journal.get(&pid).cloned().ok_or_else(|| fail(404, "not_found", "no such task"))?;
            if inv.st != InvSt::Running {
                return Err(fail(409, "answered", "this task is not open"));
            }
            let r = EffectReport { pid: pid.clone(), ep: inv.ep, r: exec::Res::Ok, val: Some(json!({"inline": value.clone()})) };
            exec::effect_report(&d.defs, &env, &mut d.state, &r)?;
            Ok((json!({"answered": true}), vec![("task.answered".into(), json!({"invocation": pid}))]))
        })
    }

    /// A signal from outside (an operator or an application); USR carries a message.
    pub fn signal(&self, run: &str, op: Option<&str>, agent: &str, sig: Sig, message: Option<Value>) -> Result<Value, Fail> {
        if message.as_ref().is_some_and(|m| m.to_string().len() > INLINE_LIMIT) {
            return Err(fail(413, "too_large", "the message is above the inline limit"));
        }
        let agent = agent.to_string();
        self.act(run, op, move |d, _t| {
            let env = env_of(d);
            let msg = (sig == Sig::Usr).then(|| {
                d.msgs += 1;
                MsgId { agent: agent.clone(), n: d.msgs }
            });
            exec::receive_signal(&d.defs, &env, &mut d.state, &agent, sig, msg.clone(), message.clone())?;
            Ok((json!({"queued": true, "message": msg}), vec![("signal.received".into(), json!({"agent": agent, "signal": sig}))]))
        })
    }
}

/// The answer to a run's report: the receipt, the promises a commit created, why a run faulted.
fn answer_of(d: &RunDoc, agent: &str, step: u32, ep: u32, receipt: Receipt) -> Value {
    let ids: Vec<Pid> = if receipt == Receipt::Committed { d.state.k.proms.keys().filter(|p| p.agent == agent && p.step == step).cloned().collect() } else { vec![] };
    let reason = d.faults.get(agent).filter(|f| f["step"] == json!(step) && f["ep"] == json!(ep)).map(|f| f["reason"].clone());
    json!({"receipt": receipt, "ids": ids, "reason": reason})
}

/// A reported error, kept within the inline limit (its class and the start of its message).
fn bounded_error(e: &Value) -> Value {
    if e.to_string().len() <= INLINE_LIMIT {
        return e.clone();
    }
    let message: String = e["message"].as_str().unwrap_or("").chars().take(4000).collect();
    json!({"class": e["class"].as_str().unwrap_or("failed"), "message": message, "details": "(cut: above the inline limit)"})
}

/// Why a transition is above the inline limit (it faults the agent, as an invalid transition: a
/// worker cannot fix it by retrying, so it must not be refused as a request).
fn too_large(t: &entelia_kernel::exec::Transition) -> Option<String> {
    if t.ctx.to_string().len() > INLINE_LIMIT {
        return Some(format!("the next context is above the inline limit ({INLINE_LIMIT} bytes): keep large data in objects or the workspace"));
    }
    match &t.action {
        entelia_kernel::exec::Action::Finish { result } if result.to_string().len() > INLINE_LIMIT => Some("the result is above the inline limit".to_string()),
        entelia_kernel::exec::Action::Fail { error } if error.to_string().len() > INLINE_LIMIT => Some("the error is above the inline limit".to_string()),
        entelia_kernel::exec::Action::Emit { items, .. } => items.iter().find_map(|it| match it {
            entelia_kernel::exec::Item::Effect { args, .. } if args.to_string().len() > INLINE_LIMIT => Some("an effect's arguments are above the inline limit".to_string()),
            _ => None,
        }),
        entelia_kernel::exec::Action::Spawn { children, .. } => {
            children.iter().find(|c| c.input.to_string().len() > INLINE_LIMIT).map(|_| "a child's input is above the inline limit".to_string())
        }
        _ => None,
    }
}

impl Defs for RunDoc {
    fn def(&self, id: &str) -> Option<&Def> {
        self.defs.get(id)
    }
}
