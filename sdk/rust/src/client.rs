//! The management API (`/api`) from Rust: publish definitions, start runs, watch them, answer
//! tasks, operate the engine.
//!
//! ```no_run
//! # async fn run() -> entelia_sdk::Result<()> {
//! use entelia_sdk::Client;
//! use serde_json::json;
//! use std::time::Duration;
//!
//! let client = Client::new("http://127.0.0.1:8080");
//! let started = client.start("research", json!({"queries": ["a", "b"]})).await?;
//! let row = client.wait(started["run"].as_str().unwrap_or(""), Duration::from_secs(300)).await?; // until it ends or needs someone
//! println!("{} {}", row["status"], row["result"]);
//! # Ok(())
//! # }
//! ```
//!
//! Run statuses: `running`, `stopped`, `attention` (a fault, an unknown invocation or an open
//! task), and the ends `done`, `failed`, `ended` (terminated).

use crate::protocol::{operation, uri_encode};
use crate::Result;
use serde_json::{json, Value};
use std::time::{Duration, Instant};

/// Statuses a run does not leave.
pub const ENDED: [&str; 3] = ["done", "failed", "ended"];

/// The engine answered with an error.
#[derive(Debug, Clone, PartialEq)]
pub struct ApiError {
    pub status: u16,
    pub code: String,
    pub message: String,
    pub details: Value,
}

impl std::fmt::Display for ApiError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} {}: {}", self.status, self.code, self.message)
    }
}

impl std::error::Error for ApiError {}

/// Options of a run's start.
#[derive(Debug, Clone, Default)]
pub struct StartOptions {
    /// The run's id (a retried start of the same run is answered again).
    pub run: Option<String>,
    /// The agent's version (default: the highest published).
    pub version: Option<String>,
    /// The run's workspace id.
    pub workspace: Option<String>,
}

/// The engine's management API.
#[derive(Clone, Debug)]
pub struct Client {
    url: String,
    token: Option<String>,
    http: reqwest::Client,
    timeout: Duration,
}

fn params(pairs: &[(&str, Option<String>)]) -> Vec<(String, String)> {
    pairs.iter().filter_map(|(k, v)| v.clone().map(|v| (k.to_string(), v))).collect()
}

impl Client {
    pub fn new(url: &str) -> Client {
        Client {
            url: url.trim_end_matches('/').into(),
            token: std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty()),
            http: reqwest::Client::new(),
            timeout: Duration::from_secs(30),
        }
    }

    pub fn token(mut self, token: &str) -> Self {
        self.token = Some(token.into());
        self
    }

    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    /// One call: the answer's JSON (null for an empty answer), or an `ApiError`.
    pub async fn call(&self, method: reqwest::Method, path: &str, body: Option<&Value>, query: &[(String, String)]) -> Result<Value> {
        let mut request = self.http.request(method, format!("{}{path}", self.url)).timeout(self.timeout);
        if let Some(t) = &self.token {
            request = request.bearer_auth(t);
        }
        if !query.is_empty() {
            request = request.query(query);
        }
        if let Some(body) = body {
            request = request.json(body);
        }
        let response = request.send().await?;
        let status = response.status().as_u16();
        let text = response.text().await?;
        if status >= 400 {
            let found: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
            let err = &found["error"];
            let (code, message) = if err.is_object() {
                (err["code"].as_str().unwrap_or("error").to_string(), err["message"].as_str().unwrap_or("").to_string())
            } else if let Some(s) = err.as_str() {
                ("error".to_string(), s.to_string())
            } else {
                ("error".to_string(), text.clone())
            };
            return Err(Box::new(ApiError { status, code, message, details: err["details"].clone() }));
        }
        if status == 204 || text.is_empty() {
            return Ok(Value::Null);
        }
        Ok(serde_json::from_str(&text)?)
    }

    async fn get(&self, path: &str, query: &[(String, String)]) -> Result<Value> {
        self.call(reqwest::Method::GET, path, None, query).await
    }

    async fn post(&self, path: &str, body: &Value) -> Result<Value> {
        self.call(reqwest::Method::POST, path, Some(body), &[]).await
    }

    // ---- the engine ----
    pub async fn health(&self) -> Result<Value> {
        self.get("/api/health", &[]).await
    }
    pub async fn capabilities(&self) -> Result<Value> {
        self.get("/api/capabilities", &[]).await
    }
    pub async fn workers(&self) -> Result<Value> {
        self.get("/api/workers", &[]).await
    }

    // ---- definitions ----
    pub async fn publish(&self, definitions: &[Value]) -> Result<Value> {
        self.post("/api/definitions", &json!({"definitions": definitions})).await
    }
    pub async fn compile(&self, definition: &Value) -> Result<Value> {
        self.post("/api/compile", definition).await
    }
    pub async fn agents(&self) -> Result<Value> {
        self.get("/api/agents", &[]).await
    }
    pub async fn effects(&self) -> Result<Value> {
        self.get("/api/effects", &[]).await
    }
    pub async fn definition(&self, kind: &str, name: &str, version: &str) -> Result<Value> {
        self.get(&format!("/api/definitions/{}/{}/{}", uri_encode(kind), uri_encode(name), uri_encode(version)), &[]).await
    }

    // ---- runs ----
    /// Start a run of an agent: `{run, new}`.
    pub async fn start(&self, agent: &str, input: Value) -> Result<Value> {
        self.start_with(agent, input, StartOptions::default()).await
    }
    pub async fn start_with(&self, agent: &str, input: Value, options: StartOptions) -> Result<Value> {
        let mut body = json!({"agent": agent, "input": if input.is_null() { json!({}) } else { input }});
        for (k, v) in [("run", options.run), ("version", options.version), ("workspace", options.workspace)] {
            if let Some(v) = v {
                body[k] = json!(v);
            }
        }
        self.post("/api/runs", &body).await
    }
    pub async fn run(&self, run: &str) -> Result<Value> {
        self.get(&format!("/api/runs/{}", uri_encode(run)), &[]).await
    }
    pub async fn runs(&self, status: Option<&str>, agent: Option<&str>, cursor: Option<&str>) -> Result<Value> {
        let q = params(&[("status", status.map(String::from)), ("agent", agent.map(String::from)), ("cursor", cursor.map(String::from))]);
        self.get("/api/runs", &q).await
    }
    pub async fn promises(&self, run: &str, agent: Option<&str>, label: Option<&str>) -> Result<Value> {
        let q = params(&[("agent", agent.map(String::from)), ("label", label.map(String::from))]);
        self.get(&format!("/api/runs/{}/promises", uri_encode(run)), &q).await
    }
    pub async fn steps(&self, run: &str, cursor: u64, limit: u64) -> Result<Value> {
        let q = params(&[("cursor", Some(cursor.to_string())), ("limit", Some(limit.to_string()))]);
        self.get(&format!("/api/runs/{}/steps", uri_encode(run)), &q).await
    }
    /// STOP, CONT, TERM, KILL, or USR with a message (to the agent's inbox).
    pub async fn signal(&self, run: &str, signal: &str, agent: Option<&str>, message: Option<Value>) -> Result<Value> {
        let mut body = json!({"signal": signal, "operation": operation()});
        if let Some(a) = agent {
            body["agent"] = json!(a);
        }
        if let Some(m) = message {
            body["message"] = m;
        }
        self.post(&format!("/api/runs/{}/signals", uri_encode(run)), &body).await
    }
    /// A message to an agent's inbox (USR).
    pub async fn send(&self, run: &str, message: Value, agent: Option<&str>) -> Result<Value> {
        self.signal(run, "USR", agent, Some(message)).await
    }
    /// Resolve an invocation whose outcome is unknown: `ok` (with its value) or `fail`.
    pub async fn decide(&self, run: &str, invocation: &str, outcome: &str, value: Option<Value>) -> Result<Value> {
        let mut body = json!({"invocation": invocation, "outcome": outcome, "operation": operation()});
        if let Some(v) = value {
            body["value"] = v;
        }
        self.post(&format!("/api/runs/{}/decide", uri_encode(run)), &body).await
    }
    /// Answer a `human:ask` task.
    pub async fn answer(&self, run: &str, invocation: &str, answer: Value) -> Result<Value> {
        self.post(&format!("/api/runs/{}/answer", uri_encode(run)), &json!({"invocation": invocation, "answer": answer, "operation": operation()})).await
    }
    pub async fn invocations(&self, run: Option<&str>, status: Option<&str>) -> Result<Value> {
        let q = params(&[("run", run.map(String::from)), ("status", status.map(String::from))]);
        self.get("/api/invocations", &q).await
    }
    pub async fn tasks(&self) -> Result<Value> {
        self.get("/api/tasks", &[]).await
    }
    pub async fn events(&self, since: u64, run: Option<&str>, wait: f64) -> Result<Value> {
        let q = params(&[("since", Some(since.to_string())), ("wait", Some(wait.to_string())), ("run", run.map(String::from))]);
        self.get("/api/events", &q).await
    }
    pub async fn object(&self, reference: &str) -> Result<Value> {
        self.get("/api/objects", &params(&[("ref", Some(reference.into()))])).await
    }

    /// The run once it ends, or once it needs someone (`attention`).
    pub async fn wait(&self, run: &str, timeout: Duration) -> Result<Value> {
        self.wait_until(run, timeout, &["attention"]).await
    }

    /// The run once it ends, or once its status is one of `stop_on`.
    pub async fn wait_until(&self, run: &str, timeout: Duration, stop_on: &[&str]) -> Result<Value> {
        let deadline = Instant::now() + timeout;
        loop {
            let row = self.run(run).await?;
            let status = row["status"].as_str().unwrap_or("");
            if ENDED.contains(&status) || stop_on.contains(&status) {
                return Ok(row);
            }
            if Instant::now() > deadline {
                return Err(format!("{run} is still {status}").into());
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
}
