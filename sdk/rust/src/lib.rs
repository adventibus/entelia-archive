//! entelia's Rust SDK: agents and tools served by a worker for an engine, over the execution
//! protocol (docs/protocol.md). The engine decides everything durable: transitions, leases,
//! which effects run, what is journaled. A worker runs one state's code and reports what it
//! asked for: the next state, a spawn, a wait, the end, or a fault.
//!
//! ```no_run
//! use entelia_sdk::{done, Agent, Tool, Worker};
//! use serde_json::json;
//!
//! # async fn run() {
//! let measure = Tool::new("survey.measure", "read_only")
//!     .handler(|args, _call| async move { Ok(json!({"site": args["site"]})) });
//! let inspect = Agent::new("inspect")
//!     .version("1.0.0")
//!     .tools(["survey.measure"])
//!     .writes(["finding"])
//!     .state("measure", |ctx, data| async move {
//!         let found = ctx.call("survey.measure", json!({"site": ctx.input["site"]})).await?;
//!         ctx.write("finding", found).await?;
//!         Ok((done(), data))
//!     });
//! Worker::new("http://127.0.0.1:8080").agent(inspect).tool(measure).run().await.unwrap();
//! # }
//! ```

use base64::Engine as _;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub const PROTOCOL: &str = "1";
pub const SDK: &str = "entelia-rust";
pub const SDK_VERSION: &str = env!("CARGO_PKG_VERSION");
const CREDENTIAL: &str = "x-entelia-credential";

pub type Data = Map<String, Value>;
pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;
type BoxFuture<T> = Pin<Box<dyn Future<Output = T> + Send>>;

// ---- what a state returns ------------------------------------------------------------------
#[derive(Clone, Debug, PartialEq)]
pub enum Outcome {
    State(String),
    Done,
    Spawn { children: Vec<(String, String, Value)>, then: String },
    Wait { wait: Value, then: String },
}

/// Run the named state next.
pub fn next(state: &str) -> Outcome {
    Outcome::State(state.into())
}

/// The agent is finished.
pub fn done() -> Outcome {
    Outcome::Done
}

/// Start children (`name`, agent type, input), then run `then`.
pub fn spawn<I, S, T>(children: I, then: &str) -> Outcome
where
    I: IntoIterator<Item = (S, T, Value)>,
    S: Into<String>,
    T: Into<String>,
{
    Outcome::Spawn {
        children: children.into_iter().map(|(n, a, i)| (n.into(), a.into(), i)).collect(),
        then: then.into(),
    }
}

/// Wait for children to end (`on_fault`: the state that decides their faults).
pub fn join(children: &[&str], then: &str, on_fault: Option<&str>) -> Outcome {
    Outcome::Wait {
        wait: json!({"kind": "join", "children": children, "on_fault": on_fault,
                     "timeout": null, "messages": false}),
        then: then.into(),
    }
}

/// Ask a person: `name` names the question, `schema` constrains the answer.
pub fn ask(name: &str, question: &str, schema: Option<Value>, then: &str) -> Outcome {
    let mut wait = json!({"kind": "answer", "name": name, "question": question});
    if let Some(schema) = schema {
        wait["schema"] = schema;
    }
    Outcome::Wait { wait, then: then.into() }
}

/// Sleep, then run `then`.
pub fn sleep(seconds: f64, then: &str) -> Outcome {
    Outcome::Wait { wait: json!({"kind": "sleep", "seconds": seconds}), then: then.into() }
}

/// A failure of an effect, as the engine classifies it (`transient`, `refused`, ...).
#[derive(Debug, Clone)]
pub struct EffectError {
    pub class: String,
    pub message: String,
    pub code: Option<String>,
}

impl EffectError {
    pub fn new(class: &str, message: impl Into<String>) -> EffectError {
        EffectError { class: class.into(), message: message.into(), code: None }
    }
}

impl std::fmt::Display for EffectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.class, self.message)
    }
}

impl std::error::Error for EffectError {}

// ---- declarations --------------------------------------------------------------------------
type StateFn = Arc<dyn Fn(Context, Data) -> BoxFuture<Result<(Outcome, Data)>> + Send + Sync>;
type Handler = Arc<dyn Fn(Value, Call) -> BoxFuture<std::result::Result<Value, EffectError>> + Send + Sync>;

/// An agent type: its states and what it declares. The first state is the start unless `start`
/// names another. The digest covers the declaration; change `version` when the code changes.
#[derive(Clone)]
pub struct Agent {
    pub name: String,
    version: String,
    start: Option<String>,
    order: Vec<String>,
    states: BTreeMap<String, StateFn>,
    tools: Vec<String>,
    spawns: Vec<String>,
    reads: Option<Vec<String>>,
    writes: Option<Vec<String>>,
    input: Option<Value>,
    description: String,
}

fn owned<I: IntoIterator<Item = S>, S: Into<String>>(items: I) -> Vec<String> {
    items.into_iter().map(Into::into).collect()
}

impl Agent {
    pub fn new(name: &str) -> Agent {
        Agent {
            name: name.into(),
            version: "0".into(),
            start: None,
            order: vec![],
            states: BTreeMap::new(),
            tools: vec![],
            spawns: vec![],
            reads: None,
            writes: None,
            input: None,
            description: String::new(),
        }
    }
    pub fn version(mut self, version: &str) -> Self {
        self.version = version.into();
        self
    }
    pub fn start(mut self, state: &str) -> Self {
        self.start = Some(state.into());
        self
    }
    pub fn tools<I: IntoIterator<Item = S>, S: Into<String>>(mut self, tools: I) -> Self {
        self.tools = owned(tools);
        self
    }
    pub fn spawns<I: IntoIterator<Item = S>, S: Into<String>>(mut self, agents: I) -> Self {
        self.spawns = owned(agents);
        self
    }
    pub fn reads<I: IntoIterator<Item = S>, S: Into<String>>(mut self, kinds: I) -> Self {
        self.reads = Some(owned(kinds));
        self
    }
    pub fn writes<I: IntoIterator<Item = S>, S: Into<String>>(mut self, kinds: I) -> Self {
        self.writes = Some(owned(kinds));
        self
    }
    pub fn input(mut self, schema: Value) -> Self {
        self.input = Some(schema);
        self
    }
    pub fn description(mut self, text: &str) -> Self {
        self.description = text.into();
        self
    }

    /// A state: given the context and the agent's data, it returns the outcome and the data.
    pub fn state<F, Fut>(mut self, name: &str, run: F) -> Self
    where
        F: Fn(Context, Data) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<(Outcome, Data)>> + Send + 'static,
    {
        if !self.states.contains_key(name) {
            self.order.push(name.into());
        }
        self.states.insert(name.into(), Arc::new(move |ctx, data| Box::pin(run(ctx, data))));
        self
    }

    /// What the worker registers (`serves` in the hello).
    pub fn declaration(&self) -> Value {
        let start = self.start.clone().or_else(|| self.order.first().cloned()).unwrap_or_default();
        let mut states = vec![start.clone()];
        states.extend(self.order.iter().filter(|s| **s != start).cloned());
        let mut body = json!({
            "type": self.name, "version": self.version, "states": states, "start": start,
            "tools": self.tools, "spawns": self.spawns, "reads": self.reads,
            "writes": self.writes, "input": self.input, "attach": "none",
            "description": self.description,
        });
        let digest = Sha256::digest(body.to_string().as_bytes());
        body["digest"] = json!(format!("sha256:{}", &hex::encode(digest)[..32]));
        body
    }
}

/// What a tool's handler is told about the call it executes.
#[derive(Clone, Debug)]
pub struct Call {
    /// The call's idempotency key (the same on every attempt and on a rerun of the state).
    pub key: Option<String>,
    pub attempt: u64,
}

/// A tool this worker executes when the engine tells it to (after its policy allowed it).
#[derive(Clone)]
pub struct Tool {
    pub name: String,
    policy: Value,
    description: String,
    input_schema: Value,
    output_schema: Option<Value>,
    version: String,
    handler: Option<Handler>,
}

impl Tool {
    /// `policy`: read_only, idempotent, deduplicated or non_repeatable.
    pub fn new(name: &str, policy: &str) -> Tool {
        Tool {
            name: name.into(),
            policy: json!({"kind": policy}),
            description: String::new(),
            input_schema: json!({"type": "object"}),
            output_schema: None,
            version: String::new(),
            handler: None,
        }
    }
    pub fn description(mut self, text: &str) -> Self {
        self.description = text.into();
        self
    }
    pub fn input_schema(mut self, schema: Value) -> Self {
        self.input_schema = schema;
        self
    }
    pub fn output_schema(mut self, schema: Value) -> Self {
        self.output_schema = Some(schema);
        self
    }
    pub fn version(mut self, version: &str) -> Self {
        self.version = version.into();
        self
    }
    pub fn handler<F, Fut>(mut self, run: F) -> Self
    where
        F: Fn(Value, Call) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = std::result::Result<Value, EffectError>> + Send + 'static,
    {
        self.handler = Some(Arc::new(move |args, call| Box::pin(run(args, call))));
        self
    }
    fn declaration(&self) -> Value {
        json!({"name": self.name, "description": self.description,
               "input_schema": self.input_schema, "output_schema": self.output_schema,
               "policy": self.policy, "version": self.version})
    }
}

// ---- HTTP ----------------------------------------------------------------------------------
#[derive(Clone)]
struct Http {
    url: String,
    token: Option<String>,
    client: reqwest::Client,
}

struct Answer {
    status: u16,
    body: Value,
}

impl Http {
    async fn send(&self, method: reqwest::Method, path: &str, body: Option<&Value>, credential: Option<&str>) -> Result<Answer> {
        let mut last = None;
        for attempt in 0..5u32 {
            let mut request = self.client.request(method.clone(), format!("{}{path}", self.url));
            if let Some(token) = &self.token {
                request = request.bearer_auth(token);
            }
            if let Some(credential) = credential {
                request = request.header(CREDENTIAL, credential);
            }
            if let Some(body) = body {
                request = request.json(body);
            }
            match request.send().await {
                Ok(response) => {
                    let status = response.status().as_u16();
                    let text = response.text().await.unwrap_or_default();
                    let body = if text.is_empty() { Value::Null } else { serde_json::from_str(&text).unwrap_or(json!({"error": text})) };
                    return Ok(Answer { status, body });
                }
                Err(e) => {
                    last = Some(e); // the same body again: operation ids make a repeat safe
                    tokio::time::sleep(Duration::from_millis((200 * 2u64.pow(attempt)).min(2000))).await;
                }
            }
        }
        Err(format!("the engine did not answer {method} {path}: {}", last.map(|e| e.to_string()).unwrap_or_default()).into())
    }

    async fn json(&self, method: reqwest::Method, path: &str, body: Option<&Value>, credential: Option<&str>) -> Result<Value> {
        let answer = self.send(method.clone(), path, body, credential).await?;
        if answer.status >= 400 {
            return Err(format!("{method} {path}: {} {}", answer.status, answer.body).into());
        }
        Ok(answer.body)
    }
}

fn op() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn error_of(body: &Value, status: u16) -> Error {
    body.get("error").and_then(Value::as_str).map(String::from).unwrap_or(status.to_string()).into()
}

// ---- the context a state gets --------------------------------------------------------------
struct Shared {
    task: Value,
    http: Http,
    tools: Arc<BTreeMap<String, Tool>>,
    path: String,
    credential: String,
    signals_sent: Mutex<Vec<(String, Value)>>,
    notes: Mutex<Data>,
    signals_seen: AtomicUsize,
}

/// What a state works with. Cloning it is cheap (it is shared).
#[derive(Clone)]
pub struct Context {
    inner: Arc<Shared>,
    pub id: String,
    pub name: String,
    pub step: i64,
    pub state: String,
    pub input: Value,
    pub parameters: Value,
    pub woke: Value,
    pub children: Data,
}

impl Context {
    fn new(task: Value, http: Http, tools: Arc<BTreeMap<String, Tool>>) -> Context {
        let get = |k: &str| task.get(k).cloned().unwrap_or(Value::Null);
        let id = task["agent_id"].as_str().unwrap_or("").to_string();
        Context {
            id: id.clone(),
            name: task["name"].as_str().map(String::from).unwrap_or(id),
            step: task["step"].as_i64().unwrap_or(0),
            state: task["state"].as_str().unwrap_or("").into(),
            input: get("input"),
            parameters: get("parameters"),
            woke: get("wake"),
            children: task["children"].as_object().cloned().unwrap_or_default(),
            inner: Arc::new(Shared {
                path: format!("/v1/attempts/{}", task["attempt_id"].as_str().unwrap_or("")),
                credential: task["credential"].as_str().unwrap_or("").into(),
                task,
                http,
                tools,
                signals_sent: Mutex::new(vec![]),
                notes: Mutex::new(Map::new()),
                signals_seen: AtomicUsize::new(0),
            }),
        }
    }

    async fn post(&self, what: &str, body: Value) -> Result<Answer> {
        let path = format!("{}/{what}", self.inner.path);
        self.inner.http.send(reqwest::Method::POST, &path, Some(&body), Some(&self.inner.credential)).await
    }

    async fn get(&self, what: &str) -> Result<Answer> {
        let path = format!("{}/{what}", self.inner.path);
        self.inner.http.send(reqwest::Method::GET, &path, None, Some(&self.inner.credential)).await
    }

    /// USR messages sent to this agent; reading them consumes them when the state commits.
    pub fn signals(&self) -> Vec<Value> {
        let mailbox = self.inner.task["mailbox"].as_array().cloned().unwrap_or_default();
        self.inner.signals_seen.store(mailbox.len(), Ordering::SeqCst);
        mailbox
    }

    /// A key stable across the retries of this state (for idempotency keys).
    pub fn effect_key(&self, name: &str) -> String {
        format!("{}/{name}", self.inner.task["key_prefix"].as_str().unwrap_or(""))
    }

    /// Call a tool the agent may call; the engine decides whether it runs (and where).
    pub async fn call(&self, effect: &str, arguments: Value) -> Result<Value> {
        self.call_with(effect, arguments, None, None).await
    }

    /// `call` with the call's identity, for deduplicated tools (`call_name` or a key).
    pub async fn call_with(&self, effect: &str, arguments: Value, call_name: Option<&str>, idempotency_key: Option<&str>) -> Result<Value> {
        let mut answer = self
            .post("effects", json!({"operation": op(), "effect": effect, "arguments": arguments,
                                    "call_name": call_name, "idempotency_key": idempotency_key}))
            .await?;
        loop {
            if answer.status >= 400 {
                return Err(error_of(&answer.body, answer.status));
            }
            let Some(execution) = answer.body.get("execute").cloned() else { break };
            let mut report = execute(&self.inner.tools, &execution).await;
            report["operation"] = json!(op());
            report["execution"] = execution["execution"].clone();
            let intent = answer.body["intent"].as_str().unwrap_or("").to_string();
            answer = self.post(&format!("effects/{intent}/report"), report).await?;
        }
        if let Some(error) = answer.body.get("error").filter(|e| e.is_object()) {
            return Err(Box::new(EffectError {
                class: error["class"].as_str().unwrap_or("failed").into(),
                message: error["message"].as_str().unwrap_or("").into(),
                code: error["code"].as_str().map(String::from),
            }));
        }
        Ok(answer.body.get("result").cloned().unwrap_or(Value::Null))
    }

    /// Publish an artifact: staged now, visible when this step commits.
    pub async fn write(&self, artifact_type: &str, payload: Value) -> Result<String> {
        let answer = self.post("artifacts", json!({"operation": op(), "artifact_type": artifact_type, "payload": payload})).await?;
        if answer.status >= 400 {
            return Err(error_of(&answer.body, answer.status));
        }
        Ok(answer.body["path"].as_str().unwrap_or("").into())
    }

    /// Read a published artifact (`by`: the publishing agent's name).
    pub async fn read(&self, artifact_type: &str, by: Option<&str>) -> Result<Value> {
        let query = by.map(|b| format!("?by={b}")).unwrap_or_default();
        let answer = self.get(&format!("artifacts/{artifact_type}{query}")).await?;
        if answer.status >= 400 {
            return Err(error_of(&answer.body, answer.status));
        }
        Ok(answer.body)
    }

    pub async fn has(&self, artifact_type: &str, by: Option<&str>) -> Result<bool> {
        let query = by.map(|b| format!("&by={b}")).unwrap_or_default();
        let answer = self.get(&format!("artifacts/{artifact_type}?has=1{query}")).await?;
        if answer.status >= 400 {
            return Err(error_of(&answer.body, answer.status));
        }
        Ok(answer.body["has"].as_bool().unwrap_or(false))
    }

    /// The tree's state as this agent sees it.
    pub async fn tree_state(&self) -> Result<Value> {
        let answer = self.get("state").await?;
        if answer.status >= 400 {
            return Err(error_of(&answer.body, answer.status));
        }
        Ok(answer.body)
    }

    /// Signal another agent after this step commits (`STOP`, `CONT`, `TERM`, `KILL`).
    pub fn signal(&self, target: &str, signal: Value) {
        self.inner.signals_sent.lock().unwrap().push((target.into(), signal));
    }

    pub fn note(&self, key: &str, value: Value) {
        self.inner.notes.lock().unwrap().insert(key.into(), value);
    }

    /// The agent's files, under the workspace rules the engine applies.
    pub fn files(&self) -> Files {
        Files { ctx: self.clone() }
    }
}

/// File operations through the engine (paths are workspace paths: `shared/...`,
/// `home/<agent>/private/...`).
pub struct Files {
    ctx: Context,
}

impl Files {
    async fn op(&self, body: Value) -> Result<Answer> {
        let answer = self.ctx.post("files", body).await?;
        if answer.status >= 400 {
            return Err(error_of(&answer.body, answer.status));
        }
        Ok(answer)
    }
    pub async fn read(&self, path: &str) -> Result<Vec<u8>> {
        let answer = self.op(json!({"op": "read", "path": path})).await?;
        Ok(base64::engine::general_purpose::STANDARD.decode(answer.body["data"].as_str().unwrap_or(""))?)
    }
    pub async fn read_text(&self, path: &str) -> Result<String> {
        Ok(String::from_utf8(self.read(path).await?)?)
    }
    pub async fn write(&self, path: &str, data: impl AsRef<[u8]>) -> Result<()> {
        let data = base64::engine::general_purpose::STANDARD.encode(data);
        self.op(json!({"op": "write", "path": path, "data": data})).await.map(|_| ())
    }
    pub async fn create(&self, path: &str, data: impl AsRef<[u8]>) -> Result<bool> {
        let data = base64::engine::general_purpose::STANDARD.encode(data);
        Ok(self.op(json!({"op": "create", "path": path, "data": data})).await?.body["created"].as_bool().unwrap_or(false))
    }
    pub async fn exists(&self, path: &str) -> Result<bool> {
        Ok(self.op(json!({"op": "exists", "path": path})).await?.body["exists"].as_bool().unwrap_or(false))
    }
    pub async fn list(&self, prefix: &str) -> Result<Vec<String>> {
        let answer = self.op(json!({"op": "list", "prefix": prefix})).await?;
        Ok(answer.body["paths"].as_array().map(|a| a.iter().filter_map(|p| p.as_str().map(String::from)).collect()).unwrap_or_default())
    }
}

/// Run a tool the engine authorized; the report it journals.
async fn execute(tools: &BTreeMap<String, Tool>, instruction: &Value) -> Value {
    let effect = instruction["effect"].as_str().unwrap_or("");
    let Some(handler) = tools.get(effect).and_then(|t| t.handler.clone()) else {
        return json!({"outcome": "failed", "error": {"class": "invalid", "message": format!("no tool {effect}"), "sent": false}});
    };
    let call = Call {
        key: instruction["key"].as_str().map(String::from),
        attempt: instruction["attempt"].as_u64().unwrap_or(1),
    };
    match handler(instruction.get("arguments").cloned().unwrap_or(json!({})), call).await {
        Ok(result) => json!({"outcome": "completed", "result": result}),
        Err(e) => {
            let outcome = if e.class == "indeterminate" { "unknown" } else { "failed" };
            json!({"outcome": outcome, "error": {"class": e.class, "message": e.message, "code": e.code}})
        }
    }
}

/// The request a worker sends for a state's outcome (the engine validates it).
pub fn outcome_request(outcome: &Outcome, data: &Data, ctx: &Context) -> Value {
    let signals: Vec<Value> = ctx.inner.signals_sent.lock().unwrap().iter().map(|(t, s)| json!([t, s])).collect();
    let mut body = json!({
        "data": data, "signals": signals, "notes": *ctx.inner.notes.lock().unwrap(),
        "signals_seen": ctx.inner.signals_seen.load(Ordering::SeqCst), "spawns": {}, "attach": {},
    });
    match outcome {
        Outcome::Done => body["done"] = json!(true),
        Outcome::State(state) => body["state"] = json!(state),
        Outcome::Spawn { children, then } => {
            let mut spawns = Map::new();
            for (name, agent, input) in children {
                spawns.insert(name.clone(), json!({"agent": agent, "input": input}));
            }
            body["spawns"] = Value::Object(spawns);
            body["state"] = json!(then);
        }
        Outcome::Wait { wait, then } => {
            body["wait"] = wait.clone();
            body["then"] = json!(then);
        }
    }
    body
}

// ---- the worker ----------------------------------------------------------------------------
/// Serves agent types and tools for one engine: opens a session, keeps it alive, takes tasks.
pub struct Worker {
    http: Http,
    agents: BTreeMap<String, Agent>,
    tools: BTreeMap<String, Tool>,
    pub worker_id: String,
    concurrency: usize,
    session: Arc<tokio::sync::RwLock<String>>,
    stopping: Arc<AtomicBool>,
    pub ran: Arc<AtomicUsize>,
}

impl Worker {
    pub fn new(url: &str) -> Worker {
        Worker {
            http: Http {
                url: url.trim_end_matches('/').into(),
                token: std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty()),
                client: reqwest::Client::builder().timeout(Duration::from_secs(90)).build().expect("an HTTP client"),
            },
            agents: BTreeMap::new(),
            tools: BTreeMap::new(),
            worker_id: format!("rs-{}", &uuid::Uuid::new_v4().simple().to_string()[..8]),
            concurrency: 4,
            session: Arc::new(tokio::sync::RwLock::new(String::new())),
            stopping: Arc::new(AtomicBool::new(false)),
            ran: Arc::new(AtomicUsize::new(0)),
        }
    }
    pub fn agent(mut self, agent: Agent) -> Self {
        self.agents.insert(agent.name.clone(), agent);
        self
    }
    pub fn tool(mut self, tool: Tool) -> Self {
        self.tools.insert(tool.name.clone(), tool);
        self
    }
    pub fn token(mut self, token: &str) -> Self {
        self.http.token = Some(token.into());
        self
    }
    pub fn worker_id(mut self, id: &str) -> Self {
        self.worker_id = id.into();
        self
    }
    pub fn concurrency(mut self, n: usize) -> Self {
        self.concurrency = n.max(1);
        self
    }

    /// A handle that stops `run` (it finishes the tasks it holds first).
    pub fn stopper(&self) -> Arc<AtomicBool> {
        self.stopping.clone()
    }

    pub fn hello_body(&self) -> Value {
        json!({
            "worker_id": self.worker_id, "language": "rust", "sdk": SDK, "sdk_version": SDK_VERSION,
            "protocol": [PROTOCOL],
            "serves": self.agents.values().map(Agent::declaration).collect::<Vec<_>>(),
            "tools": self.tools.values().map(Tool::declaration).collect::<Vec<_>>(),
        })
    }

    async fn hello(&self) -> Result<Value> {
        let answer = self.http.json(reqwest::Method::POST, "/v1/sessions", Some(&self.hello_body()), None).await?;
        *self.session.write().await = answer["session_id"].as_str().unwrap_or("").into();
        for refused in answer["refused"].as_array().cloned().unwrap_or_default() {
            eprintln!("the engine refused {}: {}", refused["type"], refused["why"]);
        }
        Ok(answer)
    }

    /// Serve until stopped; returns the engine's answer to the first hello through `ready`.
    pub async fn run(self) -> Result<()> {
        self.run_with(|_| {}).await
    }

    pub async fn run_with(self, ready: impl FnOnce(&Value)) -> Result<()> {
        let answer = self.hello().await?;
        ready(&answer);
        let heartbeat = answer["heartbeat"].as_f64().unwrap_or(5.0);
        let worker = Arc::new(self);
        let beat = {
            let worker = worker.clone();
            tokio::spawn(async move {
                while !worker.stopping.load(Ordering::SeqCst) {
                    tokio::time::sleep(Duration::from_secs_f64(heartbeat)).await;
                    let session = worker.session.read().await.clone();
                    match worker.http.send(reqwest::Method::POST, &format!("/v1/sessions/{session}/beat"), None, None).await {
                        Ok(a) if a.status == 404 => {
                            let _ = worker.hello().await; // expired, or the engine restarted
                        }
                        Err(e) => eprintln!("beat: {e}"),
                        _ => {}
                    }
                }
            })
        };
        let loops: Vec<_> = (0..worker.concurrency).map(|_| tokio::spawn(worker.clone().serve())).collect();
        for task in loops {
            let _ = task.await;
        }
        beat.abort();
        let session = worker.session.read().await.clone();
        let _ = worker.http.send(reqwest::Method::DELETE, &format!("/v1/sessions/{session}"), None, None).await;
        Ok(())
    }

    async fn serve(self: Arc<Self>) {
        let tools = Arc::new(self.tools.clone());
        while !self.stopping.load(Ordering::SeqCst) {
            let session = self.session.read().await.clone();
            let polled = self
                .http
                .send(reqwest::Method::POST, &format!("/v1/sessions/{session}/poll"), Some(&json!({"operation": op(), "wait": 20})), None)
                .await;
            match polled {
                Ok(a) if a.status == 404 => {
                    let _ = self.hello().await;
                }
                Ok(a) if a.status == 204 => {}
                Ok(a) if a.status >= 400 => tokio::time::sleep(Duration::from_secs(1)).await,
                Ok(a) => self.run_task(a.body, tools.clone()).await,
                Err(e) => {
                    eprintln!("{e}"); // the engine is away: the attempt is its to settle
                    tokio::time::sleep(Duration::from_secs(1)).await;
                }
            }
        }
    }

    async fn run_task(&self, task: Value, tools: Arc<BTreeMap<String, Tool>>) {
        let attempt = task["attempt_id"].as_str().unwrap_or("").to_string();
        let credential = task["credential"].as_str().unwrap_or("").to_string();
        let ctx = Context::new(task.clone(), self.http.clone(), tools);
        let data = task["data"].as_object().cloned().unwrap_or_default();
        let agent = self.agents.get(task["type"].as_str().unwrap_or(""));
        let state = agent.and_then(|a| a.states.get(task["state"].as_str().unwrap_or("")).cloned());
        let mut request = match state {
            None => json!({"fault": format!("this worker has no state {} of {}", task["state"], task["type"])}),
            Some(state) => match state(ctx.clone(), data).await {
                Ok((outcome, data)) => outcome_request(&outcome, &data, &ctx),
                Err(e) => json!({"fault": e.to_string()}),
            },
        };
        request["operation"] = json!(op());
        let _ = self.http.send(reqwest::Method::POST, &format!("/v1/attempts/{attempt}/complete"), Some(&request), Some(&credential)).await;
        self.ran.fetch_add(1, Ordering::SeqCst);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_declaration_starts_with_its_start_state_and_has_a_digest() {
        let agent = Agent::new("a")
            .version("1.2.0")
            .state("one", |_, d| async move { Ok((next("two"), d)) })
            .state("two", |_, d| async move { Ok((done(), d)) })
            .start("two");
        let d = agent.declaration();
        assert_eq!(d["states"], json!(["two", "one"]));
        assert_eq!(d["start"], json!("two"));
        assert!(d["digest"].as_str().unwrap().starts_with("sha256:"));
        assert_eq!(d, agent.declaration());
    }

    #[test]
    fn outcomes_become_the_protocol_request() {
        let ctx = Context::new(json!({"agent_id": "r", "attempt_id": "r@1", "key_prefix": "r/0/go"}), Http { url: String::new(), token: None, client: reqwest::Client::new() }, Arc::new(BTreeMap::new()));
        let data = Map::new();
        assert_eq!(outcome_request(&done(), &data, &ctx)["done"], json!(true));
        let spawned = outcome_request(&spawn([("c", "child", json!({"n": 1}))], "wait"), &data, &ctx);
        assert_eq!(spawned["spawns"], json!({"c": {"agent": "child", "input": {"n": 1}}}));
        assert_eq!(spawned["state"], json!("wait"));
        let joined = outcome_request(&join(&["c"], "after", None), &data, &ctx);
        assert_eq!(joined["wait"]["kind"], json!("join"));
        assert_eq!(joined["then"], json!("after"));
        assert_eq!(ctx.effect_key("log"), "r/0/go/log");
    }
}
