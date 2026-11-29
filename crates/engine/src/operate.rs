//! The client API beyond starting runs, as the Python engine serves it (`entelia/server/app.py`,
//! `entelia/runtime/operate.py`): history, repin, files, calls and attempts, faults, metrics,
//! maintenance, budgets, settling calls of unknown outcome, and the registry views. Everything
//! is read from (and written to) the shared store, so either engine answers the same.

use crate::engine::{now, refused, Engine, Refused};
use entelia_kernel::view;
use entelia_store::root_of;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

pub const MAINTENANCE: &str = "maintenance";

fn budget_name(root: &str) -> String {
    format!("budget/{root}")
}

impl Engine {
    pub fn history(&self, agent_id: &str) -> Result<Value, Refused> {
        self.store.load(agent_id).map_err(|_| refused(404, "no such agent"))?;
        self.store.history(agent_id).map(Value::from).map_err(|e| refused(500, e.to_string()))
    }

    pub fn events(&self, root: &str, since: i64) -> Result<Vec<Value>, Refused> {
        self.store.read_events(root, since).map_err(|e| refused(500, e.to_string()))
    }

    /// Accept the current definition and tools for an instance whose pins changed (then CONT).
    pub fn repin(&self, agent_id: &str) -> Result<Value, Refused> {
        let record = self.store.load(agent_id).map_err(|_| refused(404, format!("no agent {agent_id}")))?;
        if record.ended() {
            return Err(refused(409, format!("{agent_id} has ended ({})", record.status)));
        }
        let name = record.definition.get("name").and_then(Value::as_str).unwrap_or(&record.agent).to_string();
        let t = self.agent_type_named(&name).ok_or_else(|| refused(404, format!("no agent type {name} is registered")))?;
        let fresh = self.new_record(&t, agent_id, None, None, Map::new());
        let pins = json!({"definition": fresh.definition, "bindings": fresh.bindings});
        let mut message = pins.clone();
        message["kind"] = json!("repin");
        let id = format!("repin/{}", uuid::Uuid::new_v4().simple());
        self.store.append_inbox(agent_id, &id, &message, None).map_err(|e| refused(409, e.to_string()))?;
        self.notify();
        Ok(pins)
    }

    pub fn root_files(&self, root: &str, prefix: &str) -> Result<Value, Refused> {
        self.store.load(root).map_err(|_| refused(404, "no such root"))?;
        if prefix.split('/').any(|p| p == "..") {
            return Err(refused(403, format!("{prefix:?} leaves the workspace")));
        }
        Ok(json!(self.files.list(&self.workspace_for(root), prefix)))
    }

    pub fn root_file(&self, root: &str, path: &str) -> Result<Vec<u8>, Refused> {
        self.store.load(root).map_err(|_| refused(404, "no such file"))?;
        let path = entelia_workspace::clean(path).map_err(|e| refused(403, e))?;
        self.files.get(&self.workspace_for(root), &path).map_err(|_| refused(404, "no such file"))
    }

    pub fn calls_of(&self, agent_id: &str) -> Result<Value, Refused> {
        self.store.calls(agent_id).map(Value::from).map_err(|e| refused(500, e.to_string()))
    }

    /// Attempts of the agent that did not commit (the events the engine wrote about them).
    pub fn attempts(&self, agent_id: &str) -> Result<Value, Refused> {
        let events = self.events(root_of(agent_id), 0)?;
        Ok(json!(events.into_iter().filter(|e| e["kind"] == "attempt" && e["agent"] == json!(agent_id)).collect::<Vec<_>>()))
    }

    pub fn faults(&self) -> Value {
        let mut found = vec![];
        for root in self.store.roots().unwrap_or_default() {
            for record in self.store.tree(&root.id).unwrap_or_default() {
                let Some(reason) = record.reason("fault") else { continue };
                let history = self.store.history(&record.id).unwrap_or_default();
                let failing = history.iter().rev().find(|h| h["kind"] == "fault");
                found.push(json!({
                    "agent": record.id, "root": root.id,
                    "state": reason.get("state").cloned().unwrap_or(json!(record.state)),
                    "step": record.step,
                    "error": reason.get("error").filter(|e| !e.is_null()).cloned().unwrap_or(json!(record.error)),
                    "crossings": failing.and_then(|f| f.get("crossings")).cloned().unwrap_or(json!([])),
                    "revision": record.revision,
                }));
            }
        }
        json!(found)
    }

    pub fn maintenance(&self) -> bool {
        self.store.setting(MAINTENANCE).ok().flatten().and_then(|v| v.as_bool()).unwrap_or(false)
    }

    pub fn set_maintenance(&self, on: bool) -> Result<bool, Refused> {
        self.store.set_setting(MAINTENANCE, &json!(on)).map_err(|e| refused(500, e.to_string()))?;
        self.notify();
        Ok(self.maintenance())
    }

    pub fn metrics(&self) -> Value {
        let mut views: BTreeMap<String, i64> = BTreeMap::new();
        let (mut runs, mut indeterminate, mut undelivered) = (0, 0, 0);
        for root in self.store.roots().unwrap_or_default() {
            runs += 1;
            for record in self.store.tree(&root.id).unwrap_or_default() {
                let lease = self.store.lease(&record.id).ok().flatten();
                *views.entry(view(&record, lease.as_ref(), now())).or_default() += 1;
                undelivered += record.undelivered.len();
                indeterminate += self.store.calls(&record.id).unwrap_or_default().iter().filter(|c| c["status"] == "indeterminate").count();
            }
        }
        json!({
            "runs": runs, "agents": views, "indeterminate_calls": indeterminate,
            "undelivered_messages": undelivered, "maintenance": self.maintenance(),
            "process": {"running_steps": self.running_steps(), "executor_failures": 0, "effects": {}, "capacity": {}},
        })
    }

    pub fn budget(&self, root: &str) -> Value {
        self.store.setting(&budget_name(root)).ok().flatten().unwrap_or(Value::Null)
    }

    pub fn set_budget(&self, root: &str, limit: Option<&Value>) -> Result<Value, Refused> {
        self.store.load(root).map_err(|_| refused(404, "no such root"))?;
        let mut found = self.budget(root);
        if found.is_null() {
            found = json!({"spent": {}, "held": {}});
        }
        found["limit"] = limit.filter(|l| l.is_object()).cloned().unwrap_or(json!({}));
        self.store.set_setting(&budget_name(root), &found).map_err(|e| refused(500, e.to_string()))?;
        Ok(found)
    }

    /// Settle a call whose outcome is unknown, from what a person established.
    pub fn resolve_call(&self, key: &str, outcome: &str, result: Option<&Value>, by: &str) -> Result<Value, Refused> {
        let entry = self.store.call_get(key).ok().flatten().ok_or_else(|| refused(404, format!("no call {key}")))?;
        if entry["status"] != "indeterminate" {
            return Err(refused(409, format!("call {key} is {}, not indeterminate", entry["status"].as_str().unwrap_or(""))));
        }
        let agent = entry["agent"].as_str().unwrap_or("").to_string();
        if self.store.lease(&agent).ok().flatten().is_some_and(|l| l.valid(now())) {
            return Err(refused(409, format!("{agent} is running a step; resolve the call when it is not")));
        }
        let mut detail = Map::new();
        match outcome {
            "completed" => {
                detail.insert("result".into(), result.cloned().unwrap_or(Value::Null));
            }
            "failed" => {
                detail.insert("error".into(), json!(format!("resolved by {by}")));
            }
            "replay" => {
                detail.insert("generation".into(), json!(entry.get("generation").and_then(Value::as_i64).unwrap_or(0) + 1));
            }
            other => return Err(refused(400, format!("outcome must be completed, failed or replay, not {other:?}"))),
        }
        detail.insert("by".into(), json!(by));
        self.store.end_call(key, outcome, Some("indeterminate"), &detail).map_err(|e| refused(409, e.to_string()))
    }

    pub fn registry_agents(&self) -> Value {
        json!(self.agent_types().iter().map(|t| json!({
            "name": t.name, "version": t.version, "description": "", "entry": "remote",
            "code": t.digest, "input_schema": t.input, "tools": t.tools, "spawns": t.spawns,
            "reads": t.reads, "writes": t.writes, "extensions": {}, "meta": {"remote": true},
            "states": t.states, "start": t.start,
        })).collect::<Vec<_>>())
    }

    pub fn registry_tools(&self) -> Value {
        json!(self.tool_defs().iter().map(|t| json!({
            "name": t.name, "description": "", "provider": t.provider, "operation": t.operation,
            "version": t.version, "input_schema": t.input_schema, "output_schema": t.output_schema,
            "policy": t.policy, "execution": null, "binding": t.binding(),
        })).collect::<Vec<_>>())
    }

    pub fn registry_providers(&self) -> Value {
        let tools = self.tool_defs();
        let mut names: Vec<String> = tools.iter().map(|t| t.provider.clone()).collect();
        names.sort();
        names.dedup();
        let servers = self.servers.versions();
        json!(names.iter().map(|n| json!({
            "name": n, "kind": if n == "worker" { "WorkerProvider" } else { "MCPProvider" },
            "status": if n == "worker" || servers.contains_key(n) { "up" } else { "unreachable" },
            "concurrency": null,
            "tools": tools.iter().filter(|t| &t.provider == n).map(|t| t.name.clone()).collect::<Vec<_>>(),
        })).collect::<Vec<_>>())
    }
}

/// The metrics in Prometheus' text format (the Python engine's names).
pub fn prometheus(found: &Value) -> String {
    let mut lines = vec![
        "# TYPE entelia_runs gauge".to_string(),
        format!("entelia_runs {}", found["runs"]),
        "# TYPE entelia_agents gauge".into(),
    ];
    for (v, n) in found["agents"].as_object().cloned().unwrap_or_default() {
        lines.push(format!("entelia_agents{{view=\"{v}\"}} {n}"));
    }
    lines.extend([
        "# TYPE entelia_indeterminate_calls gauge".into(),
        format!("entelia_indeterminate_calls {}", found["indeterminate_calls"]),
        "# TYPE entelia_undelivered_messages gauge".into(),
        format!("entelia_undelivered_messages {}", found["undelivered_messages"]),
        "# TYPE entelia_maintenance gauge".into(),
        format!("entelia_maintenance {}", found["maintenance"].as_bool().unwrap_or(false) as i32),
        "# TYPE entelia_running_steps gauge".into(),
        format!("entelia_running_steps {}", found["process"]["running_steps"]),
        "# TYPE entelia_executor_failures counter".into(),
        format!("entelia_executor_failures {}", found["process"]["executor_failures"]),
    ]);
    lines.join("\n") + "\n"
}
