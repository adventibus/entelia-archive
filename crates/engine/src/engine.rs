//! The engine: every rule of execution, and the protocol's engine side (docs/protocol.md).
//!
//! Agent code never runs here. A worker opens a session and registers the agent types and
//! tools it serves; the executor leases a step of a served type and hands it out as a task; the
//! worker's requests reach the attempt (effects, artifacts, files, reads) and its outcome is
//! checked and committed under the lease. Effects follow their policy here: the worker executes
//! a call only when told to, and reports what happened, which is journaled.

use entelia_store::pyjson::{digest_of, dumps};
use crate::schema;
use entelia_store::{root_of, Store, StoreError};
use entelia_workspace::{clean, Workspace};
use entelia_kernel::*;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::{mpsc, oneshot, Notify};

pub const PROTOCOL: &str = "1";
pub const REGISTRY_SETTING: &str = "registry.remote";
pub const LIFECYCLE_SETTING: &str = "registry.lifecycle";
pub const LIFECYCLES: [&str; 4] = ["active", "deprecated", "draining", "retired"];
pub const ARTIFACT_SCHEMA: &str = "0.1.0";
const HOME_FOLDERS: [&str; 4] = ["private", "staging", "objects", "skills"];

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

#[derive(Clone, Debug)]
pub struct Config {
    pub lease_ttl: f64,
    pub beat: f64,
    pub scan_every: f64,
    pub heartbeat: f64,
    pub pickup: f64,
}

#[derive(Clone, Debug)]
pub struct AgentType {
    pub name: String,
    pub version: String,
    pub digest: String,
    pub states: Vec<String>,
    pub start: String,
    pub tools: Vec<String>,
    pub spawns: Vec<String>,
    pub reads: Option<Vec<String>>,
    pub writes: Option<Vec<String>>,
    pub optional_reads: Vec<String>,
    pub input: Option<Value>,
}

fn strings(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|v| v.as_str().map(String::from)).collect())
        .unwrap_or_default()
}

fn optional_strings(value: Option<&Value>) -> Option<Vec<String>> {
    match value {
        None | Some(Value::Null) => None,
        other => Some(strings(other)),
    }
}

impl AgentType {
    fn from_declaration(d: &Value) -> Result<AgentType, String> {
        let name = d.get("type").and_then(Value::as_str).ok_or("an agent type has a name")?;
        let states = strings(d.get("states"));
        if states.is_empty() {
            return Err(format!("agent type {name} declares no states"));
        }
        let start = d.get("start").and_then(Value::as_str).map(String::from).unwrap_or(states[0].clone());
        Ok(AgentType {
            name: name.into(),
            version: d.get("version").and_then(Value::as_str).unwrap_or("0").into(),
            digest: d.get("digest").and_then(Value::as_str).unwrap_or("").into(),
            states,
            start,
            tools: strings(d.get("tools")),
            spawns: strings(d.get("spawns")),
            reads: optional_strings(d.get("reads")),
            writes: optional_strings(d.get("writes")),
            optional_reads: strings(d.get("optional_reads")),
            input: d.get("input").filter(|v| !v.is_null()).cloned(),
        })
    }

    fn may_read(&self, kind: &str) -> bool {
        match &self.reads {
            None => true,
            Some(reads) => {
                self.optional_reads.iter().any(|r| r == "*")
                    || reads.iter().any(|r| r == kind)
                    || self.optional_reads.iter().any(|r| r == kind)
            }
        }
    }

    fn may_write(&self, kind: &str) -> bool {
        self.writes.as_ref().map(|w| w.iter().any(|k| k == kind)).unwrap_or(true)
    }

    fn may_spawn(&self, target: &str) -> bool {
        self.spawns.iter().any(|s| s == "*" || s == target)
    }
}

#[derive(Clone, Debug)]
pub struct ToolDef {
    pub name: String,
    /// `worker` for tools workers execute, else the registered server that runs it.
    pub provider: String,
    pub operation: String,
    pub input_schema: Value,
    pub output_schema: Option<Value>,
    pub policy: Value,
    pub version: String,
}

/// An effect policy with every field, as the Python `EffectPolicy.as_dict()`.
pub(crate) fn policy_of(given: Option<&Value>) -> Value {
    let mut policy = json!({
        "kind": "non_repeatable", "deterministic": true, "cost": "none",
        "timeout": 30.0, "max_attempts": 3,
    });
    match given {
        Some(Value::String(kind)) => policy["kind"] = json!(kind),
        Some(Value::Object(map)) => {
            for (k, v) in map {
                if policy.get(k).is_some() {
                    policy[k] = if k == "timeout" {
                        v.as_f64().map(|f| json!(f)).unwrap_or(v.clone())
                    } else {
                        v.clone()
                    };
                }
            }
        }
        _ => {}
    }
    policy
}

impl ToolDef {
    fn from_declaration(d: &Value) -> Option<ToolDef> {
        let name = d.get("name")?.as_str()?.to_string();
        Some(ToolDef {
            provider: "worker".into(),
            operation: name.clone(),
            name,
            input_schema: d.get("input_schema").filter(|v| !v.is_null()).cloned().unwrap_or(json!({"type": "object"})),
            output_schema: d.get("output_schema").filter(|v| !v.is_null()).cloned(),
            policy: policy_of(d.get("policy")),
            version: d.get("version").and_then(Value::as_str).unwrap_or("").to_string(),
        })
    }

    /// What an instance pins (the same fields and digests as the Python `binding()`).
    pub(crate) fn binding(&self) -> Value {
        json!({
            "provider": self.provider,
            "operation": self.operation,
            "version": self.version,
            "schema_digest": digest_of(&json!({"input": self.input_schema, "output": self.output_schema})),
            "policy_digest": digest_of(&self.policy),
        })
    }

    pub(crate) fn kind(&self) -> &str {
        self.policy.get("kind").and_then(Value::as_str).unwrap_or("non_repeatable")
    }

    fn max_attempts(&self) -> u32 {
        self.policy.get("max_attempts").and_then(Value::as_u64).unwrap_or(3).max(1) as u32
    }
}

struct Session {
    id: String,
    worker_id: String,
    language: String,
    sdk: String,
    serves: HashSet<String>,
    beat: Instant,
    held: HashSet<String>,
    polls: HashMap<String, String>,
}

struct Intent {
    instructions: Arc<tokio::sync::Mutex<mpsc::Receiver<Value>>>,
    reports: mpsc::Sender<Value>,
}

#[derive(Default)]
struct AttemptState {
    published: Map<String, Value>,
    crossings: Vec<Value>,
    blocked: Option<String>,
    responses: HashMap<String, Value>,
    intents: HashMap<String, Intent>,
    session: Option<String>,
}

pub struct Attempt {
    pub id: String,
    pub record: Record,
    pub lease: Lease,
    pub credential: String,
    pub agent_type: AgentType,
    pub workspace: String,
    pub mode: String,
    created: Instant,
    state: Mutex<AttemptState>,
    outcome: Mutex<Option<oneshot::Sender<Outcome>>>,
}

#[derive(Default)]
pub(crate) struct Hub {
    types: BTreeMap<String, AgentType>,
    pub(crate) tools: BTreeMap<String, ToolDef>,
    declarations: BTreeMap<String, Value>,
    sessions: HashMap<String, Session>,
    attempts: HashMap<String, Arc<Attempt>>,
    pending: VecDeque<String>,
}

pub struct Engine {
    pub cfg: Config,
    pub store: Store,
    pub files: Box<dyn Workspace>,
    pub(crate) hub: Mutex<Hub>,
    changed: Notify,
    wake: Notify,
    running: Mutex<HashSet<String>>,
    owner: String,
    /// MCP servers registered through the API (`servers.rs`) and the provider kinds offered.
    pub(crate) servers: crate::servers::Servers,
}

#[derive(Debug)]
pub struct Refused {
    pub status: u16,
    pub message: String,
}

pub fn refused(status: u16, message: impl Into<String>) -> Refused {
    Refused { status, message: message.into() }
}

fn token() -> String {
    let bytes: [u8; 16] = rand::random();
    hex::encode(bytes)
}

fn op_of(body: &Value) -> Result<String, Refused> {
    body.get("operation")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(String::from)
        .ok_or_else(|| refused(400, "every changing request carries an `operation` id"))
}

fn error_value(class: &str, message: &str) -> Value {
    json!({"error": {"class": class, "message": message, "code": null}})
}

impl Engine {
    pub fn new(cfg: Config, store: Store, files: Box<dyn Workspace>, effects: crate::servers::Factories) -> Arc<Engine> {
        let engine = Arc::new(Engine {
            cfg,
            store,
            files,
            hub: Mutex::new(Hub::default()),
            changed: Notify::new(),
            wake: Notify::new(),
            running: Mutex::new(HashSet::new()),
            owner: format!("rust-{}", &uuid::Uuid::new_v4().simple().to_string()[..8]),
            servers: crate::servers::Servers::new(effects),
        });
        engine.restore();
        engine
    }

    /// Registrations kept in the store: runs keep their pins while no worker is connected.
    fn restore(&self) {
        let saved = self.store.setting(REGISTRY_SETTING).ok().flatten().unwrap_or(json!({}));
        let mut hub = self.hub.lock().unwrap();
        if let Value::Object(map) = saved {
            for (name, declaration) in map {
                if let Some(agent) = declaration.get("agent") {
                    if let Ok(t) = AgentType::from_declaration(agent) {
                        register(&mut hub, t, declaration.get("tools"));
                    }
                }
                hub.declarations.insert(name, declaration);
            }
        }
    }

    pub fn notify(&self) {
        self.wake.notify_one();
    }

    // ---- sessions ----------------------------------------------------------------------------
    pub fn hello(&self, d: &Value) -> Result<Value, Refused> {
        let offered = strings(d.get("protocol"));
        if !offered.iter().any(|p| p == PROTOCOL) {
            return Err(refused(
                409,
                format!("no common protocol version: the worker speaks {offered:?}, the engine [\"{PROTOCOL}\"]"),
            ));
        }
        let language = d.get("language").and_then(Value::as_str).unwrap_or("").to_string();
        let worker_id = d
            .get("worker_id")
            .and_then(Value::as_str)
            .map(String::from)
            .unwrap_or_else(|| uuid::Uuid::new_v4().simple().to_string()[..8].to_string());
        let sdk = format!(
            "{} {}",
            d.get("sdk").and_then(Value::as_str).unwrap_or(""),
            d.get("sdk_version").and_then(Value::as_str).unwrap_or("")
        )
        .trim()
        .to_string();
        let tools = d.get("tools").cloned().unwrap_or(json!([]));
        let mut serves = HashSet::new();
        let mut refusals = vec![];
        let mut saved = match self.store.setting(REGISTRY_SETTING).ok().flatten() {
            Some(Value::Object(m)) => m,
            _ => Map::new(),
        };
        {
            let mut hub = self.hub.lock().unwrap();
            for agent in d.get("serves").and_then(Value::as_array).cloned().unwrap_or_default() {
                let name = agent.get("type").and_then(Value::as_str).unwrap_or("").to_string();
                let known = hub.declarations.get(&name).cloned().or_else(|| saved.get(&name).cloned());
                if let Some(known) = known {
                    let same_version = known["agent"].get("version") == agent.get("version");
                    if same_version && known["agent"].get("digest") != agent.get("digest") {
                        refusals.push(json!({"type": name, "why": "the same version is registered with another digest"}));
                        continue;
                    }
                }
                match AgentType::from_declaration(&agent) {
                    Err(why) => refusals.push(json!({"type": name, "why": why})),
                    Ok(t) => {
                        register(&mut hub, t, Some(&tools));
                        let record = json!({
                            "agent": agent, "tools": tools, "worker_id": worker_id,
                            "language": language, "sdk": sdk,
                        });
                        hub.declarations.insert(name.clone(), record.clone());
                        saved.insert(name.clone(), record);
                        serves.insert(name);
                    }
                }
            }
        }
        let _ = self.store.set_setting(REGISTRY_SETTING, &Value::Object(saved));
        let id = token();
        let mut listed: Vec<String> = serves.iter().cloned().collect();
        listed.sort();
        self.hub.lock().unwrap().sessions.insert(
            id.clone(),
            Session {
                id: id.clone(),
                worker_id,
                language,
                sdk,
                serves,
                beat: Instant::now(),
                held: HashSet::new(),
                polls: HashMap::new(),
            },
        );
        self.notify();
        Ok(json!({
            "session_id": id, "protocol": PROTOCOL, "heartbeat": self.cfg.heartbeat,
            "serves": listed, "refused": refusals,
        }))
    }

    pub fn beat(&self, session: &str) -> Result<Value, Refused> {
        let mut hub = self.hub.lock().unwrap();
        let s = hub
            .sessions
            .get_mut(session)
            .ok_or_else(|| refused(404, "no such session (expired or closed): open a new one"))?;
        s.beat = Instant::now();
        let held: Vec<String> = s.held.iter().cloned().collect();
        let leases: Vec<Value> = held
            .iter()
            .filter_map(|a| hub.attempts.get(a))
            .map(|a| json!({"agent_id": a.record.id, "lease_epoch": a.lease.epoch}))
            .collect();
        Ok(json!({"ok": true, "leases": leases}))
    }

    pub fn close_session(&self, session: &str) {
        let held: Vec<String> = {
            let mut hub = self.hub.lock().unwrap();
            hub.sessions.remove(session).map(|s| s.held.into_iter().collect()).unwrap_or_default()
        };
        for attempt in held {
            self.abandon(&attempt);
        }
    }

    pub fn serving(&self, type_name: &str) -> bool {
        self.hub.lock().unwrap().sessions.values().any(|s| s.serves.contains(type_name))
    }

    fn agent_type(&self, name: &str) -> Option<AgentType> {
        self.hub.lock().unwrap().types.get(name).cloned()
    }

    pub(crate) fn agent_type_named(&self, name: &str) -> Option<AgentType> {
        self.agent_type(name)
    }

    pub(crate) fn agent_types(&self) -> Vec<AgentType> {
        self.hub.lock().unwrap().types.values().cloned().collect()
    }

    pub(crate) fn tool_defs(&self) -> Vec<ToolDef> {
        self.hub.lock().unwrap().tools.values().cloned().collect()
    }

    pub(crate) fn running_steps(&self) -> usize {
        self.running.lock().unwrap().len()
    }

    pub(crate) fn workspace_for(&self, agent_id: &str) -> String {
        self.workspace_of(agent_id)
    }

    pub fn registry(&self) -> Value {
        let lifecycles = self.lifecycles();
        let hub = self.hub.lock().unwrap();
        let agents: Vec<Value> = hub
            .declarations
            .iter()
            .map(|(name, d)| {
                json!({
                    "type": name,
                    "version": d["agent"].get("version"),
                    "digest": d["agent"].get("digest"),
                    "language": d.get("language"),
                    "states": d["agent"].get("states"),
                    "tools": d.get("tools").and_then(Value::as_array).map(|a| a.iter().filter_map(|t| t.get("name").cloned()).collect::<Vec<_>>()).unwrap_or_default(),
                    "live": hub.sessions.values().any(|s| s.serves.contains(name)),
                    "lifecycle": lifecycle_of(&lifecycles, name, d["agent"].get("version").and_then(Value::as_str).unwrap_or("")),
                })
            })
            .collect();
        let workers: Vec<Value> = hub
            .sessions
            .values()
            .map(|s| {
                let mut serves: Vec<&String> = s.serves.iter().collect();
                serves.sort();
                json!({"worker_id": s.worker_id, "language": s.language, "sdk": s.sdk,
                       "serves": serves, "attempts": s.held.len()})
            })
            .collect();
        json!({"protocol": PROTOCOL, "engine": "rust", "agents": agents, "workers": workers, "mcp": self.servers.listing()})
    }

    fn lifecycles(&self) -> Map<String, Value> {
        match self.store.setting(LIFECYCLE_SETTING).ok().flatten() {
            Some(Value::Object(m)) => m,
            _ => Map::new(),
        }
    }

    /// The lifecycle of the version of `type_name` registered now.
    fn lifecycle(&self, type_name: &str) -> String {
        let version = self.agent_type(type_name).map(|t| t.version).unwrap_or_default();
        lifecycle_of(&self.lifecycles(), type_name, &version)
    }

    /// `draining` and `retired` refuse new runs; `retired` lets no run continue.
    pub fn set_lifecycle(&self, type_name: &str, body: &Value) -> Result<Value, Refused> {
        let state = body.get("state").and_then(Value::as_str).unwrap_or("");
        if !LIFECYCLES.contains(&state) {
            return Err(refused(400, format!("a lifecycle is one of {LIFECYCLES:?}")));
        }
        let registered = self.agent_type(type_name).ok_or_else(|| refused(404, format!("no agent type {type_name} is registered")))?;
        let version = body.get("version").and_then(Value::as_str).map(String::from).unwrap_or(registered.version);
        let mut all = self.lifecycles();
        all.insert(format!("{type_name}@{version}"), json!(state));
        self.store.set_setting(LIFECYCLE_SETTING, &Value::Object(all)).map_err(|e| refused(500, e.to_string()))?;
        self.notify();
        Ok(json!({"type": type_name, "version": version, "lifecycle": state}))
    }

    /// An application's manifest against what this engine serves (docs/protocol.md §14).
    pub fn check(&self, manifest: &Value) -> Value {
        let problem = |kind: &str, detail: String, severity: &str| json!({"kind": kind, "severity": severity, "detail": detail});
        let mut entries = vec![];
        let wanted = match manifest.get("protocol") {
            Some(Value::String(p)) => p.clone(),
            Some(Value::Number(n)) => n.to_string(),
            _ => PROTOCOL.to_string(),
        };
        if wanted != PROTOCOL {
            entries.push(json!({"kind": "protocol", "name": wanted, "want": wanted, "version": null,
                "problems": [problem("version", format!("the engine speaks [\"{PROTOCOL}\"]"), "error")]}));
        }
        let spec_of = |v: &Value| match v { Value::Null => String::new(), Value::String(s) => s.clone(), other => other.to_string() };
        let lifecycles = self.lifecycles();
        let wanted_agents: BTreeMap<String, Value> = manifest.get("agents").and_then(Value::as_object).map(|m| m.clone().into_iter().collect()).unwrap_or_default();
        for (name, spec) in wanted_agents {
            let spec = spec_of(&spec);
            let mut problems = vec![];
            let version = self.agent_type(&name).map(|t| t.version);
            match &version {
                None => problems.push(problem("missing", format!("no agent type {name} is registered"), "error")),
                Some(version) => {
                    match crate::versions::matches(version, &spec) {
                        Err(e) => problems.push(problem("version", e, "error")),
                        Ok(false) => problems.push(problem("version", format!("{version} is outside '{spec}'"), "error")),
                        Ok(true) => {}
                    }
                    match lifecycle_of(&lifecycles, &name, version).as_str() {
                        "deprecated" => problems.push(problem("lifecycle", format!("{version} is deprecated"), "warning")),
                        state @ ("draining" | "retired") => problems.push(problem("lifecycle", format!("{version} is {state}: no new runs"), "error")),
                        _ => {}
                    }
                    if !self.serving(&name) {
                        problems.push(problem("unrunnable", "no live worker serves it".into(), "error"));
                    }
                }
            }
            entries.push(json!({"kind": "agent", "name": name, "want": spec, "version": version, "problems": problems}));
        }
        let wanted_mcp: BTreeMap<String, Value> = manifest.get("mcp").and_then(Value::as_object).map(|m| m.clone().into_iter().collect()).unwrap_or_default();
        let servers = self.servers.versions();
        for (name, spec) in wanted_mcp {
            let spec = spec_of(&spec);
            let mut problems = vec![];
            let version = servers.get(&name).cloned();
            match &version {
                None => problems.push(problem("missing", format!("no MCP server {name} is registered"), "error")),
                Some(v) if !spec.is_empty() && v.is_empty() => problems.push(problem("version", "the server did not state its version".into(), "error")),
                Some(v) if !spec.is_empty() => match crate::versions::matches(v, &spec) {
                    Err(e) => problems.push(problem("version", e, "error")),
                    Ok(false) => problems.push(problem("version", format!("{v} is outside '{spec}'"), "error")),
                    Ok(true) => {}
                },
                Some(_) => {}
            }
            entries.push(json!({"kind": "mcp", "name": name, "want": spec, "version": version, "problems": problems}));
        }
        let ok = !entries.iter().any(|e| e["problems"].as_array().is_some_and(|p| p.iter().any(|p| p["severity"] == "error")));
        json!({"ok": ok, "entries": entries})
    }

    pub async fn expire_loop(self: Arc<Self>) {
        loop {
            tokio::time::sleep(Duration::from_secs_f64(self.cfg.heartbeat / 2.0)).await;
            let mut lost: Vec<String> = vec![];
            {
                let mut hub = self.hub.lock().unwrap();
                let limit = Duration::from_secs_f64(self.cfg.heartbeat * 3.0);
                let dead: Vec<String> = hub
                    .sessions
                    .values()
                    .filter(|s| s.beat.elapsed() > limit)
                    .map(|s| s.id.clone())
                    .collect();
                for id in dead {
                    if let Some(s) = hub.sessions.remove(&id) {
                        lost.extend(s.held);
                    }
                }
                let pickup = Duration::from_secs_f64(self.cfg.pickup);
                for id in hub.pending.iter() {
                    if hub.attempts.get(id).is_some_and(|a| a.created.elapsed() > pickup) {
                        lost.push(id.clone());
                    }
                }
                for (id, attempt) in hub.attempts.iter() {
                    let session = attempt.state.lock().unwrap().session.clone();
                    if let Some(session) = session {
                        if !hub.sessions.contains_key(&session) {
                            lost.push(id.clone());
                        }
                    }
                }
            }
            for id in lost {
                self.abandon(&id);
            }
        }
    }

    /// Nothing of the attempt commits: its step waits no more and its lease is given back.
    fn abandon(&self, attempt_id: &str) {
        let attempt = {
            let mut hub = self.hub.lock().unwrap();
            hub.pending.retain(|a| a != attempt_id);
            hub.attempts.get(attempt_id).cloned()
        };
        if let Some(attempt) = attempt {
            attempt.outcome.lock().unwrap().take();
            attempt.state.lock().unwrap().intents.clear();
        }
    }

    // ---- tasks -------------------------------------------------------------------------------
    pub async fn poll(&self, session: &str, operation: &str, wait: f64) -> Result<Option<Value>, Refused> {
        let deadline = Instant::now() + Duration::from_secs_f64(wait.clamp(0.0, 60.0));
        {
            let mut hub = self.hub.lock().unwrap();
            let s = hub.sessions.get_mut(session).ok_or_else(|| refused(404, "no such session (expired or closed): open a new one"))?;
            s.beat = Instant::now();
            if let Some(given) = s.polls.get(operation).cloned() {
                let held = hub.attempts.get(&given).cloned();
                return Ok(held.filter(|a| a.outcome.lock().unwrap().is_some()).map(|a| self.task(&a)));
            }
        }
        loop {
            let notified = self.changed.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if let Some(attempt) = self.take(session, operation)? {
                return Ok(Some(self.task(&attempt)));
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Ok(None);
            }
            if tokio::time::timeout(remaining, notified).await.is_err() {
                return Ok(None);
            }
        }
    }

    fn take(&self, session: &str, operation: &str) -> Result<Option<Arc<Attempt>>, Refused> {
        let mut hub = self.hub.lock().unwrap();
        let Some(serves) = hub.sessions.get(session).map(|s| s.serves.clone()) else {
            return Ok(None); // the session ended while this poll waited
        };
        let position = hub.pending.iter().position(|id| {
            hub.attempts.get(id).is_some_and(|a| serves.contains(&a.agent_type.name))
        });
        let Some(position) = position else { return Ok(None) };
        let id = hub.pending.remove(position).unwrap();
        let attempt = hub.attempts.get(&id).cloned().unwrap();
        attempt.state.lock().unwrap().session = Some(session.to_string());
        let s = hub.sessions.get_mut(session).unwrap();
        s.held.insert(id.clone());
        s.polls.insert(operation.to_string(), id);
        if s.polls.len() > 256 {
            let first = s.polls.keys().next().cloned();
            if let Some(first) = first {
                s.polls.remove(&first);
            }
        }
        Ok(Some(attempt))
    }

    fn task(&self, a: &Attempt) -> Value {
        let r = &a.record;
        let root_input = self
            .store
            .find(root_of(&r.id))
            .ok()
            .flatten()
            .map(|root| root.input)
            .unwrap_or_default();
        let mut parameters = root_input;
        for (k, v) in &r.input {
            parameters.insert(k.clone(), v.clone());
        }
        let private = format!("home/{}/private", r.id);
        json!({
            "attempt_id": a.id,
            "credential": a.credential,
            "agent_id": r.id,
            "root_id": root_of(&r.id),
            "name": r.name,
            "type": a.agent_type.name,
            "version": r.definition.get("version"),
            "state": r.state,
            "step": r.step,
            "lease_epoch": a.lease.epoch,
            "lease_expires": a.lease.expires,
            "input": r.input,
            "parameters": parameters,
            "data": r.data,
            "wake": r.wake.clone().map(Value::Object).unwrap_or(json!({})),
            "mailbox": r.mailbox.iter().map(|m| m.get("message").cloned().unwrap_or(Value::Null)).collect::<Vec<_>>(),
            "children": r.children,
            "key_prefix": r.key(&[]),
            "staging": r.staging(a.lease.epoch),
            "workspace": {
                "workspace": a.workspace,
                "shared": if a.mode == "ro" { "ro" } else { "rw" },
                "private": private,
                "mounts": [
                    {"source": "shared", "target": "/workspace", "mode": if a.mode == "ro" { "ro" } else { "rw" }},
                    {"source": private, "target": "/home/agent", "mode": "rw"},
                ],
            },
            "tools": r.bindings.keys().collect::<Vec<_>>(),
            "schema_version": r.schema_version,
        })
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

    // ---- effects -----------------------------------------------------------------------------
    pub async fn effect(self: &Arc<Self>, a: Arc<Attempt>, body: Value) -> Result<Value, Refused> {
        let operation = op_of(&body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let intent_id = uuid::Uuid::new_v4().simple().to_string()[..12].to_string();
        let (instruct, instructions) = mpsc::channel::<Value>(8);
        let (reports_tx, reports) = mpsc::channel::<Value>(8);
        let instructions = Arc::new(tokio::sync::Mutex::new(instructions));
        a.state.lock().unwrap().intents.insert(
            intent_id.clone(),
            Intent { instructions: instructions.clone(), reports: reports_tx },
        );
        let engine = self.clone();
        let attempt = a.clone();
        tokio::spawn(async move {
            let last = engine.drive(&attempt, &body, &instruct, reports).await;
            let _ = instruct.send(last).await;
        });
        let mut answer = next_instruction(&instructions).await;
        answer["intent"] = json!(intent_id);
        a.state.lock().unwrap().responses.insert(operation, answer.clone());
        Ok(answer)
    }

    pub async fn report(&self, a: Arc<Attempt>, intent: &str, body: Value) -> Result<Value, Refused> {
        let operation = op_of(&body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let (instructions, reports) = {
            let state = a.state.lock().unwrap();
            let i = state.intents.get(intent).ok_or_else(|| refused(404, format!("no call {intent} in this attempt")))?;
            (i.instructions.clone(), i.reports.clone())
        };
        reports.send(body).await.map_err(|_| refused(409, "that call is no longer waiting"))?;
        let mut answer = next_instruction(&instructions).await;
        answer["intent"] = json!(intent);
        a.state.lock().unwrap().responses.insert(operation, answer.clone());
        Ok(answer)
    }

    /// The policy of one call: authorize, tell the worker to execute, journal the outcome,
    /// repeat what may be repeated. Returns the call's end (`result` or `error`).
    async fn drive(&self, a: &Attempt, body: &Value, instruct: &mpsc::Sender<Value>, mut reports: mpsc::Receiver<Value>) -> Value {
        let effect = body.get("effect").and_then(Value::as_str).unwrap_or("").to_string();
        let arguments = body.get("arguments").cloned().filter(Value::is_object).unwrap_or(json!({}));
        let started = Instant::now();
        let mut crossing = json!({"effect": effect, "attempts": 0, "ok": false});
        let finish = |crossing: &mut Value, outcome: Value| {
            crossing["duration"] = json!((started.elapsed().as_secs_f64() * 10000.0).round() / 10000.0);
            if let Some(error) = outcome.get("error") {
                crossing["failure"] = error["class"].clone();
                crossing["error"] = error["message"].clone();
            } else {
                crossing["ok"] = json!(true);
            }
            a.state.lock().unwrap().crossings.push(crossing.clone());
            outcome
        };
        if a.state.lock().unwrap().blocked.is_some() {
            return finish(&mut crossing, error_value("indeterminate", "an earlier call's outcome is unknown: no further call in this step"));
        }
        let Some(binding) = a.record.bindings.get(&effect).cloned() else {
            return finish(&mut crossing, error_value("refused", "this agent may not call it"));
        };
        let tool = self.hub.lock().unwrap().tools.get(&effect).cloned();
        let Some(tool) = tool.filter(|t| t.binding() == binding) else {
            return finish(&mut crossing, error_value("refused", "changed or gone since this instance started"));
        };
        crossing["provider"] = json!("worker");
        let kind = tool.kind().to_string();
        let call_name = body.get("call_name").and_then(Value::as_str);
        let key = body
            .get("idempotency_key")
            .and_then(Value::as_str)
            .map(String::from)
            .or_else(|| call_name.map(|n| a.record.key(&["call", n])));
        if kind == "non_repeatable" {
            return finish(&mut crossing, error_value("refused", "non_repeatable tools cannot be called from a state that may run again"));
        }
        if kind == "deduplicated" && key.is_none() {
            return finish(&mut crossing, error_value("refused", "a deduplicated tool needs the call's identity: call_name or idempotency_key"));
        }
        if let Err(why) = schema::validate(&tool.input_schema, &arguments) {
            return finish(&mut crossing, error_value("invalid", &why));
        }
        let keyed = kind == "deduplicated";
        let scope = self.task(a)["workspace"].clone();
        // the journal (the Python engine's): a keyed call is recorded before it is sent
        let mut key = key;
        if keyed {
            let journal_key = key.clone().unwrap();
            let mut request = Map::new();
            for (k, v) in binding.as_object().cloned().unwrap_or_default() {
                if k != "policy_digest" {
                    request.insert(k, v);
                }
            }
            let digest = digest_of(&json!({
                "binding": request, "operation": tool.operation, "arguments": arguments,
                "workspace": a.workspace, "scope": scope,
            }));
            let (entry, created) = match self.store.begin_call(&a.record.id, &journal_key, &effect, &digest, now()) {
                Ok(found) => found,
                Err(e) => {
                    a.state.lock().unwrap().blocked = Some(format!("{effect}: {e}"));
                    return finish(&mut crossing, error_value("refused", &e.to_string()));
                }
            };
            let generation = entry.get("generation").and_then(Value::as_i64).unwrap_or(0);
            if !created {
                let status = entry["status"].as_str().unwrap_or("").to_string();
                crossing["earlier"] = json!(status);
                if status == "completed" && entry.get("result").is_some() {
                    return finish(&mut crossing, json!({"result": entry["result"]}));
                }
                if status == "replay" || status == "failed" {
                    let mut detail = Map::new();
                    detail.insert("generation".into(), json!(generation));
                    let _ = self.store.end_call(&journal_key, "sent", None, &detail);
                }
                if status == "indeterminate" && entry.get("clear_by") == Some(&json!("operator")) {
                    let reason = format!("{effect}: the outcome of call {journal_key} is unknown; an operator must resolve it");
                    a.state.lock().unwrap().blocked = Some(reason.clone());
                    return finish(&mut crossing, error_value("indeterminate", &reason));
                }
                // otherwise sent again: a deduplicated provider applies a key once
            }
            // an operator's replay is a new request to the provider: a new generation of the key
            if generation > 0 {
                key = Some(format!("{journal_key}~g{generation}"));
            }
            key = key.or(Some(journal_key));
        }
        let journal_key = body.get("idempotency_key").and_then(Value::as_str).map(String::from).or_else(|| call_name.map(|n| a.record.key(&["call", n])));
        let settle = |status: &str, detail: Value| {
            if keyed {
                if let Some(k) = &journal_key {
                    let _ = self.store.end_call(k, status, None, detail.as_object().unwrap_or(&Map::new()));
                }
            }
        };
        let timeout = tool.policy.get("timeout").and_then(Value::as_f64).unwrap_or(30.0);
        for n in 1..=tool.max_attempts() {
            crossing["attempts"] = json!(n);
            let execution = uuid::Uuid::new_v4().simple().to_string()[..12].to_string();
            let served = if tool.provider == "worker" {
                None
            } else {
                // a registered server runs it, here in the engine; the worker only waits
                let provider = self.servers.provider(&tool.provider);
                let (operation, arguments, key) = (tool.operation.clone(), arguments.clone(), key.clone());
                let workspace = a.workspace.clone();
                Some(match provider {
                    None => json!({"outcome": "failed", "error": {"class": "unavailable", "message": format!("the server {} is not reachable", tool.provider)}}),
                    Some(provider) => tokio::task::spawn_blocking(move || {
                        crate::servers::report(provider.invoke(&operation, &arguments, key.as_deref(), Some(&workspace)))
                    })
                    .await
                    .unwrap_or_else(|e| json!({"outcome": "unknown", "error": {"class": "indeterminate", "message": e.to_string()}})),
                })
            };
            if served.is_none() {
                let instruction = json!({"execute": {
                    "execution": execution, "effect": effect, "arguments": arguments, "key": key,
                    "attempt": n, "deadline": null, "scope": scope,
                }});
                if instruct.send(instruction).await.is_err() {
                    return Value::Null;
                }
            }
            let received = match served {
                Some(report) => Ok(Some(report)),
                None => tokio::time::timeout(Duration::from_secs_f64(timeout + 60.0), reports.recv()).await,
            };
            let report = match received {
                Ok(Some(report)) => report,
                _ => {
                    // the worker went away or never answered: the outcome is unknown
                    settle("indeterminate", json!({"clear_by": "operator"}));
                    a.state.lock().unwrap().blocked = Some(format!("{effect}: no report from the worker"));
                    return finish(&mut crossing, error_value("indeterminate", "no report from the worker"));
                }
            };
            match report.get("outcome").and_then(Value::as_str) {
                Some("completed") => {
                    let result = report.get("result").cloned().unwrap_or(Value::Null);
                    if let Some(output) = &tool.output_schema {
                        if let Err(why) = schema::validate(output, &result) {
                            return finish(&mut crossing, error_value("failed", &format!("result breaks its schema: {why}")));
                        }
                    }
                    settle("completed", json!({}));
                    return finish(&mut crossing, json!({"result": result}));
                }
                Some("unknown") => {
                    settle("indeterminate", json!({"clear_by": "operator"}));
                    let message = report.pointer("/error/message").and_then(Value::as_str).unwrap_or("outcome unknown").to_string();
                    a.state.lock().unwrap().blocked = Some(format!("{effect}: {message}"));
                    return finish(&mut crossing, error_value("indeterminate", &message));
                }
                _ => {
                    let class = report.pointer("/error/class").and_then(Value::as_str).unwrap_or("failed").to_string();
                    let message = report.pointer("/error/message").and_then(Value::as_str).unwrap_or("").to_string();
                    let retryable = matches!(class.as_str(), "transient" | "timeout" | "unavailable");
                    if retryable && n < tool.max_attempts() {
                        continue;
                    }
                    settle("failed", json!({"error": message.chars().take(300).collect::<String>()}));
                    return finish(&mut crossing, error_value(&class, &message));
                }
            }
        }
        finish(&mut crossing, error_value("failed", "no attempts left"))
    }

    // ---- artifacts, reads and files inside an attempt ----------------------------------------
    pub fn write_artifact(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let operation = op_of(body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let kind = body.get("artifact_type").and_then(Value::as_str).unwrap_or("").to_string();
        if !a.agent_type.may_write(&kind) {
            return Err(refused(422, format!("NotDeclared: agent {} does not declare writing {kind}", a.agent_type.name)));
        }
        let mut artifact = json!({
            "artifact_type": kind,
            "payload": body.get("payload").cloned().unwrap_or(json!({})),
            "summary": body.get("summary").cloned().unwrap_or(json!({})),
            "schema_version": body.get("schema_version").cloned().unwrap_or(json!(ARTIFACT_SCHEMA)),
        });
        if let Value::Object(given) = body {
            for (k, v) in given {
                if !["operation", "artifact_type", "payload", "summary", "schema_version"].contains(&k.as_str()) {
                    artifact[k] = v.clone();
                }
            }
        }
        let text = dumps(&artifact);
        let sha = hex::encode(<sha2::Sha256 as sha2::Digest>::digest(text.as_bytes()));
        let path = format!("home/{}/objects/{sha}.json", a.record.id);
        match self.files.create(&a.workspace, &path, text.as_bytes()) {
            Ok(true) => {}
            Ok(false) => {
                let _ = self.files.put(&a.workspace, &path, text.as_bytes());
            }
            Err(e) => return Err(refused(422, format!("the object could not be stored: {e}"))),
        }
        let answer = json!({"path": path});
        let mut state = a.state.lock().unwrap();
        let n = state.published.len();
        state.published.insert(kind, json!({"path": path, "sha256": sha, "step": a.record.step, "n": n}));
        state.responses.insert(operation, answer.clone());
        Ok(answer)
    }

    fn published_ref(&self, a: &Attempt, kind: &str, by: Option<&str>) -> Result<Option<Value>, Refused> {
        if by.is_none() || by == Some(a.record.id.as_str()) {
            if let Some(found) = a.state.lock().unwrap().published.get(kind).cloned() {
                return Ok(Some(found));
            }
        }
        let tree = self.store.tree(root_of(&a.record.id)).map_err(|e| refused(500, e.to_string()))?;
        let chosen: Vec<&Record> = match by {
            None => tree.iter().collect(),
            Some(by) => {
                let rules: [&dyn Fn(&Record) -> bool; 4] = [
                    &|r: &Record| a.record.children.get(by).and_then(Value::as_str) == Some(r.id.as_str()),
                    &|r: &Record| r.name.as_deref() == Some(by) && r.parent == a.record.parent,
                    &|r: &Record| r.name.as_deref() == Some(by),
                    &|r: &Record| r.id == by,
                ];
                rules
                    .iter()
                    .map(|rule| tree.iter().filter(|r| rule(r)).collect::<Vec<_>>())
                    .find(|found| !found.is_empty())
                    .unwrap_or_default()
            }
        };
        let found: Vec<&&Record> = chosen.iter().filter(|r| r.published.contains_key(kind)).collect();
        if found.len() > 1 {
            let ids: Vec<&String> = found.iter().map(|r| &r.id).collect();
            return Err(refused(422, format!("{kind} is published by {ids:?}; pass by=")));
        }
        Ok(found.first().map(|r| r.published[kind].clone()))
    }

    pub fn read_artifact(&self, a: &Attempt, kind: &str, by: Option<&str>) -> Result<Value, Refused> {
        if !a.agent_type.may_read(kind) {
            return Err(refused(422, format!("NotDeclared: agent {} does not declare reading {kind}", a.agent_type.name)));
        }
        let reference = self.published_ref(a, kind, by)?.ok_or_else(|| refused(404, format!("no agent of this tree has published {kind}")))?;
        let path = reference.get("path").and_then(Value::as_str).unwrap_or("");
        let bytes = self.read_object(path).map_err(|e| refused(404, e))?;
        serde_json::from_slice(&bytes).map_err(|e| refused(500, e.to_string()))
    }

    pub fn has_artifact(&self, a: &Attempt, kind: &str, by: Option<&str>) -> Result<bool, Refused> {
        if !a.agent_type.may_read(kind) {
            return Err(refused(422, format!("NotDeclared: agent {} does not declare reading {kind}", a.agent_type.name)));
        }
        Ok(self.published_ref(a, kind, by)?.is_some())
    }

    /// A file under an agent's home, read in the workspace of the agent the path names.
    fn read_object(&self, path: &str) -> Result<Vec<u8>, String> {
        let parts: Vec<&str> = path.split('/').collect();
        if parts.first() != Some(&"home") || parts.len() < 3 {
            return Err(format!("no object {path}"));
        }
        let folder = parts.iter().enumerate().skip(2).find(|(_, p)| HOME_FOLDERS.contains(p)).map(|(i, _)| i);
        let owner = folder.map(|f| parts[1..f].join("/")).unwrap_or(parts[1].to_string());
        let workspace = self.workspace_of(&owner);
        self.files.get(&workspace, path).map_err(|_| format!("no object {path}"))
    }

    fn workspace_of(&self, agent_id: &str) -> String {
        let parts: Vec<&str> = agent_id.split('/').collect();
        for depth in (1..=parts.len()).rev() {
            let id = parts[..depth].join("/");
            if let Ok(Some(record)) = self.store.find(&id) {
                if let Some(ws) = record.workspace.filter(|w| !w.is_empty()) {
                    return ws;
                }
            }
        }
        parts[0].to_string()
    }

    pub fn state_of(&self, a: &Attempt) -> Value {
        let tree = self.store.tree(root_of(&a.record.id)).unwrap_or_default();
        let mut out = Map::new();
        for r in tree {
            let mut entry = r.notes.clone();
            entry.insert("published".into(), json!(r.published.keys().collect::<Vec<_>>()));
            out.insert(r.name.clone().unwrap_or(r.id.clone()), Value::Object(entry));
        }
        Value::Object(out)
    }

    pub fn children_of(&self, a: &Attempt) -> Value {
        let mut out = vec![];
        for (name, id) in &a.record.children {
            let id = id.as_str().unwrap_or("");
            if let Ok(Some(child)) = self.store.find(id) {
                let lease = self.store.lease(id).ok().flatten();
                out.push(json!({
                    "name": name, "id": id, "agent": child.agent, "status": child.status,
                    "view": view(&child, lease.as_ref(), now()), "error": child.error,
                    "published": child.published.keys().collect::<Vec<_>>(),
                }));
            }
        }
        json!(out)
    }

    fn mine(&self, a: &Attempt, path: &str) -> bool {
        let home = format!("home/{}/", a.record.id);
        path.starts_with(&home)
            && !a.record.children.values().any(|c| {
                c.as_str().is_some_and(|c| path.starts_with(&format!("home/{c}/")))
            })
    }

    fn check_read(&self, a: &Attempt, path: &str) -> Result<(), Refused> {
        if path.starts_with("shared/") || path.starts_with("run/") || self.mine(a, path) {
            return Ok(());
        }
        if let Some(rest) = path.strip_prefix("home/") {
            let parts: Vec<&str> = rest.split('/').collect();
            let folder = parts.iter().enumerate().skip(1).find(|(_, p)| HOME_FOLDERS.contains(p));
            if let Some((_, &"skills")) = folder {
                return Ok(());
            }
            if let Some((_, &"objects")) = folder {
                let own: Vec<String> = a.state.lock().unwrap().published.values().filter_map(|r| r.get("path").and_then(Value::as_str).map(String::from)).collect();
                let tree = self.store.tree(root_of(&a.record.id)).unwrap_or_default();
                let published = own.iter().any(|p| p == path)
                    || tree.iter().any(|r| r.published.values().any(|v| v.get("path").and_then(Value::as_str) == Some(path)));
                if published {
                    return Ok(());
                }
                return Err(refused(403, format!("{path} is not a published object")));
            }
        }
        Err(refused(403, format!("{} may not read {path}", a.record.id)))
    }

    fn check_write(&self, a: &Attempt, path: &str) -> Result<(), Refused> {
        if path.starts_with("shared/") {
            if a.mode == "ro" {
                return Err(refused(403, format!("{} works attached (read-only) to another run's workspace; it may not write shared/", a.record.id)));
            }
            return Ok(());
        }
        let private = format!("home/{}/private/", a.record.id);
        if path.starts_with(&private) && self.mine(a, path) {
            return Ok(());
        }
        if path.starts_with(&format!("{}/", a.record.staging(a.lease.epoch))) {
            return Ok(());
        }
        Err(refused(403, format!("{} may not write {path}", a.record.id)))
    }

    pub fn file_op(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        use base64::Engine as _;
        let b64 = base64::engine::general_purpose::STANDARD;
        let op = body.get("op").and_then(Value::as_str).unwrap_or("");
        let raw = body.get("path").and_then(Value::as_str).unwrap_or("");
        let data = || b64.decode(body.get("data").and_then(Value::as_str).unwrap_or("")).unwrap_or_default();
        if op == "list" {
            let prefix = body.get("prefix").and_then(Value::as_str).unwrap_or("");
            let paths: Vec<String> = self
                .files
                .list(&a.workspace, prefix)
                .into_iter()
                .filter(|p| self.check_read(a, p).is_ok())
                .collect();
            return Ok(json!({"paths": paths}));
        }
        let path = clean(raw).map_err(|e| refused(422, e))?;
        match op {
            "read" => {
                self.check_read(a, &path)?;
                let bytes = self.files.get(&a.workspace, &path).map_err(|_| refused(404, format!("no file {path}")))?;
                Ok(json!({"data": b64.encode(bytes)}))
            }
            "exists" => {
                self.check_read(a, &path)?;
                Ok(json!({"exists": self.files.exists(&a.workspace, &path)}))
            }
            "write" => {
                self.check_write(a, &path)?;
                self.files.put(&a.workspace, &path, &data()).map_err(|e| refused(422, e.to_string()))?;
                Ok(json!({"ok": true}))
            }
            "create" => {
                if !(path.starts_with(&format!("home/{}/skills/", a.record.id)) && self.mine(a, &path)) {
                    return Err(refused(403, format!("{} may create only in its own skills/ folder", a.record.id)));
                }
                let created = self.files.create(&a.workspace, &path, &data()).map_err(|e| refused(422, e.to_string()))?;
                Ok(json!({"created": created}))
            }
            "digest" => {
                self.check_read(a, &path)?;
                Ok(json!({"digest": self.files.get(&a.workspace, &path).ok().map(|b| format!("sha256:{}", hex::encode(<sha2::Sha256 as sha2::Digest>::digest(&b))))}))
            }
            "edit" => {
                self.check_write(a, &path)?;
                let body_bytes = data();
                let new = format!("sha256:{}", hex::encode(<sha2::Sha256 as sha2::Digest>::digest(&body_bytes)));
                let current = self.files.get(&a.workspace, &path).ok().map(|b| format!("sha256:{}", hex::encode(<sha2::Sha256 as sha2::Digest>::digest(&b))));
                if current.as_deref() == Some(new.as_str()) {
                    return Ok(json!({"digest": "already"}));
                }
                let expected = body.get("expected").and_then(Value::as_str);
                if current.as_deref() != expected {
                    return Err(refused(422, format!("FileChanged: {path} changed since it was read")));
                }
                self.files.put(&a.workspace, &path, &body_bytes).map_err(|e| refused(422, e.to_string()))?;
                Ok(json!({"digest": "applied"}))
            }
            other => Err(refused(400, format!("unknown file op {other:?}"))),
        }
    }

    pub fn complete(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let operation = op_of(body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let outcome = self.outcome_of(a, body);
        if let Some(sender) = a.outcome.lock().unwrap().take() {
            let _ = sender.send(outcome);
        }
        let answer = json!({"accepted": true});
        a.state.lock().unwrap().responses.insert(operation, answer.clone());
        Ok(answer)
    }

    /// What the worker asked for, checked against the agent type; never trusted as it is.
    fn outcome_of(&self, a: &Attempt, body: &Value) -> Outcome {
        let (published, crossings, blocked) = {
            let s = a.state.lock().unwrap();
            (s.published.clone(), s.crossings.clone(), s.blocked.clone())
        };
        if let Some(blocked) = blocked {
            return Outcome::Fault(Fault { error: format!("indeterminate: {blocked}"), crossings });
        }
        if let Some(fault) = body.get("fault") {
            let text = fault.as_str().map(String::from).unwrap_or(fault.to_string());
            return Outcome::Fault(Fault { error: text.chars().take(2000).collect(), crossings });
        }
        let fault = |why: String| Outcome::Fault(Fault { error: format!("the worker's outcome is not valid: {why}"), crossings: crossings.clone() });
        let states = &a.agent_type.states;
        let known = |name: Option<&Value>, what: &str| -> Result<Option<String>, String> {
            match name {
                None | Some(Value::Null) => Ok(None),
                Some(Value::String(s)) if states.contains(s) => Ok(Some(s.clone())),
                Some(other) => Err(format!("{what} names no state of this agent type: {other}")),
            }
        };
        let Some(data) = body.get("data").and_then(Value::as_object).cloned() else {
            return fault("data must be an object".into());
        };
        let mut spawns = vec![];
        if let Some(Value::Object(given)) = body.get("spawns") {
            for (name, child) in given {
                let agent = child.get("agent").and_then(Value::as_str).unwrap_or("").to_string();
                if !a.agent_type.may_spawn(&agent) {
                    return Outcome::Fault(Fault { error: format!("agent {} may not spawn {agent}", a.agent_type.name), crossings });
                }
                let input = child.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
                spawns.push((name.clone(), agent, input));
            }
        }
        let signals = body
            .get("signals")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(|s| Some((s.get(0)?.as_str()?.to_string(), s.get(1)?.clone()))).collect())
            .unwrap_or_default();
        let mut t = Transition {
            data,
            spawns,
            attach: body.get("attach").and_then(Value::as_object).cloned().unwrap_or_default(),
            signals,
            published,
            signals_seen: body.get("signals_seen").and_then(Value::as_u64).unwrap_or(0) as usize,
            notes: body.get("notes").and_then(Value::as_object).cloned().unwrap_or_default(),
            crossings: crossings.clone(),
            ..Default::default()
        };
        if body.get("done").and_then(Value::as_bool).unwrap_or(false) {
            t.done = true;
        } else if let Some(wait) = body.get("wait").filter(|w| !w.is_null()) {
            match (known(body.get("then"), "then"), wait.as_object()) {
                (Ok(then), Some(w)) => {
                    if w.get("kind") == Some(&json!("join")) {
                        if let Err(why) = known(w.get("on_fault"), "on_fault") {
                            return fault(why);
                        }
                    }
                    t.wait = Some(w.clone());
                    t.then = then;
                }
                (Err(why), _) => return fault(why),
                (_, None) => return fault("wait must be an object".into()),
            }
        } else {
            match known(body.get("state"), "the next state") {
                Ok(Some(state)) => t.state = Some(state),
                Ok(None) => return fault("an outcome has one of: state, wait, done, fault".into()),
                Err(why) => return fault(why),
            }
        }
        Outcome::Transition(t)
    }

    // ---- client operations -------------------------------------------------------------------
    pub fn new_record(&self, t: &AgentType, id: &str, parent: Option<&str>, name: Option<&str>, input: Obj) -> Record {
        let mut r = Record::new(id, &t.name, &t.start);
        r.parent = parent.map(String::from);
        r.name = name.map(String::from);
        r.input = input;
        r.code = t.digest.clone();
        r.definition = json!({"name": t.name, "version": t.version, "code": t.digest}).as_object().unwrap().clone();
        let hub = self.hub.lock().unwrap();
        for (name, def) in hub.tools.iter() {
            if t.tools.iter().any(|pattern| crate::servers::matches(pattern, name)) {
                r.bindings.insert(name.clone(), def.binding());
            }
        }
        r
    }

    pub fn spawn(&self, agent: &str, input: Obj, root: Option<&str>) -> Result<String, Refused> {
        let t = self.agent_type(agent).ok_or_else(|| refused(400, format!("no agent type {agent} is registered")))?;
        let state = self.lifecycle(agent);
        if state == "draining" || state == "retired" {
            return Err(refused(400, format!("{agent} {} is {state}: it takes no new runs", t.version)));
        }
        if let Some(schema) = &t.input {
            schema::validate(schema, &Value::Object(input.clone())).map_err(|e| refused(400, format!("input for {agent} is invalid: {e}")))?;
        }
        let id = root.map(String::from).unwrap_or_else(|| format!("{}-{}", agent.rsplit(':').next().unwrap_or(agent), &uuid::Uuid::new_v4().simple().to_string()[..8]));
        if id.is_empty() || id.contains('/') || HOME_FOLDERS.contains(&id.as_str()) {
            return Err(refused(400, format!("{id:?} cannot name a root")));
        }
        let mut record = self.new_record(&t, &id, None, None, input);
        record.intents = vec![json!({"id": format!("{id}/init"), "kind": "init", "done": false}).as_object().unwrap().clone()];
        if !self.store.create(record).map_err(|e| refused(500, e.to_string()))? {
            return Err(refused(400, format!("{id} exists")));
        }
        self.notify();
        Ok(id)
    }

    pub fn signal(&self, agent_id: &str, signal: &Value) -> Result<(), Refused> {
        if let Some(problem) = signal_problem(signal) {
            return Err(refused(400, problem));
        }
        let record = self.store.load(agent_id).map_err(|e| refused(404, e.to_string()))?;
        if record.ended() {
            return Err(refused(409, format!("{agent_id} has ended ({}); it takes no more signals", record.status)));
        }
        if signal_name(signal) == "KILL" {
            self.store.kill(agent_id).map_err(|e| refused(500, e.to_string()))?;
            self.abandon_agent(agent_id);
        } else {
            let id = format!("user/{}", uuid::Uuid::new_v4().simple());
            self.store
                .append_inbox(agent_id, &id, &json!({"kind": "signal", "signal": signal}), None)
                .map_err(|e| refused(409, e.to_string()))?;
        }
        self.notify();
        Ok(())
    }

    pub fn answer(&self, question_id: &str, answer: &Value, by: &str) -> Result<(), Refused> {
        let agent_id = match question_id.rsplit_once("/question/") {
            Some((head, _)) if !head.is_empty() => head.rsplitn(3, '/').last().unwrap_or(head),
            _ => return Err(refused(400, format!("{question_id} is not a question id"))),
        };
        let qid = question_id.to_string();
        let check = |r: &Record| apply_answer(r, &qid, answer, by).map(|_| ()).map_err(|e| e.to_string());
        let stored = self
            .store
            .append_inbox(agent_id, question_id, &json!({"kind": "answer", "question_id": question_id, "answer": answer, "by": by}), Some(&check))
            .map_err(|e| refused(409, e.to_string()))?;
        if !stored {
            return Err(refused(409, format!("{question_id} is already answered")));
        }
        self.notify();
        Ok(())
    }

    fn abandon_agent(&self, agent_id: &str) {
        let ids: Vec<String> = self.hub.lock().unwrap().attempts.values().filter(|a| a.record.id == agent_id).map(|a| a.id.clone()).collect();
        for id in ids {
            self.abandon(&id);
        }
    }

    pub fn row(&self, r: &Record) -> Value {
        let lease = self.store.lease(&r.id).ok().flatten();
        json!({
            "id": r.id, "agent": r.agent, "parent": r.parent, "name": r.name, "state": r.state,
            "step": r.step, "revision": r.revision, "status": r.status,
            "view": view(r, lease.as_ref(), now()), "reasons": r.reasons, "error": r.error,
            "published": sorted_keys(&r.published),
            "children": r.children, "workspace": r.workspace,
            "workspace_mode": if r.workspace.is_some() { json!(r.workspace_mode) } else { Value::Null },
            "inherits": r.inherits, "definition": r.definition,
        })
    }

    pub fn get(&self, agent_id: &str) -> Result<Value, Refused> {
        let r = self.store.load(agent_id).map_err(|_| refused(404, "no such agent"))?;
        let lease = self.store.lease(agent_id).ok().flatten();
        let mut row = self.row(&r);
        row["input"] = json!(r.input);
        row["data"] = json!(r.data);
        row["notes"] = json!(r.notes);
        row["bindings"] = json!(r.bindings);
        row["intents"] = json!(r.intents);
        row["lease"] = lease.map(|l| json!({"owner": l.owner, "epoch": l.epoch, "expires": l.expires})).unwrap_or(Value::Null);
        Ok(row)
    }

    pub fn tree(&self, root: &str) -> Result<Value, Refused> {
        let tree = self.store.tree(root).map_err(|e| refused(500, e.to_string()))?;
        if tree.is_empty() {
            return Err(refused(404, "no such agent"));
        }
        Ok(json!(tree.iter().map(|r| self.row(r)).collect::<Vec<_>>()))
    }

    pub fn runs(&self) -> Value {
        let roots = self.store.roots().unwrap_or_default();
        json!(roots
            .iter()
            .map(|root| {
                let tree = self.store.tree(&root.id).unwrap_or_default();
                let mut views: BTreeMap<String, i64> = BTreeMap::new();
                for r in &tree {
                    let lease = self.store.lease(&r.id).ok().flatten();
                    *views.entry(view(r, lease.as_ref(), now())).or_default() += 1;
                }
                let mut row = self.row(root);
                row["agents"] = json!(tree.len());
                row["views"] = json!(views);
                row["questions"] = json!(tree.iter().map(|r| r.reasons.iter().filter(|x| x.get("kind") == Some(&json!("answer"))).count()).sum::<usize>());
                row
            })
            .collect::<Vec<_>>())
    }

    pub fn questions(&self) -> Value {
        let mut found = vec![];
        for root in self.store.roots().unwrap_or_default() {
            for r in self.store.tree(&root.id).unwrap_or_default() {
                for x in &r.reasons {
                    if x.get("kind") == Some(&json!("answer")) {
                        let mut q = Map::new();
                        q.insert("agent".into(), json!(r.id));
                        for (k, v) in x {
                            q.insert(k.clone(), v.clone());
                        }
                        found.push(Value::Object(q));
                    }
                }
            }
        }
        json!(found)
    }

    pub fn artifact(&self, root: &str, kind: &str, by: Option<&str>) -> Result<Value, Refused> {
        let tree = self.store.tree(root_of(root)).map_err(|e| refused(500, e.to_string()))?;
        let published: Vec<&Record> = tree.iter().filter(|r| r.published.contains_key(kind)).collect();
        let found: Vec<&&Record> = match by {
            None => {
                let own: Vec<&&Record> = published.iter().filter(|r| r.id == root).collect();
                if own.len() == 1 { own } else { published.iter().collect() }
            }
            Some(by) => published.iter().filter(|r| r.id == by || r.name.as_deref() == Some(by)).collect(),
        };
        if found.len() != 1 {
            return Err(refused(404, format!("{kind}: published by {:?}", found.iter().map(|r| &r.id).collect::<Vec<_>>())));
        }
        let path = found[0].published[kind].get("path").and_then(Value::as_str).unwrap_or("");
        let bytes = self.read_object(path).map_err(|e| refused(404, e))?;
        serde_json::from_slice(&bytes).map_err(|e| refused(500, e.to_string()))
    }

    // ---- the executor ------------------------------------------------------------------------
    pub async fn executor(self: Arc<Self>) {
        loop {
            self.tick();
            let pause = tokio::time::sleep(Duration::from_secs_f64(self.cfg.scan_every.max(0.01)));
            tokio::select! { _ = pause => {}, _ = self.wake.notified() => {} }
        }
    }

    fn tick(self: &Arc<Self>) {
        // maintenance mode (store-wide): messages, signals and intents are still applied,
        // running steps finish, no new step starts
        let held = self.maintenance();
        let work = match self.store.scan_work() {
            Ok(work) => work,
            Err(e) => {
                eprintln!("scan: {e}");
                return;
            }
        };
        for record in work {
            if self.running.lock().unwrap().contains(&record.id) {
                continue;
            }
            if let Err(e) = self.process(record.clone(), held) {
                match e {
                    StoreError::Busy(_) | StoreError::Conflict(_) => {}
                    other => eprintln!("{}: {other}", record.id),
                }
            }
        }
    }

    fn process(self: &Arc<Self>, record: Record, held: bool) -> Result<(), StoreError> {
        let now_ = now();
        if self.store.lease(&record.id)?.is_some_and(|l| l.valid(now_)) {
            return Ok(());
        }
        let record = self.apply_inbox(record)?;
        let record = self.resolve(record)?;
        let record = self.carry_out(record)?;
        if !held && is_runnable(&record, None, now()) && self.serving(&record.agent) && self.pinned_lifecycle(&record) != "retired" {
            self.start(record);
        }
        Ok(())
    }

    fn control(&self, record: &Record, change: impl Fn(&Record) -> Result<Record, KernelError> + Send + Sync, kind: &str, detail: Value) -> Result<Record, StoreError> {
        let detail = detail.as_object().cloned().unwrap_or_default();
        let saved = self.store.commit_control(&record.id, record.revision, change, now(), kind, detail)?;
        if saved.revision != record.revision {
            self.notify();
        }
        Ok(saved)
    }

    fn apply_inbox(&self, mut record: Record) -> Result<Record, StoreError> {
        for item in self.store.read_inbox(&record.id, record.inbox_applied)? {
            let message = item["message"].clone();
            let n = item["n"].as_i64().unwrap_or(0);
            let kind = message.get("kind").and_then(Value::as_str).unwrap_or("").to_string();
            let mut problem = match kind.as_str() {
                "signal" => signal_problem(message.get("signal").unwrap_or(&Value::Null)),
                "answer" => apply_answer(&record, message["question_id"].as_str().unwrap_or(""), &message["answer"], message.get("by").and_then(Value::as_str).unwrap_or("person"))
                    .err()
                    .map(|e| format!("answer not applied: {e}")),
                "repin" => None,
                _ => Some("not a message".to_string()),
            };
            if problem.is_none() && record.ended() {
                problem = Some("arrived as it ended".into());
            }
            if let Some(problem) = problem {
                let payload = message.get("signal").or(message.get("answer")).cloned().unwrap_or(message.clone());
                record = self.control(&record, |r| Ok(undeliver(r, payload.clone(), &problem, Some(n))), "undelivered", json!({"message_id": item["id"], "reason": problem}))?;
                continue;
            }
            let m = message.clone();
            let change = move |r: &Record| -> Result<Record, KernelError> {
                let mut out = match kind.as_str() {
                    "answer" => apply_answer(r, m["question_id"].as_str().unwrap_or(""), &m["answer"], m.get("by").and_then(Value::as_str).unwrap_or("person")).unwrap_or_else(|_| r.clone()),
                    "repin" => {
                        let mut out = r.clone();
                        out.definition = m["definition"].as_object().cloned().unwrap_or_default();
                        out.bindings = m["bindings"].as_object().cloned().unwrap_or_default();
                        out
                    }
                    _ => apply_signal(r, &m["signal"])?,
                };
                out.inbox_applied = n;
                Ok(out)
            };
            let detail = match message.get("kind").and_then(Value::as_str) {
                Some("answer") => json!({"question_id": message["question_id"]}),
                Some("signal") => json!({"signal": signal_name(&message["signal"])}),
                _ => json!({}),
            };
            let label = match message.get("kind").and_then(Value::as_str) {
                Some("answer") => "answer",
                Some("repin") => "repin",
                _ => "signal",
            };
            record = self.control(&record, change, label, detail)?;
        }
        Ok(record)
    }

    fn child_view(&self, child: &Record, parent: &Record) -> ChildView {
        let view = ChildView::of(child);
        if view.fault.is_none() {
            return view;
        }
        let ending = ["CONT", "TERM", "KILL"];
        for intent in parent.pending_intents() {
            if intent.get("kind") == Some(&json!("signal"))
                && intent.get("target") == Some(&json!(child.id))
                && ending.contains(&signal_name(intent.get("signal").unwrap_or(&Value::Null)).as_str())
            {
                return ChildView { status: child.status.clone(), fault: None };
            }
        }
        for item in self.store.read_inbox(&child.id, child.inbox_applied).unwrap_or_default() {
            let m = &item["message"];
            if m.get("kind") == Some(&json!("signal")) && ending.contains(&signal_name(m.get("signal").unwrap_or(&Value::Null)).as_str()) {
                return ChildView { status: child.status.clone(), fault: None };
            }
        }
        view
    }

    fn resolve(&self, record: Record) -> Result<Record, StoreError> {
        let waits: Vec<&Obj> = record.reasons.iter().filter(|r| matches!(r.get("kind").and_then(Value::as_str), Some("join" | "sleep" | "answer"))).collect();
        if waits.is_empty() || record.ended() {
            return Ok(record);
        }
        let mut views = BTreeMap::new();
        for reason in &waits {
            for name in strings(reason.get("children")) {
                if let Some(id) = record.children.get(&name).and_then(Value::as_str) {
                    if let Some(child) = self.store.find(id)? {
                        views.insert(name.clone(), self.child_view(&child, &record));
                    }
                }
            }
        }
        let now_ = now();
        let resolved = resolve_wait(&record, &views, now_);
        if resolved == record {
            return Ok(record);
        }
        let wake = resolved.wake.as_ref().and_then(|w| w.get("kind").cloned()).unwrap_or(Value::Null);
        self.control(&record, |r| Ok(resolve_wait(r, &views, now_)), "woke", json!({"wake": wake}))
    }

    fn carry_out(&self, mut record: Record) -> Result<Record, StoreError> {
        let pending: Vec<Obj> = record.pending_intents().into_iter().cloned().collect();
        for intent in pending {
            let id = intent.get("id").and_then(Value::as_str).unwrap_or("").to_string();
            if record.reason("fault").and_then(|f| f.get("intent")) == Some(&json!(id)) {
                continue;
            }
            let mut detail = json!({"intent": id});
            match intent.get("kind").and_then(Value::as_str) {
                Some("init") => {
                    let workspace = record.workspace.clone().unwrap_or(record.id.clone());
                    let path = if record.workspace.is_some() { format!("home/{}/input.json", record.id) } else { "shared/input/input.json".into() };
                    if let Err(e) = self.files.put(&workspace, &path, dumps(&json!(record.input)).as_bytes()) {
                        let error = format!("cannot prepare the workspace: {e}");
                        return self.control(&record, |r| Ok(spawn_fault(r, &error, &id)), "fault", json!({"intent": id}));
                    }
                }
                Some("spawn") => {
                    let parent_type = self.agent_type(&record.agent);
                    let target = intent.get("agent").and_then(Value::as_str).unwrap_or("");
                    let child_type = self.agent_type(target).or_else(|| {
                        let prefix = record.agent.rsplit_once(':').map(|(p, _)| p.to_string());
                        prefix.and_then(|p| self.agent_type(&format!("{p}:{target}")))
                    });
                    match (parent_type, child_type) {
                        (_, None) => {
                            let error = format!("cannot spawn {} ({target}): not registered", intent.get("name").and_then(Value::as_str).unwrap_or(""));
                            return self.control(&record, |r| Ok(spawn_fault(r, &error, &id)), "fault", json!({"intent": id}));
                        }
                        (_, Some(child_type)) => {
                            let input = intent.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
                            let mut child = self.new_record(&child_type, &id, Some(&record.id), intent.get("name").and_then(Value::as_str), input);
                            child.workspace = intent.get("workspace").and_then(Value::as_str).map(String::from);
                            child.workspace_mode = intent.get("workspace_mode").and_then(Value::as_str).unwrap_or("ro").to_string();
                            self.store.create(child)?;
                        }
                    }
                }
                _ => {
                    let target = intent.get("target").and_then(Value::as_str).unwrap_or("").to_string();
                    let signal = intent.get("signal").cloned().unwrap_or(Value::Null);
                    match self.store.find(&target)? {
                        None => detail["outcome"] = json!(format!("no agent {target}: the signal was not delivered")),
                        Some(_) if signal_name(&signal) == "KILL" => {
                            self.store.kill(&target)?;
                            self.abandon_agent(&target);
                        }
                        Some(_) => match self.store.append_inbox(&target, &id, &json!({"kind": "signal", "signal": signal}), None) {
                            Ok(_) | Err(StoreError::Ended(_)) => {}
                            Err(e) => return Err(e),
                        },
                    }
                }
            }
            record = self.control(&record, |r| mark_intent_done(r, &id), "intent", detail)?;
        }
        Ok(record)
    }

    /// The lifecycle of the version this instance is pinned to.
    fn pinned_lifecycle(&self, record: &Record) -> String {
        let version = record.definition.get("version").and_then(Value::as_str).unwrap_or("");
        lifecycle_of(&self.lifecycles(), &record.agent, version)
    }

    fn start(self: &Arc<Self>, record: Record) {
        self.running.lock().unwrap().insert(record.id.clone());
        let engine = self.clone();
        tokio::spawn(async move {
            let id = record.id.clone();
            engine.step(record).await;
            engine.running.lock().unwrap().remove(&id);
            engine.notify();
        });
    }

    async fn step(self: &Arc<Self>, record: Record) {
        let Some(agent_type) = self.agent_type(&record.agent) else { return };
        let Ok(Some(mut lease)) = self.store.try_acquire(&record.id, &self.owner, self.cfg.lease_ttl, now()) else { return };
        let Ok(record) = self.store.load(&record.id) else { return };
        if !self.store.read_inbox(&record.id, record.inbox_applied).unwrap_or_default().is_empty() || !is_runnable(&record, None, now()) {
            let _ = self.store.release(&record.id, &lease);
            return;
        }
        let (tx, mut rx) = oneshot::channel();
        let workspace = self.workspace_of(&record.id);
        let mode = {
            let parts: Vec<&str> = record.id.split('/').collect();
            let mut mode = "own".to_string();
            for depth in (1..=parts.len()).rev() {
                if let Ok(Some(r)) = self.store.find(&parts[..depth].join("/")) {
                    if r.workspace.is_some() {
                        mode = r.workspace_mode.clone();
                        break;
                    }
                }
            }
            mode
        };
        let attempt = Arc::new(Attempt {
            id: format!("{}@{}", record.id, lease.epoch),
            record: record.clone(),
            lease: lease.clone(),
            credential: token(),
            agent_type,
            workspace,
            mode,
            created: Instant::now(),
            state: Mutex::new(AttemptState::default()),
            outcome: Mutex::new(Some(tx)),
        });
        {
            let mut hub = self.hub.lock().unwrap();
            hub.attempts.insert(attempt.id.clone(), attempt.clone());
            hub.pending.push_back(attempt.id.clone());
        }
        self.changed.notify_waiters();
        let outcome = loop {
            let renew = tokio::time::sleep(Duration::from_secs_f64(self.cfg.beat));
            tokio::select! {
                got = &mut rx => break got.ok(),
                _ = renew => {
                    match self.store.renew(&record.id, &lease, self.cfg.lease_ttl, now()) {
                        Ok(Some(renewed)) => lease = renewed,
                        _ => break None, // the lease is lost: nothing of this attempt commits
                    }
                }
            }
        };
        {
            let mut hub = self.hub.lock().unwrap();
            hub.attempts.remove(&attempt.id);
            hub.pending.retain(|a| a != &attempt.id);
            for s in hub.sessions.values_mut() {
                s.held.remove(&attempt.id);
            }
        }
        let Some(outcome) = outcome else {
            eprintln!("{}: step {} cancelled; nothing committed", record.id, record.step);
            let _ = self.store.release(&record.id, &lease);
            return;
        };
        let outcome = self.checked(&record, outcome);
        match self.store.commit_step(&record.id, &lease, record.step, &outcome, now()) {
            Ok(_) => {}
            Err(StoreError::Kernel(e)) => {
                let fault = Outcome::Fault(Fault { error: format!("invalid transition: {e}"), crossings: vec![] });
                if self.store.commit_step(&record.id, &lease, record.step, &fault, now()).is_err() {
                    let _ = self.store.release(&record.id, &lease);
                }
            }
            Err(StoreError::Unread(_)) => {
                let _ = self.store.release(&record.id, &lease);
            }
            Err(e) => {
                eprintln!("{}: step {} not committed: {e}", record.id, record.step);
                let _ = self.store.release(&record.id, &lease);
            }
        }
        self.notify();
    }

    /// The engine's checks of an outcome, wherever the state ran.
    fn checked(&self, record: &Record, outcome: Outcome) -> Outcome {
        let Outcome::Transition(t) = &outcome else { return outcome };
        for (_, target, _) in &t.spawns {
            if let Some(child) = self.agent_type(target) {
                let state = self.lifecycle(&child.name);
                if state == "draining" || state == "retired" {
                    return Outcome::Fault(Fault {
                        error: format!("cannot spawn {target}: {} {} is {state}: it takes no new runs", child.name, child.version),
                        crossings: t.crossings.clone(),
                    });
                }
            }
        }
        if t.done && !record.terminating {
            let ending: HashSet<String> = t
                .signals
                .iter()
                .filter(|(_, s)| matches!(signal_name(s).as_str(), "TERM" | "KILL"))
                .map(|(target, _)| target.clone())
                .chain(record.intents.iter().filter(|i| i.get("kind") == Some(&json!("signal")) && matches!(signal_name(i.get("signal").unwrap_or(&Value::Null)).as_str(), "TERM" | "KILL")).filter_map(|i| i.get("target").and_then(Value::as_str).map(String::from)))
                .collect();
            let mut live = vec![];
            for (name, child) in &record.children {
                let child = child.as_str().unwrap_or("");
                if ending.contains(child) {
                    continue;
                }
                if self.store.find(child).ok().flatten().is_some_and(|c| !c.ended()) {
                    live.push(name.clone());
                }
            }
            if !live.is_empty() {
                live.sort();
                return Outcome::Fault(Fault {
                    error: format!("{} finished while children are live: {} (join them, or end them with TERM or KILL, before finishing)", record.agent, live.join(", ")),
                    crossings: t.crossings.clone(),
                });
            }
        }
        outcome
    }
}

fn register(hub: &mut Hub, t: AgentType, tools: Option<&Value>) {
    for tool in tools.and_then(Value::as_array).cloned().unwrap_or_default() {
        if let Some(def) = ToolDef::from_declaration(&tool) {
            if t.tools.iter().any(|pattern| crate::servers::matches(pattern, &def.name)) {
                hub.tools.insert(def.name.clone(), def);
            }
        }
    }
    hub.types.insert(t.name.clone(), t);
}

async fn next_instruction(instructions: &Arc<tokio::sync::Mutex<mpsc::Receiver<Value>>>) -> Value {
    let mut receiver = instructions.lock().await;
    receiver.recv().await.unwrap_or_else(|| error_value("indeterminate", "the attempt ended"))
}

fn sorted_keys(map: &Obj) -> Vec<String> {
    let mut keys: Vec<String> = map.keys().cloned().collect();
    keys.sort();
    keys
}

fn lifecycle_of(all: &Map<String, Value>, type_name: &str, version: &str) -> String {
    all.get(&format!("{type_name}@{version}")).and_then(Value::as_str).unwrap_or("active").to_string()
}
