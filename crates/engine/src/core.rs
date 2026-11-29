//! The engine's shared state: configuration, worker sessions, running attempts, helpers. The
//! other modules add behaviour to `Engine`: the registry (`registry.rs`), the scheduler
//! (`scheduler.rs`), invocations (`invoke.rs`), workspaces (`workspaces.rs`), identity
//! (`identity.rs`) and the two HTTP surfaces (`worker_api.rs`, `api.rs`).

use entelia_kernel::*;
use entelia_store::Store;
use entelia_workspace::Workspace;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::{oneshot, Notify};

pub const PROTOCOL: &str = "2";

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

pub fn token() -> String {
    let bytes: [u8; 24] = rand::random();
    hex::encode(bytes)
}

pub fn short_id() -> String {
    uuid::Uuid::new_v4().simple().to_string()[..12].to_string()
}

#[derive(Clone, Debug)]
pub struct Config {
    pub lease_ttl: f64,
    pub beat: f64,
    pub scan_every: f64,
    pub heartbeat: f64,
    pub pickup: f64,
    /// Seconds after an invocation's token expires before it is `indeterminate`.
    pub grace: f64,
}

#[derive(Debug)]
pub struct Refused {
    pub status: u16,
    pub message: String,
}

pub fn refused(status: u16, message: impl Into<String>) -> Refused {
    Refused { status, message: message.into() }
}

pub fn op_of(body: &Value) -> Result<String, Refused> {
    body.get("operation")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(String::from)
        .ok_or_else(|| refused(400, "every changing request carries an `operation` id"))
}

pub fn strings(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
        .unwrap_or_default()
}

pub fn obj(value: Value) -> Obj {
    value.as_object().cloned().unwrap_or_default()
}

/// An agent type, as its definition declares it.
#[derive(Clone, Debug)]
pub struct AgentType {
    pub name: String,
    pub version: String,
    pub digest: String,
    pub states: Vec<String>,
    pub start: String,
    pub requires: Map<String, Value>,
    pub optional: Map<String, Value>,
    pub spawns: Vec<String>,
    pub workspace: String,
    pub input: Option<Value>,
}

impl AgentType {
    pub fn from_definition(d: &Value) -> Result<AgentType, String> {
        let name = d.get("name").and_then(Value::as_str).ok_or("an agent definition has a name")?;
        let states = strings(d.get("states"));
        if states.is_empty() {
            return Err(format!("agent {name} declares no states"));
        }
        let start = d.get("start").and_then(Value::as_str).map(String::from).unwrap_or(states[0].clone());
        if !states.contains(&start) {
            return Err(format!("agent {name}: the start state {start} is not one of its states"));
        }
        Ok(AgentType {
            name: name.into(),
            version: d.get("version").and_then(Value::as_str).unwrap_or("0.0.0").into(),
            digest: d.get("digest").and_then(Value::as_str).unwrap_or("").into(),
            states,
            start,
            requires: d.get("requires").and_then(Value::as_object).cloned().unwrap_or_default(),
            optional: d.get("optional").and_then(Value::as_object).cloned().unwrap_or_default(),
            spawns: strings(d.get("spawns")),
            workspace: d.get("workspace").and_then(Value::as_str).unwrap_or("optional").into(),
            input: d.get("input_schema").filter(|v| !v.is_null()).cloned(),
        })
    }

    pub fn may_spawn(&self, target: &str) -> bool {
        self.spawns.iter().any(|s| s == "*" || s == target)
    }
}

pub struct Session {
    pub id: String,
    pub worker_id: String,
    pub language: String,
    pub sdk: String,
    pub principal: String,
    /// (name, version) of the agent types and effects this session serves.
    pub agents: HashSet<(String, String)>,
    pub effects: HashSet<(String, String)>,
    pub connectivity: Option<Value>,
    pub beat: Instant,
    pub since: f64,
    pub held: HashSet<String>,
    pub polls: HashMap<String, String>,
}

impl Session {
    pub fn row(&self) -> Value {
        let mut agents: Vec<String> = self.agents.iter().map(|(n, v)| format!("{n}@{v}")).collect();
        let mut effects: Vec<String> = self.effects.iter().map(|(n, v)| format!("{n}@{v}")).collect();
        agents.sort();
        effects.sort();
        json!({"session_id": self.id, "worker_id": self.worker_id, "language": self.language, "sdk": self.sdk,
               "principal": self.principal, "agents": agents, "effects": effects,
               "connectivity": self.connectivity, "since": self.since,
               "last_beat_seconds": self.beat.elapsed().as_secs_f64(), "running": self.held.len()})
    }
}

#[derive(Default)]
pub struct AttemptState {
    pub published: Map<String, Value>,
    pub blocked: Option<String>,
    pub responses: HashMap<String, Value>,
    /// How many invocations of each effect this attempt made (for derived keys).
    pub counts: HashMap<String, u64>,
    pub invocations: Vec<Value>,
    pub session: Option<String>,
}

pub struct Attempt {
    pub id: String,
    pub record: Record,
    pub lease: Lease,
    pub credential: String,
    pub agent_type: AgentType,
    pub created: Instant,
    pub state: Mutex<AttemptState>,
    pub outcome: Mutex<Option<oneshot::Sender<Outcome>>>,
}

#[derive(Default)]
pub struct Hub {
    pub sessions: HashMap<String, Session>,
    pub attempts: HashMap<String, Arc<Attempt>>,
    pub pending: VecDeque<String>,
    /// (agent session, effect session) pairs an agent could not reach.
    pub unreachable: HashSet<(String, String)>,
    /// Invocations in flight: id → expiry.
    pub inflight: HashMap<String, f64>,
}

pub struct RuntimeLink {
    pub url: String,
    pub since: Instant,
}

pub struct Engine {
    pub cfg: Config,
    pub store: Store,
    pub files: Box<dyn Workspace>,
    pub hub: Mutex<Hub>,
    pub changed: Notify,
    pub wake: Notify,
    pub running: Mutex<HashSet<String>>,
    pub owner: String,
    pub invocation_key: Vec<u8>,
    pub runtime: Mutex<Option<RuntimeLink>>,
    pub store_kind: String,
    pub workspace_kind: String,
}

impl Engine {
    pub fn new(cfg: Config, store: Store, files: Box<dyn Workspace>, store_kind: &str, workspace_kind: &str) -> Arc<Engine> {
        let key = match store.setting("invocation_key").ok().flatten().and_then(|v| v.as_str().map(String::from)) {
            Some(k) => k,
            None => {
                let k = token();
                let _ = store.set_setting("invocation_key", &json!(k));
                k
            }
        };
        let engine = Arc::new(Engine {
            cfg,
            store,
            files,
            hub: Mutex::new(Hub::default()),
            changed: Notify::new(),
            wake: Notify::new(),
            running: Mutex::new(HashSet::new()),
            owner: format!("engine-{}", &short_id()[..8]),
            invocation_key: key.into_bytes(),
            runtime: Mutex::new(None),
            store_kind: store_kind.into(),
            workspace_kind: workspace_kind.into(),
        });
        engine.restore_inflight();
        engine
    }

    pub fn notify(&self) {
        self.wake.notify_one();
    }

    pub fn attempt(&self, id: &str, credential: Option<&str>) -> Result<Arc<Attempt>, Refused> {
        let found = self.hub.lock().unwrap().attempts.get(id).cloned();
        let attempt = found
            .filter(|a| a.outcome.lock().unwrap().is_some())
            .ok_or_else(|| refused(410, "no such attempt (it ended, or its lease was lost)"))?;
        if credential != Some(attempt.credential.as_str()) {
            return Err(refused(403, "this attempt's credential is required"));
        }
        Ok(attempt)
    }

    /// Nothing of the attempt commits: its step waits no more and its lease is given back.
    pub fn abandon(&self, attempt_id: &str) {
        let attempt = {
            let mut hub = self.hub.lock().unwrap();
            hub.pending.retain(|a| a != attempt_id);
            hub.attempts.get(attempt_id).cloned()
        };
        if let Some(attempt) = attempt {
            attempt.outcome.lock().unwrap().take();
        }
    }

    pub fn abandon_agent(&self, agent_id: &str) {
        let ids: Vec<String> = self.hub.lock().unwrap().attempts.values().filter(|a| a.record.id == agent_id).map(|a| a.id.clone()).collect();
        for id in ids {
            self.abandon(&id);
        }
    }

    /// The run's workspace id, if it has one (children share their root's).
    pub fn workspace_of(&self, record: &Record) -> Option<(String, String)> {
        let mut id = record.id.clone();
        loop {
            if let Ok(Some(r)) = self.store.find(&id) {
                if let Some(ws) = r.workspace.clone().filter(|w| !w.is_empty()) {
                    let access = if r.workspace_mode == "ro" { "read" } else { "write" };
                    return Some((ws, access.into()));
                }
            }
            match id.rsplit_once('/') {
                Some((parent, _)) => id = parent.to_string(),
                None => return None,
            }
        }
    }

    pub fn pins(record: &Record) -> Map<String, Value> {
        record.bindings.clone()
    }
}

pub fn sorted_keys(map: &Obj) -> Vec<String> {
    let mut keys: Vec<String> = map.keys().cloned().collect();
    keys.sort();
    keys
}
