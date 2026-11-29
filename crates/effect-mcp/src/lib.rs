//! MCP servers over streamable HTTP as tool providers, with the rules of the Python
//! `MCPProvider`: tools become `<name>.<tool>`; a policy is proposed from the tool's annotations
//! only for a `trusted` server (read-only hint: read_only, idempotent hint: idempotent; a server
//! that declares `io.entelia/deduplicates`: deduplicated), otherwise `non_repeatable` until the
//! operator sets one. Every attempt of a call carries its idempotency key in the request's
//! `_meta` (`io.entelia/idempotencyKey`).
//!
//! Failures: a connection that cannot be opened is `unavailable` (nothing was sent); a tool's
//! error result is `failed`; a JSON-RPC error about the request itself is `invalid`, another
//! answered error `failed`; a connection that broke while the call was out is `transient` (it
//! may have run).

use entelia_effect::{Discovered, EffectFactory, EffectProvider, Outcome};
use serde_json::{json, Map, Value};
use std::sync::Mutex;
use std::time::Duration;

pub const KEY_META: &str = "io.entelia/idempotencyKey";
pub const DEDUP_META: &str = "io.entelia/deduplicates";
const PROTOCOL_VERSION: &str = "2025-06-18";
/// JSON-RPC errors that say the request itself was wrong (nothing was done).
const INVALID_CODES: [i64; 4] = [-32700, -32600, -32601, -32602];
const SETTINGS: [&str; 4] = ["url", "trusted", "timeout", "version"];

pub struct Mcp {
    url: String,
    trusted: bool,
    agent: ureq::Agent,
    session: Mutex<Option<String>>,
    next_id: Mutex<i64>,
}

enum Failure {
    /// The request never reached the server.
    NotSent(String),
    /// The connection broke with the request out.
    Broken(String),
    /// The server answered with a JSON-RPC error.
    Rpc(i64, String),
}

impl Mcp {
    fn id(&self) -> i64 {
        let mut n = self.next_id.lock().unwrap();
        *n += 1;
        *n
    }

    fn post(&self, body: &Value) -> Result<Option<Value>, Failure> {
        let mut request = self
            .agent
            .post(&self.url)
            .set("content-type", "application/json")
            .set("accept", "application/json, text/event-stream")
            .set("mcp-protocol-version", PROTOCOL_VERSION);
        if let Some(session) = self.session.lock().unwrap().clone() {
            request = request.set("mcp-session-id", &session);
        }
        let response = match request.send_string(&body.to_string()) {
            Ok(r) => r,
            Err(ureq::Error::Status(code, r)) => {
                let text = r.into_string().unwrap_or_default();
                if code == 404 {
                    *self.session.lock().unwrap() = None; // the session ended: open a new one
                }
                return Err(Failure::Rpc(-(code as i64), format!("HTTP {code}: {}", text.chars().take(300).collect::<String>())));
            }
            Err(ureq::Error::Transport(t)) => {
                let message = t.to_string();
                return Err(if matches!(t.kind(), ureq::ErrorKind::ConnectionFailed | ureq::ErrorKind::Dns) {
                    Failure::NotSent(message)
                } else {
                    Failure::Broken(message)
                });
            }
        };
        if let Some(session) = response.header("mcp-session-id") {
            *self.session.lock().unwrap() = Some(session.to_string());
        }
        if body.get("id").is_none() {
            return Ok(None); // a notification: 202, nothing to read
        }
        let event_stream = response.content_type() == "text/event-stream";
        let text = response.into_string().map_err(|e| Failure::Broken(e.to_string()))?;
        let id = body["id"].clone();
        let messages: Vec<Value> = if event_stream {
            text.lines().filter_map(|l| l.strip_prefix("data:")).filter_map(|d| serde_json::from_str(d.trim()).ok()).collect()
        } else {
            serde_json::from_str(&text).map(|v| vec![v]).map_err(|e| Failure::Broken(format!("not JSON: {e}")))?
        };
        let answer = messages.into_iter().find(|m| m.get("id") == Some(&id)).ok_or_else(|| Failure::Broken("no answer to the request".into()))?;
        if let Some(error) = answer.get("error") {
            return Err(Failure::Rpc(error["code"].as_i64().unwrap_or(0), error["message"].as_str().unwrap_or("").to_string()));
        }
        Ok(Some(answer.get("result").cloned().unwrap_or(Value::Null)))
    }

    /// A request on an initialized session (opened on first use and after the server ended it).
    fn call(&self, method: &str, params: Value) -> Result<Value, Failure> {
        if self.session.lock().unwrap().is_none() {
            self.initialize()?;
        }
        let id = self.id();
        let found = self.post(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        match found {
            Err(Failure::Rpc(-404, _)) => {
                self.initialize()?;
                let id = self.id();
                self.post(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params})).map(|v| v.unwrap_or(Value::Null))
            }
            other => other.map(|v| v.unwrap_or(Value::Null)),
        }
    }

    fn initialize(&self) -> Result<String, Failure> {
        *self.session.lock().unwrap() = None;
        let id = self.id();
        let result = self
            .post(&json!({"jsonrpc": "2.0", "id": id, "method": "initialize", "params": {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "entelia-engine", "version": env!("CARGO_PKG_VERSION")},
            }}))?
            .unwrap_or(Value::Null);
        self.post(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"}))?;
        Ok(result.pointer("/serverInfo/version").and_then(Value::as_str).unwrap_or("").to_string())
    }

    fn policy(&self, tool: &Value, declared: bool) -> Value {
        let annotations = tool.get("annotations");
        let hint = |name: &str| annotations.and_then(|a| a.get(name)).and_then(Value::as_bool).unwrap_or(false);
        let kind = if self.trusted && declared {
            "deduplicated"
        } else if !self.trusted || annotations.is_none() {
            "non_repeatable"
        } else if hint("readOnlyHint") {
            "read_only"
        } else if hint("idempotentHint") {
            "idempotent"
        } else {
            "non_repeatable"
        };
        json!({"kind": kind})
    }
}

fn wrapped(schema: &Value) -> bool {
    let properties = schema.get("properties").and_then(Value::as_object);
    properties.is_some_and(|p| p.len() == 1 && p.contains_key("result")) && schema.get("required") == Some(&json!(["result"]))
}

impl EffectProvider for Mcp {
    fn discover(&self) -> Result<(String, Vec<Discovered>), String> {
        let version = self.initialize().map_err(|f| describe(&f))?;
        let mut found = vec![];
        let mut cursor: Option<String> = None;
        loop {
            let params = cursor.as_ref().map(|c| json!({"cursor": c})).unwrap_or(json!({}));
            let page = self.call("tools/list", params).map_err(|f| describe(&f))?;
            for tool in page["tools"].as_array().cloned().unwrap_or_default() {
                let declared = tool.pointer(&format!("/_meta/{}", DEDUP_META.replace('/', "~1"))).and_then(Value::as_bool).unwrap_or(false);
                let mut output = tool.get("outputSchema").filter(|o| !o.is_null()).cloned();
                if output.as_ref().is_some_and(wrapped) {
                    output = output.map(|o| o["properties"]["result"].clone());
                }
                found.push(Discovered {
                    operation: tool["name"].as_str().unwrap_or("").to_string(),
                    description: tool["description"].as_str().unwrap_or("").to_string(),
                    input_schema: tool.get("inputSchema").filter(|i| !i.is_null()).cloned().unwrap_or(json!({"type": "object"})),
                    output_schema: output,
                    policy: self.policy(&tool, declared),
                    deduplicates: declared,
                });
            }
            cursor = page["nextCursor"].as_str().map(String::from);
            if cursor.is_none() {
                return Ok((version, found));
            }
        }
    }

    fn invoke(&self, operation: &str, arguments: &Value, key: Option<&str>, _workspace: Option<&str>) -> Outcome {
        let mut params = json!({"name": operation, "arguments": arguments});
        if let Some(key) = key {
            params["_meta"] = json!({KEY_META: key});
        }
        match self.call("tools/call", params) {
            Ok(result) => {
                if result["isError"].as_bool().unwrap_or(false) {
                    let text: Vec<&str> = result["content"].as_array().map(|c| c.iter().filter_map(|x| x["text"].as_str()).collect()).unwrap_or_default();
                    let message = text.join(" ");
                    return Outcome::Failed { class: "failed".into(), message: if message.is_empty() { "the tool reported an error".into() } else { message.chars().take(500).collect() } };
                }
                if let Some(structured) = result.get("structuredContent").filter(|s| !s.is_null()) {
                    if let Some(obj) = structured.as_object() {
                        if obj.len() == 1 && obj.contains_key("result") {
                            return Outcome::Completed(obj["result"].clone());
                        }
                    }
                    return Outcome::Completed(structured.clone());
                }
                let texts: Vec<Value> = result["content"].as_array().map(|c| c.iter().map(|x| x.get("text").cloned().unwrap_or(Value::Null)).collect()).unwrap_or_default();
                Outcome::Completed(if texts.len() == 1 { texts[0].clone() } else { Value::Array(texts) })
            }
            Err(Failure::NotSent(m)) => Outcome::Failed { class: "unavailable".into(), message: m },
            Err(Failure::Broken(m)) => Outcome::Failed { class: "transient".into(), message: m },
            Err(Failure::Rpc(code, m)) if INVALID_CODES.contains(&code) => Outcome::Failed { class: "invalid".into(), message: m },
            Err(Failure::Rpc(_, m)) => Outcome::Failed { class: "failed".into(), message: m },
        }
    }
}

fn describe(failure: &Failure) -> String {
    match failure {
        Failure::NotSent(m) | Failure::Broken(m) => m.clone(),
        Failure::Rpc(code, m) => format!("{m} ({code})"),
    }
}

/// `{name, url, trusted?, timeout?, version?}` (streamable HTTP; `version` is checked by the
/// engine against what the server says).
pub fn factory(_name: &str, settings: &Map<String, Value>) -> Result<Box<dyn EffectProvider>, String> {
    if let Some(unknown) = settings.keys().find(|k| !SETTINGS.contains(&k.as_str())) {
        return Err(format!("this MCP provider does not take {unknown:?} (it takes {SETTINGS:?})"));
    }
    let url = settings.get("url").and_then(Value::as_str).ok_or("an MCP server needs a `url` (streamable HTTP)")?;
    let timeout = settings.get("timeout").and_then(Value::as_f64).unwrap_or(30.0);
    Ok(Box::new(Mcp {
        url: url.to_string(),
        trusted: settings.get("trusted").and_then(Value::as_bool).unwrap_or(false),
        agent: ureq::AgentBuilder::new().timeout(Duration::from_secs_f64(timeout)).build(),
        session: Mutex::new(None),
        next_id: Mutex::new(0),
    }))
}

/// The factory under the type the engine registers.
pub const FACTORY: EffectFactory = factory;
