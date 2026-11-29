//! MCP servers registered through the API (`POST /v1/mcp`), as the Python engine registers them
//! (`entelia/runtime/servers.py`): the engine opens the server through a provider kind the
//! distribution offers (it names none), lists its tools as `<name>.<tool>` with the operator's
//! policies, keeps the registration in the store (`registry.mcp`) and opens it again at start.
//! Agents bind the tools like any other; the engine executes them under their policy.

use crate::engine::{policy_of, refused, Engine, Refused, ToolDef};
use entelia_effect::{EffectFactory, EffectProvider, Outcome};
use entelia_store::pyjson::digest_of;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};

pub const SETTING: &str = "registry.mcp";
/// Registration fields kept with it (the same as the Python engine keeps).
const FIELDS: [&str; 7] = ["url", "version", "trusted", "session_header", "policies", "workspace", "timeout"];
/// The provider kind a registration through `/v1/mcp` uses.
const KIND: &str = "mcp";

pub type Factories = BTreeMap<String, EffectFactory>;

struct Entry {
    config: Map<String, Value>,
    version: Option<String>,
    digest: Option<String>,
    tools: Vec<Value>,
    error: Option<String>,
    provider: Option<Arc<dyn EffectProvider>>,
}

pub struct Servers {
    factories: Factories,
    entries: Mutex<BTreeMap<String, Entry>>,
}

/// `name` matches `pattern` (`*` stands for any run of characters), as `fnmatch` does for the
/// Python engine's tool declarations.
pub fn matches(pattern: &str, name: &str) -> bool {
    if !pattern.contains('*') {
        return pattern == name;
    }
    let parts: Vec<&str> = pattern.split('*').collect();
    let mut rest = name;
    for (i, part) in parts.iter().enumerate() {
        if i == 0 {
            let Some(after) = rest.strip_prefix(part) else { return false };
            rest = after;
        } else if i == parts.len() - 1 {
            return rest.ends_with(part);
        } else {
            let Some(at) = rest.find(part) else { return false };
            rest = &rest[at + part.len()..];
        }
    }
    rest.is_empty()
}

/// An execution's outcome as the journal records a worker's report.
pub fn report(outcome: Outcome) -> Value {
    match outcome {
        Outcome::Completed(result) => json!({"outcome": "completed", "result": result}),
        Outcome::Failed { class, message } => json!({"outcome": "failed", "error": {"class": class, "message": message}}),
        Outcome::Unknown(message) => json!({"outcome": "unknown", "error": {"class": "indeterminate", "message": message}}),
    }
}

impl Servers {
    pub fn new(factories: Factories) -> Servers {
        Servers { factories, entries: Mutex::new(BTreeMap::new()) }
    }

    pub fn provider(&self, name: &str) -> Option<Arc<dyn EffectProvider>> {
        self.entries.lock().unwrap().get(name).and_then(|e| e.provider.clone())
    }

    pub fn listing(&self) -> Value {
        let entries = self.entries.lock().unwrap();
        json!(entries
            .iter()
            .map(|(name, e)| json!({
                "name": name, "url": e.config.get("url"), "version": e.version, "digest": e.digest,
                "tools": e.tools, "reachable": e.provider.is_some(), "error": e.error,
                "workspace": e.config.get("workspace").cloned().unwrap_or(json!({"required": false})),
            }))
            .collect::<Vec<_>>())
    }

    /// Reachable servers and their versions (for `check`).
    pub fn versions(&self) -> BTreeMap<String, String> {
        let entries = self.entries.lock().unwrap();
        entries.iter().filter(|(_, e)| e.provider.is_some()).map(|(n, e)| (n.clone(), e.version.clone().unwrap_or_default())).collect()
    }
}

impl Engine {
    pub async fn register_mcp(self: &Arc<Self>, body: &Value) -> Result<Value, Refused> {
        let name = body.get("name").and_then(Value::as_str).unwrap_or("").to_string();
        if name.is_empty() || name.contains('.') || name.contains('/') || name == "worker" {
            return Err(refused(400, "an MCP server needs a `name` without '.' or '/'"));
        }
        if body.get("url").and_then(Value::as_str).unwrap_or("").is_empty() {
            return Err(refused(400, "an MCP server needs a `url` (streamable HTTP)"));
        }
        let config: Map<String, Value> = FIELDS.iter().filter_map(|k| body.get(*k).filter(|v| !v.is_null()).map(|v| (k.to_string(), v.clone()))).collect();
        let listed = self.open_server(&name, config.clone(), true).await?;
        let mut saved = match self.store.setting(SETTING).ok().flatten() {
            Some(Value::Object(m)) => m,
            _ => Map::new(),
        };
        saved.insert(name, Value::Object(config));
        self.store.set_setting(SETTING, &Value::Object(saved)).map_err(|e| refused(500, e.to_string()))?;
        self.notify();
        Ok(listed)
    }

    /// Open every registered server again (an unreachable one is a warning, its tools absent).
    pub async fn restore_servers(self: &Arc<Self>) {
        let Some(Value::Object(saved)) = self.store.setting(SETTING).ok().flatten() else { return };
        for (name, config) in saved {
            let config = config.as_object().cloned().unwrap_or_default();
            if let Err(e) = self.open_server(&name, config.clone(), false).await {
                eprintln!("MCP server {name}: {}", e.message);
                self.servers.entries.lock().unwrap().insert(name, Entry {
                    version: config.get("version").and_then(Value::as_str).map(String::from),
                    config,
                    digest: None,
                    tools: vec![],
                    error: Some(e.message),
                    provider: None,
                });
            }
        }
    }

    async fn open_server(self: &Arc<Self>, name: &str, config: Map<String, Value>, check_digest: bool) -> Result<Value, Refused> {
        let Some(factory) = self.servers.factories.get(KIND).copied() else {
            return Err(refused(501, "this engine has no MCP support (build it with the effect-mcp feature)"));
        };
        let settings: Map<String, Value> = config.iter().filter(|(k, _)| ["url", "trusted", "timeout", "session_header"].contains(&k.as_str())).map(|(k, v)| (k.clone(), v.clone())).collect();
        let provider: Arc<dyn EffectProvider> = Arc::from(factory(name, &settings).map_err(|e| refused(400, e))?);
        let probe = provider.clone();
        let (version, found) = tokio::task::spawn_blocking(move || probe.discover())
            .await
            .map_err(|e| refused(502, e.to_string()))?
            .map_err(|e| refused(502, format!("cannot reach {}: {e}", config.get("url").and_then(Value::as_str).unwrap_or(""))))?;
        let version = if version.is_empty() { config.get("version").and_then(Value::as_str).unwrap_or("").to_string() } else { version };
        if let Some(wanted) = config.get("version").and_then(Value::as_str) {
            if !version.is_empty() && wanted != version {
                return Err(refused(409, format!("the server says version {version}, not {wanted}")));
            }
        }
        let policies = config.get("policies").and_then(Value::as_object).cloned().unwrap_or_default();
        let tools: Vec<ToolDef> = found
            .into_iter()
            .map(|d| {
                let mut policy = d.policy.clone();
                match policies.get(&d.operation) {
                    Some(Value::String(kind)) => policy["kind"] = json!(kind),
                    Some(Value::Object(given)) => {
                        for (k, v) in given {
                            policy[k] = v.clone();
                        }
                    }
                    _ => {}
                }
                ToolDef {
                    name: format!("{name}.{}", d.operation),
                    provider: name.to_string(),
                    operation: d.operation,
                    input_schema: d.input_schema,
                    output_schema: d.output_schema,
                    policy: policy_of(Some(&policy)),
                    version: version.clone(),
                }
            })
            .collect();
        let mut marks: Vec<String> = tools.iter().map(|t| format!("{}{}", t.binding()["schema_digest"].as_str().unwrap_or(""), t.name)).collect();
        marks.sort();
        let digest = digest_of(&json!(marks));
        {
            let entries = self.servers.entries.lock().unwrap();
            if let Some(before) = entries.get(name) {
                if check_digest && before.version.as_deref() == Some(version.as_str()) && before.digest.as_ref().is_some_and(|d| d != &digest) {
                    return Err(refused(409, format!("{name} {version} is registered with another tool list: give it a new version")));
                }
            }
        }
        let listed: Vec<Value> = tools.iter().map(|t| json!({"name": t.name, "policy": t.kind()})).collect();
        {
            let mut hub = self.hub.lock().unwrap();
            hub.tools.retain(|_, t| t.provider != name);
            for tool in tools {
                hub.tools.insert(tool.name.clone(), tool);
            }
        }
        let entry = Entry { config, version: Some(version), digest: Some(digest), tools: listed, error: None, provider: Some(provider) };
        let mut entries = self.servers.entries.lock().unwrap();
        entries.insert(name.to_string(), entry);
        let e = &entries[name];
        Ok(json!({
            "name": name, "url": e.config.get("url"), "version": e.version, "digest": e.digest,
            "tools": e.tools, "reachable": true, "error": null,
            "workspace": e.config.get("workspace").cloned().unwrap_or(json!({"required": false})),
        }))
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn patterns_match_as_fnmatch_does() {
        assert!(super::matches("calc.*", "calc.add"));
        assert!(super::matches("*", "anything"));
        assert!(super::matches("a*c", "abbc"));
        assert!(!super::matches("calc.*", "calcx"));
        assert!(super::matches("survey.measure", "survey.measure"));
        assert!(!super::matches("survey.measure", "survey.measured"));
    }
}
