//! The registry (protocol §4–§5): durable agent and effect definitions, worker sessions and the
//! live implementations they offer, and the resolution of an agent's required effects.

use crate::core::*;
use crate::versions;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::Arc;
use std::time::{Duration, Instant};

pub const LIFECYCLES: [&str; 4] = ["active", "deprecated", "draining", "retired"];

fn doc_id(kind: &str, name: &str, version: &str) -> String {
    format!("{kind}:{name}@{version}")
}

/// What resolution found for one requirement.
#[derive(Clone, Debug)]
pub struct Resolved {
    pub effect: String,
    pub range: String,
    pub required: bool,
    pub version: Option<String>,
    pub reason: Option<String>,
}

impl Resolved {
    pub fn row(&self) -> Value {
        json!({"effect": self.effect, "range": self.range, "required": self.required,
               "version": self.version, "problem": self.reason})
    }
}

impl Engine {
    // ---- definitions ---------------------------------------------------------------------
    pub fn definition(&self, kind: &str, name: &str, version: &str) -> Option<Value> {
        self.store.doc("definition", &doc_id(kind, name, version)).ok().flatten()
    }

    pub fn definitions(&self, kind: &str) -> Vec<Value> {
        self.store.docs("definition", &format!("{kind}:")).unwrap_or_default()
    }

    /// Versions of a definition, highest first.
    pub fn versions_of(&self, kind: &str, name: &str) -> Vec<Value> {
        let mut found = self.store.docs("definition", &format!("{kind}:{name}@")).unwrap_or_default();
        found.retain(|d| d["name"] == json!(name));
        found.sort_by(|a, b| {
            let (x, y) = (a["version"].as_str().unwrap_or("0"), b["version"].as_str().unwrap_or("0"));
            versions::compare(y, x).unwrap_or(std::cmp::Ordering::Equal)
        });
        found
    }

    /// Store a definition; the same version with another digest is refused.
    fn define(&self, kind: &str, d: &Value) -> Result<(), String> {
        let name = d.get("name").and_then(Value::as_str).filter(|n| !n.is_empty()).ok_or("a definition needs a name")?;
        let version = d.get("version").and_then(Value::as_str).ok_or("a definition needs a version")?;
        versions::parse(version)?;
        if kind == "effect" && !name.contains(':') {
            return Err(format!("an effect name is <namespace>:<operation>, not {name:?}"));
        }
        if kind == "agent" {
            AgentType::from_definition(d)?;
        }
        if kind == "effect" {
            let policy = d.pointer("/policy/kind").and_then(Value::as_str).unwrap_or("non_repeatable");
            if !["read_only", "idempotent", "deduplicated", "non_repeatable"].contains(&policy) {
                return Err(format!("{name}: unknown policy {policy}"));
            }
        }
        let digest = d.get("digest").cloned().unwrap_or(Value::Null);
        let mut body = d.clone();
        body["kind"] = json!(kind);
        self.store
            .update_doc("definition", &doc_id(kind, name, version), |current| match current {
                Some(existing) if existing.get("digest") != Some(&digest) => Err(entelia_store::StoreError::Refused(format!(
                    "{kind} {name} {version} is registered with another digest: give it a new version"
                ))),
                Some(_) => Ok((None, ())),
                None => {
                    let mut body = body.clone();
                    body["lifecycle"] = json!("active");
                    body["registered_at"] = json!(now());
                    Ok((Some(body), ()))
                }
            })
            .map_err(|e| e.to_string())
    }

    pub fn lifecycle_of(&self, kind: &str, name: &str, version: &str) -> String {
        self.definition(kind, name, version).and_then(|d| d["lifecycle"].as_str().map(String::from)).unwrap_or("active".into())
    }

    pub fn set_lifecycle(&self, kind: &str, name: &str, version: &str, state: &str) -> Result<Value, Refused> {
        if !LIFECYCLES.contains(&state) {
            return Err(refused(400, format!("a lifecycle is one of {LIFECYCLES:?}")));
        }
        let id = doc_id(kind, name, version);
        let found = self.store.doc("definition", &id).ok().flatten().ok_or_else(|| refused(404, format!("no {kind} {name} {version}")))?;
        let mut body = found;
        body["lifecycle"] = json!(state);
        self.store.put_doc("definition", &id, &body).map_err(|e| refused(500, e.to_string()))?;
        self.notify();
        Ok(json!({"kind": kind, "name": name, "version": version, "lifecycle": state}))
    }

    // ---- sessions ------------------------------------------------------------------------
    pub fn hello(&self, d: &Value, principal: &str, allowed: Option<&[String]>) -> Result<Value, Refused> {
        let offered = strings(d.get("protocol"));
        if !offered.iter().any(|p| p == PROTOCOL) {
            return Err(refused(409, format!("no common protocol version: the worker speaks {offered:?}, the engine [\"{PROTOCOL}\"]")));
        }
        let id = token();
        let session = Session {
            id: id.clone(),
            worker_id: d.get("worker_id").and_then(Value::as_str).map(String::from).unwrap_or_else(|| short_id()[..8].to_string()),
            language: d.get("language").and_then(Value::as_str).unwrap_or("").into(),
            sdk: format!("{} {}", d.get("sdk").and_then(Value::as_str).unwrap_or(""), d.get("sdk_version").and_then(Value::as_str).unwrap_or("")).trim().into(),
            principal: principal.into(),
            agents: HashSet::new(),
            effects: HashSet::new(),
            connectivity: d.get("connectivity").filter(|c| !c.is_null()).cloned(),
            beat: Instant::now(),
            since: now(),
            held: HashSet::new(),
            polls: HashMap::new(),
        };
        let serves_effects = d.get("effects").and_then(Value::as_array).is_some_and(|e| !e.is_empty());
        if serves_effects && session.connectivity.is_none() {
            return Err(refused(400, "a worker that serves effects declares its connectivity (http url or ipc path)"));
        }
        self.hub.lock().unwrap().sessions.insert(id.clone(), session);
        let (accepted, refusals) = self.add_definitions(&id, d, allowed);
        self.notify();
        Ok(json!({"session_id": id, "protocol": PROTOCOL, "heartbeat": self.cfg.heartbeat,
                  "accepted": accepted, "refused": refusals,
                  "invocation_key": if serves_effects { json!(String::from_utf8_lossy(&self.invocation_key)) } else { Value::Null }}))
    }

    /// Register the agents and effects a session offers; returns (accepted, refused).
    pub fn add_definitions(&self, session: &str, d: &Value, allowed: Option<&[String]>) -> (Vec<Value>, Vec<Value>) {
        let mut accepted = vec![];
        let mut refusals = vec![];
        for (kind, list) in [("agent", "agents"), ("effect", "effects")] {
            for def in d.get(list).and_then(Value::as_array).cloned().unwrap_or_default() {
                let name = def.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                let version = def.get("version").and_then(Value::as_str).unwrap_or("").to_string();
                if let Some(allowed) = allowed {
                    if !allowed.iter().any(|p| crate::identity::matches(p, &name)) {
                        refusals.push(json!({"kind": kind, "name": name, "version": version, "why": "this worker token may not register it"}));
                        continue;
                    }
                }
                match self.define(kind, &def) {
                    Err(why) => refusals.push(json!({"kind": kind, "name": name, "version": version, "why": why})),
                    Ok(()) => {
                        let mut hub = self.hub.lock().unwrap();
                        if let Some(s) = hub.sessions.get_mut(session) {
                            if kind == "agent" {
                                s.agents.insert((name.clone(), version.clone()));
                            } else {
                                s.effects.insert((name.clone(), version.clone()));
                            }
                        }
                        accepted.push(json!({"kind": kind, "name": name, "version": version}));
                    }
                }
            }
        }
        (accepted, refusals)
    }

    pub fn withdraw(&self, session: &str, items: &[Value]) {
        let mut hub = self.hub.lock().unwrap();
        if let Some(s) = hub.sessions.get_mut(session) {
            for w in items {
                let key = (w["name"].as_str().unwrap_or("").to_string(), w["version"].as_str().unwrap_or("").to_string());
                if w["kind"] == "agent" {
                    s.agents.remove(&key);
                } else {
                    s.effects.remove(&key);
                }
            }
        }
    }

    pub fn session_exists(&self, session: &str) -> bool {
        self.hub.lock().unwrap().sessions.contains_key(session)
    }

    pub fn beat(&self, session: &str) -> Result<Value, Refused> {
        let mut hub = self.hub.lock().unwrap();
        let s = hub.sessions.get_mut(session).ok_or_else(|| refused(404, "no such session (expired or closed): open a new one"))?;
        s.beat = Instant::now();
        Ok(json!({"ok": true}))
    }

    pub fn close_session(&self, session: &str) {
        let held: Vec<String> = {
            let mut hub = self.hub.lock().unwrap();
            hub.sessions.remove(session).map(|s| s.held.into_iter().collect()).unwrap_or_default()
        };
        for attempt in held {
            self.abandon(&attempt);
        }
        self.worker_lost(session);
        self.notify();
    }

    pub fn workers(&self) -> Value {
        let hub = self.hub.lock().unwrap();
        let mut rows: Vec<Value> = hub.sessions.values().map(Session::row).collect();
        rows.sort_by(|a, b| a["worker_id"].as_str().cmp(&b["worker_id"].as_str()));
        json!(rows)
    }

    pub fn disconnect_worker(&self, id: &str) -> Result<(), Refused> {
        let sessions: Vec<String> = self.hub.lock().unwrap().sessions.values().filter(|s| s.id == id || s.worker_id == id).map(|s| s.id.clone()).collect();
        if sessions.is_empty() {
            return Err(refused(404, format!("no worker {id}")));
        }
        for s in sessions {
            self.close_session(&s);
        }
        Ok(())
    }

    /// Whether a live session serves this agent version.
    pub fn agent_live(&self, name: &str, version: &str) -> bool {
        let key = (name.to_string(), version.to_string());
        self.hub.lock().unwrap().sessions.values().any(|s| s.agents.contains(&key))
    }

    /// Live sessions serving this effect version: (session id, connectivity).
    pub fn effect_sessions(&self, name: &str, version: &str) -> Vec<(String, Value)> {
        let key = (name.to_string(), version.to_string());
        let hub = self.hub.lock().unwrap();
        let mut found: Vec<(String, Value)> = hub
            .sessions
            .values()
            .filter(|s| s.effects.contains(&key))
            .map(|s| (s.id.clone(), s.connectivity.clone().unwrap_or(Value::Null)))
            .collect();
        found.sort_by(|a, b| a.0.cmp(&b.0));
        found
    }

    pub async fn expire_loop(self: Arc<Self>) {
        loop {
            tokio::time::sleep(Duration::from_secs_f64((self.cfg.heartbeat / 2.0).max(0.05))).await;
            let mut lost: Vec<String> = vec![];
            let mut gone: Vec<String> = vec![];
            let mut ended = false;
            {
                let mut hub = self.hub.lock().unwrap();
                let limit = Duration::from_secs_f64(self.cfg.heartbeat * 3.0);
                let dead: Vec<String> = hub.sessions.values().filter(|s| s.beat.elapsed() > limit).map(|s| s.id.clone()).collect();
                for id in dead {
                    if let Some(s) = hub.sessions.remove(&id) {
                        lost.extend(s.held);
                        gone.push(id);
                        ended = true;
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
            for session in gone {
                self.worker_lost(&session);
            }
            if ended {
                self.notify();
            }
            self.expire_invocations();
        }
    }

    // ---- resolution ----------------------------------------------------------------------
    /// The newest active (or deprecated) version of an effect that satisfies `range` and has a
    /// live implementation.
    fn best_effect(&self, name: &str, range: &str) -> Result<Value, String> {
        let all = self.versions_of("effect", name);
        if all.is_empty() {
            return Err(format!("no effect {name} is registered"));
        }
        let mut in_range = false;
        let mut open = false;
        for d in &all {
            let version = d["version"].as_str().unwrap_or("0");
            if !versions::matches(version, range).unwrap_or(false) {
                continue;
            }
            in_range = true;
            if !matches!(d["lifecycle"].as_str(), Some("active" | "deprecated") | None) {
                continue;
            }
            open = true;
            if !self.effect_sessions(name, version).is_empty() {
                return Ok(d.clone());
            }
        }
        Err(if !in_range {
            format!("no version of {name} matches {range:?}")
        } else if !open {
            format!("every version of {name} in {range:?} is draining or retired")
        } else {
            format!("no live worker serves {name} in {range:?}")
        })
    }

    fn pin_of(d: &Value) -> Value {
        json!({"version": d["version"], "digest": d["digest"],
               "policy": d.get("policy").cloned().unwrap_or(json!({"kind": "non_repeatable"})),
               "workspace": d.get("workspace").cloned().unwrap_or(json!("none")),
               "stream": d.get("stream").cloned().unwrap_or(json!(false))})
    }

    /// Resolve an agent's requirements (protocol §5): `inherited` pins come first (a child uses
    /// its run's versions), then the registry; `allow` adds effects by name (newest live).
    pub fn resolve_requirements(&self, t: &AgentType, inherited: &Map<String, Value>, allow: &[String]) -> (Map<String, Value>, Vec<Resolved>) {
        let mut pins = Map::new();
        let mut report = vec![];
        let entries: Vec<(String, String, bool)> = t
            .requires
            .iter()
            .map(|(k, v)| (k.clone(), v.as_str().unwrap_or("*").to_string(), true))
            .chain(t.optional.iter().map(|(k, v)| (k.clone(), v.as_str().unwrap_or("*").to_string(), false)))
            .chain(allow.iter().filter(|a| !t.requires.contains_key(*a) && !t.optional.contains_key(*a)).map(|a| (a.clone(), "*".to_string(), false)))
            .collect();
        for (effect, range, required) in entries {
            if let Some(pin) = inherited.get(&effect) {
                let version = pin["version"].as_str().unwrap_or("0");
                if versions::matches(version, &range).unwrap_or(false) {
                    pins.insert(effect.clone(), pin.clone());
                    report.push(Resolved { effect, range, required, version: Some(version.into()), reason: None });
                    continue;
                }
            }
            match self.best_effect(&effect, &range) {
                Ok(d) => {
                    pins.insert(effect.clone(), Self::pin_of(&d));
                    report.push(Resolved { version: d["version"].as_str().map(String::from), effect, range, required, reason: None });
                }
                Err(why) => report.push(Resolved { effect, range, required, version: None, reason: Some(why) }),
            }
        }
        (pins, report)
    }

    /// The agent version a new run uses: the given one, or the newest open one with a live worker
    /// (else the newest open one).
    pub fn pick_agent(&self, name: &str, version: Option<&str>) -> Result<AgentType, Refused> {
        let all = self.versions_of("agent", name);
        if all.is_empty() {
            return Err(refused(404, format!("no agent {name} is registered")));
        }
        let open: Vec<&Value> = all
            .iter()
            .filter(|d| version.is_none_or(|v| versions::matches(d["version"].as_str().unwrap_or(""), v).unwrap_or(false)))
            .collect();
        if open.is_empty() {
            return Err(refused(404, format!("no version of {name} matches {version:?}")));
        }
        let usable: Vec<&&Value> = open.iter().filter(|d| matches!(d["lifecycle"].as_str(), Some("active" | "deprecated") | None)).collect();
        let Some(first) = usable.first() else {
            return Err(refused(400, format!("{name} takes no new runs: every matching version is draining or retired")));
        };
        let chosen = usable.iter().find(|d| self.agent_live(name, d["version"].as_str().unwrap_or(""))).unwrap_or(first);
        AgentType::from_definition(chosen).map_err(|e| refused(500, e))
    }

    /// `check`: would this agent run now, and why not (protocol §5).
    pub fn check(&self, body: &Value) -> Value {
        if let Some(agent) = body.get("agent").and_then(Value::as_str) {
            let allow = strings(body.get("allow"));
            return match self.pick_agent(agent, body.get("version").and_then(Value::as_str)) {
                Err(e) => json!({"runnable": false, "agent": agent, "problems": [e.message], "requirements": []}),
                Ok(t) => {
                    let (_, report) = self.resolve_requirements(&t, &Map::new(), &allow);
                    let mut problems: Vec<String> = report.iter().filter(|r| r.required && r.reason.is_some()).map(|r| format!("{}: {}", r.effect, r.reason.clone().unwrap_or_default())).collect();
                    let live = self.agent_live(&t.name, &t.version);
                    if !live {
                        problems.push(format!("no live worker serves {} {}", t.name, t.version));
                    }
                    let lifecycle = self.lifecycle_of("agent", &t.name, &t.version);
                    json!({"runnable": problems.is_empty(), "agent": t.name, "version": t.version, "lifecycle": lifecycle,
                           "live": live, "problems": problems,
                           "requirements": report.iter().map(Resolved::row).collect::<Vec<_>>()})
                }
            };
        }
        // a manifest: {agents: {name: range}, effects: {name: range}}
        let mut entries = vec![];
        for (kind, key) in [("agent", "agents"), ("effect", "effects")] {
            let wanted: BTreeMap<String, Value> = body.get(key).and_then(Value::as_object).map(|m| m.clone().into_iter().collect()).unwrap_or_default();
            for (name, range) in wanted {
                let range = range.as_str().unwrap_or("*").to_string();
                let mut problems = vec![];
                let all = self.versions_of(kind, &name);
                let matching: Vec<&Value> = all.iter().filter(|d| versions::matches(d["version"].as_str().unwrap_or(""), &range).unwrap_or(false)).collect();
                let version = matching.first().and_then(|d| d["version"].as_str()).map(String::from);
                if all.is_empty() {
                    problems.push(json!({"kind": "missing", "severity": "error", "detail": format!("no {kind} {name} is registered")}));
                } else if matching.is_empty() {
                    problems.push(json!({"kind": "version", "severity": "error", "detail": format!("no version of {name} matches {range:?}")}));
                } else {
                    let v = version.clone().unwrap_or_default();
                    match self.lifecycle_of(kind, &name, &v).as_str() {
                        "deprecated" => problems.push(json!({"kind": "lifecycle", "severity": "warning", "detail": format!("{v} is deprecated")})),
                        s @ ("draining" | "retired") => problems.push(json!({"kind": "lifecycle", "severity": "error", "detail": format!("{v} is {s}")})),
                        _ => {}
                    }
                    let live = if kind == "agent" { self.agent_live(&name, &v) } else { !self.effect_sessions(&name, &v).is_empty() };
                    if !live {
                        problems.push(json!({"kind": "unrunnable", "severity": "error", "detail": "no live worker serves it"}));
                    }
                }
                entries.push(json!({"kind": kind, "name": name, "want": range, "version": version, "problems": problems}));
            }
        }
        let ok = !entries.iter().any(|e| e["problems"].as_array().is_some_and(|p| p.iter().any(|p| p["severity"] == "error")));
        json!({"ok": ok, "entries": entries})
    }

    pub fn agents_view(&self) -> Value {
        let mut rows = vec![];
        for d in self.definitions("agent") {
            let name = d["name"].as_str().unwrap_or("").to_string();
            let version = d["version"].as_str().unwrap_or("").to_string();
            let mut row = d.clone();
            row["live"] = json!(self.agent_live(&name, &version));
            if let Ok(t) = AgentType::from_definition(&d) {
                let (_, report) = self.resolve_requirements(&t, &Map::new(), &[]);
                row["requirements"] = json!(report.iter().map(Resolved::row).collect::<Vec<_>>());
                row["runnable"] = json!(row["live"].as_bool().unwrap_or(false) && report.iter().all(|r| !r.required || r.reason.is_none()));
            }
            rows.push(row);
        }
        json!(rows)
    }

    pub fn effects_view(&self) -> Value {
        json!(self
            .definitions("effect")
            .into_iter()
            .map(|d| {
                let name = d["name"].as_str().unwrap_or("").to_string();
                let version = d["version"].as_str().unwrap_or("").to_string();
                let mut row = d.clone();
                let sessions = self.effect_sessions(&name, &version);
                row["live"] = json!(!sessions.is_empty());
                row["implementations"] = json!(sessions.len());
                row
            })
            .collect::<Vec<_>>())
    }
}
