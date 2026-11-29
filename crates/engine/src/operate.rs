//! Operating the engine: maintenance mode, metrics, history and events, capabilities, and the
//! attached Runtime Manager (protocol §13).

use crate::core::*;
use entelia_kernel::view;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::time::Instant;

pub const MAINTENANCE: &str = "maintenance";
/// A Runtime Manager that has not attached again for this long is gone.
const RUNTIME_TTL: f64 = 30.0;

impl Engine {
    pub fn maintenance(&self) -> bool {
        self.store.setting(MAINTENANCE).ok().flatten().and_then(|v| v.as_bool()).unwrap_or(false)
    }

    pub fn set_maintenance(&self, on: bool) -> Result<bool, Refused> {
        self.store.set_setting(MAINTENANCE, &json!(on)).map_err(|e| refused(500, e.to_string()))?;
        self.notify();
        Ok(self.maintenance())
    }

    pub fn history(&self, agent_id: &str) -> Result<Value, Refused> {
        self.store.load(agent_id).map_err(|_| refused(404, "no such agent"))?;
        self.store.history(agent_id).map(Value::from).map_err(|e| refused(500, e.to_string()))
    }

    pub fn run_history(&self, run: &str) -> Result<Value, Refused> {
        let tree = self.store.tree(run).map_err(|e| refused(500, e.to_string()))?;
        if tree.is_empty() {
            return Err(refused(404, format!("no run {run}")));
        }
        let mut out = vec![];
        for r in tree {
            for mut entry in self.store.history(&r.id).unwrap_or_default() {
                entry["agent"] = json!(r.id);
                if let Some(m) = entry.as_object_mut() {
                    m.remove("record");
                }
                out.push(entry);
            }
        }
        Ok(json!(out))
    }

    pub fn events(&self, root: &str, since: i64) -> Result<Vec<Value>, Refused> {
        self.store.read_events(root, since).map_err(|e| refused(500, e.to_string()))
    }

    pub fn metrics(&self) -> Value {
        let mut views: BTreeMap<String, i64> = BTreeMap::new();
        let (mut runs, mut undelivered) = (0, 0);
        for root in self.store.roots().unwrap_or_default() {
            runs += 1;
            for record in self.store.tree(&root.id).unwrap_or_default() {
                let lease = self.store.lease(&record.id).ok().flatten();
                *views.entry(view(&record, lease.as_ref(), now())).or_default() += 1;
                undelivered += record.undelivered.len();
            }
        }
        let mut invocations: BTreeMap<String, i64> = BTreeMap::new();
        for inv in self.store.docs("invocation", "").unwrap_or_default() {
            *invocations.entry(inv["status"].as_str().unwrap_or("").to_string()).or_default() += 1;
        }
        let hub = self.hub.lock().unwrap();
        json!({"runs": runs, "agents": views, "invocations": invocations, "undelivered_messages": undelivered,
               "maintenance": self.maintenance(), "workers": hub.sessions.len(),
               "running_steps": self.running.lock().unwrap().len()})
    }

    pub fn attach_runtime(&self, body: &Value) -> Result<Value, Refused> {
        let url = body.get("url").and_then(Value::as_str).ok_or_else(|| refused(400, "'url' is the Runtime Manager's API"))?;
        *self.runtime.lock().unwrap() = Some(RuntimeLink { url: url.into(), since: Instant::now() });
        Ok(json!({"attached": true, "ttl": RUNTIME_TTL}))
    }

    pub fn runtime_url(&self) -> Option<String> {
        let link = self.runtime.lock().unwrap();
        link.as_ref().filter(|l| l.since.elapsed().as_secs_f64() < RUNTIME_TTL).map(|l| l.url.clone())
    }

    pub fn capabilities(&self) -> Value {
        let runtime = self.runtime_url();
        json!({"engine": "entelia-engine", "engine_version": env!("CARGO_PKG_VERSION"), "api_version": "v1",
               "protocol": [PROTOCOL], "store": self.store_kind,
               "workspace": {"provider": self.workspace_kind, "methods": self.files.methods()},
               "runtime": runtime,
               "capabilities": {"process_management": runtime.is_some(), "worker_registration": true,
                                "workspace_management": true, "tokens": true}})
    }
}

/// The metrics in Prometheus' text format.
pub fn prometheus(found: &Value) -> String {
    let mut lines = vec!["# TYPE entelia_runs gauge".to_string(), format!("entelia_runs {}", found["runs"]), "# TYPE entelia_agents gauge".into()];
    for (v, n) in found["agents"].as_object().cloned().unwrap_or_default() {
        lines.push(format!("entelia_agents{{view=\"{v}\"}} {n}"));
    }
    lines.push("# TYPE entelia_invocations gauge".into());
    for (s, n) in found["invocations"].as_object().cloned().unwrap_or_default() {
        lines.push(format!("entelia_invocations{{status=\"{s}\"}} {n}"));
    }
    lines.extend([
        "# TYPE entelia_workers gauge".into(),
        format!("entelia_workers {}", found["workers"]),
        "# TYPE entelia_running_steps gauge".into(),
        format!("entelia_running_steps {}", found["running_steps"]),
        "# TYPE entelia_maintenance gauge".into(),
        format!("entelia_maintenance {}", found["maintenance"].as_bool().unwrap_or(false) as i32),
    ]);
    lines.join("\n") + "\n"
}
