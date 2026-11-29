//! entelia's Rust SDK for protocol 2 (docs/protocol.md): agents and effects served by a worker
//! for an engine. The engine owns every decision; a worker runs one state at a time and serves
//! effects on its data plane, where agent workers call it with tokens the engine signed.
//!
//! ```no_run
//! use entelia_sdk::{done, Agent, Effect, Worker};
//! use serde_json::json;
//!
//! # async fn run() -> entelia_sdk::Result<()> {
//! let add = Effect::new("math:add", "1.0.0", "read_only")
//!     .input_schema(json!({"type": "object", "required": ["a", "b"]}))
//!     .handler(|args, _ctx| async move { Ok(json!(args["a"].as_f64().unwrap_or(0.0) + args["b"].as_f64().unwrap_or(0.0))) });
//! let adder = Agent::new("demo:add", "1.0.0")
//!     .requires("math:add", "^1")
//!     .state("go", |ctx, data| async move {
//!         let sum = ctx.effect("math:add", json!({"a": 1, "b": 2})).await?;
//!         Ok((done(sum), data))
//!     });
//! Worker::new("http://127.0.0.1:8080").agent(adder).effect(add).run().await
//! # }
//! ```

use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine as _;
use hmac::{Hmac, Mac};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};

pub const PROTOCOL: &str = "2";
pub const SDK: &str = "entelia-rust";
pub const SDK_VERSION: &str = env!("CARGO_PKG_VERSION");
const CREDENTIAL: &str = "x-entelia-credential";
const SESSION: &str = "x-entelia-session";

pub type Data = Map<String, Value>;
pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;
type BoxFuture<T> = Pin<Box<dyn Future<Output = T> + Send>>;

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn op() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

fn uri_encode(s: &str) -> String {
    s.bytes().map(|b| if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) { (b as char).to_string() } else { format!("%{b:02X}") }).collect()
}

fn uri_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() + 1 && i + 3 <= bytes.len() {
            if let Ok(b) = u8::from_str_radix(&s[i + 1..i + 3], 16) {
                out.push(b);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ---- canonical JSON, digests, tokens ---------------------------------------------------------

fn plain(v: &Value) -> Value {
    match v {
        Value::Number(n) => match n.as_f64() {
            Some(f) if n.is_f64() && f.fract() == 0.0 && f.abs() < 9_007_199_254_740_992.0 => json!(f as i64),
            _ => v.clone(),
        },
        Value::Array(a) => Value::Array(a.iter().map(plain).collect()),
        Value::Object(o) => {
            let mut keys: Vec<&String> = o.keys().collect();
            keys.sort();
            Value::Object(keys.into_iter().map(|k| (k.clone(), plain(&o[k]))).collect())
        }
        other => other.clone(),
    }
}

/// Canonical JSON (the same bytes in every SDK): sorted keys, no whitespace, integral numbers
/// without a fraction.
pub fn canonical(value: &Value) -> String {
    serde_json::to_string(&plain(value)).unwrap_or_default()
}

pub fn sha256(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

/// The digest of an effect's arguments.
pub fn digest(value: &Value) -> String {
    sha256(canonical(value).as_bytes())
}

/// The claims of an invocation token the engine signed with `key` (HMAC-SHA256).
pub fn verify_token(key: &str, token: &str) -> std::result::Result<Value, String> {
    let (body, signature) = token.split_once('.').ok_or("not a token")?;
    let mut mac = Hmac::<Sha256>::new_from_slice(key.as_bytes()).map_err(|e| e.to_string())?;
    mac.update(body.as_bytes());
    let given = B64.decode(signature).map_err(|_| "the token's signature is not base64")?;
    mac.verify_slice(&given).map_err(|_| "the token's signature does not hold")?;
    let claims: Value = serde_json::from_slice(&B64.decode(body).map_err(|_| "the token is not base64")?).map_err(|e| e.to_string())?;
    if claims["exp"].as_f64().unwrap_or(0.0) < now() {
        return Err("the token has expired".into());
    }
    Ok(claims)
}

// ---- outcomes --------------------------------------------------------------------------------

/// What a state asks for next.
#[derive(Clone, Debug, PartialEq)]
pub enum Outcome {
    Goto { state: String, spawns: Data },
    Finish(Value),
    Wait { wait: Value, then: String },
}

pub fn next(state: &str) -> Outcome {
    Outcome::Goto { state: state.into(), spawns: Map::new() }
}

/// The agent is finished, with a result.
pub fn done(result: Value) -> Outcome {
    Outcome::Finish(result)
}

/// Start children (`(name, agent, input)`), then run `then`.
pub fn spawn<'a>(children: impl IntoIterator<Item = (&'a str, &'a str, Value)>, then: &str) -> Outcome {
    let spawns = children.into_iter().map(|(name, agent, input)| (name.to_string(), json!({"agent": agent, "input": input}))).collect();
    Outcome::Goto { state: then.into(), spawns }
}

/// Wait for children (`on_fault`: the state that decides their faults).
pub fn join(children: &[&str], then: &str, on_fault: Option<&str>) -> Outcome {
    Outcome::Wait { wait: json!({"join": children, "on_fault": on_fault, "timeout": null, "messages": false}), then: then.into() }
}

/// Ask a person; `schema` constrains the answer.
pub fn ask(name: &str, question: &str, schema: Option<Value>, then: &str) -> Outcome {
    Outcome::Wait { wait: json!({"answer": {"name": name, "question": question, "schema": schema.unwrap_or(json!({}))}}), then: then.into() }
}

pub fn sleep(seconds: f64, then: &str) -> Outcome {
    Outcome::Wait { wait: json!({"sleep": seconds}), then: then.into() }
}

// ---- errors ----------------------------------------------------------------------------------

/// An effect failed; `kind` classifies it (failed, invalid, unavailable, refused, blocked, indeterminate).
#[derive(Debug, Clone)]
pub struct EffectError {
    pub kind: String,
    pub message: String,
    pub details: Value,
}

impl EffectError {
    pub fn new(kind: &str, message: impl Into<String>) -> EffectError {
        EffectError { kind: kind.into(), message: message.into(), details: Value::Null }
    }
    fn to_json(&self) -> Value {
        json!({"class": self.kind, "message": self.message, "details": self.details})
    }
}

impl std::fmt::Display for EffectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ({})", self.message, self.kind)
    }
}

impl std::error::Error for EffectError {}

fn is_indeterminate(e: &Error) -> bool {
    e.downcast_ref::<EffectError>().is_some_and(|x| x.kind == "indeterminate")
}

// ---- objects and workspaces ------------------------------------------------------------------

async fn put_object(http: &reqwest::Client, grant: &Value, data: &[u8]) -> Result<()> {
    match grant["method"].as_str() {
        Some("path") => {
            let path = PathBuf::from(grant["path"].as_str().unwrap_or(""));
            if let Some(parent) = path.parent() {
                tokio::fs::create_dir_all(parent).await?;
            }
            let partial = PathBuf::from(format!("{}.{}.partial", path.display(), &op()[..8]));
            tokio::fs::write(&partial, data).await?;
            tokio::fs::rename(&partial, &path).await?;
            Ok(())
        }
        Some("s3-presigned") => {
            let res = http.put(grant["url"].as_str().unwrap_or("")).body(data.to_vec()).send().await?;
            if !res.status().is_success() {
                return Err(format!("object write: {}", res.status()).into());
            }
            Ok(())
        }
        other => Err(format!("cannot write an object granted by {other:?}").into()),
    }
}

async fn get_object(http: &reqwest::Client, grant: &Value) -> Result<Vec<u8>> {
    match grant["method"].as_str() {
        Some("path") => Ok(tokio::fs::read(grant["path"].as_str().unwrap_or("")).await?),
        Some("s3-presigned") => {
            let res = http.get(grant["url"].as_str().unwrap_or("")).send().await?;
            if !res.status().is_success() {
                return Err(format!("object read: {}", res.status()).into());
            }
            Ok(res.bytes().await?.to_vec())
        }
        other => Err(format!("cannot read an object granted by {other:?}").into()),
    }
}

/// The UTC date (`YYYYMMDD`) and stamp (`YYYYMMDDTHHMMSSZ`) of a Unix time.
fn amz_date(secs: u64) -> (String, String) {
    let (days, rem) = ((secs / 86400) as i64, secs % 86400);
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    let day = format!("{y:04}{m:02}{d:02}");
    let stamp = format!("{day}T{:02}{:02}{:02}Z", rem / 3600, rem % 3600 / 60, rem % 60);
    (day, stamp)
}

/// SigV4 headers for an S3 request, from the environment's credentials (none: unsigned).
fn s3_headers(method: &str, url: &reqwest::Url, region: &str, body: &[u8]) -> Vec<(String, String)> {
    let (Ok(key_id), Ok(secret)) = (std::env::var("AWS_ACCESS_KEY_ID"), std::env::var("AWS_SECRET_ACCESS_KEY")) else {
        return vec![];
    };
    let payload = sha256(body);
    let (day, stamp) = amz_date(now() as u64);
    let host = match (url.host_str(), url.port()) {
        (Some(h), Some(p)) => format!("{h}:{p}"),
        (Some(h), None) => h.to_string(),
        _ => String::new(),
    };
    let mut headers: BTreeMap<String, String> = BTreeMap::new();
    headers.insert("host".into(), host);
    headers.insert("x-amz-content-sha256".into(), payload.clone());
    headers.insert("x-amz-date".into(), stamp.clone());
    if let Ok(token) = std::env::var("AWS_SESSION_TOKEN") {
        headers.insert("x-amz-security-token".into(), token);
    }
    let mut query: Vec<String> = url.query_pairs().map(|(k, v)| format!("{}={}", uri_encode(&k), uri_encode(&v))).collect();
    query.sort();
    let path: String = url.path().split('/').map(|p| uri_encode(&uri_decode(p))).collect::<Vec<_>>().join("/");
    let signed = headers.keys().cloned().collect::<Vec<_>>().join(";");
    let canonical_request = [method.to_string(), path, query.join("&"), headers.iter().map(|(k, v)| format!("{k}:{v}\n")).collect(), signed.clone(), payload]
        .join("\n");
    let scope = format!("{day}/{region}/s3/aws4_request");
    let to_sign = format!("AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{}", sha256(canonical_request.as_bytes()));
    let hmac = |k: &[u8], m: &str| {
        let mut mac = Hmac::<Sha256>::new_from_slice(k).expect("any key length");
        mac.update(m.as_bytes());
        mac.finalize().into_bytes().to_vec()
    };
    let k = hmac(&hmac(&hmac(&hmac(format!("AWS4{secret}").as_bytes(), &day), region), "s3"), "aws4_request");
    let signature = hex::encode(hmac(&k, &to_sign));
    let mut out: Vec<(String, String)> = headers.into_iter().filter(|(k, _)| k != "host").collect();
    out.push(("authorization".into(), format!("AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={signature}")));
    out
}

/// A granted workspace prefix: what an effect may read (and write, with a write grant).
#[derive(Clone)]
pub struct Workspace {
    pub grant: Value,
    pub id: String,
    pub access: String,
    http: reqwest::Client,
}

impl Workspace {
    fn clean(path: &str) -> Result<String> {
        if path.is_empty() || path.starts_with('/') || path.split('/').any(|p| p.is_empty() || p == "..") {
            return Err(format!("{path} is not a relative path inside the workspace").into());
        }
        Ok(path.to_string())
    }
    fn writable(&self) -> Result<()> {
        if self.access != "write" {
            return Err("this workspace is granted for reading only".into());
        }
        Ok(())
    }
    /// The workspace folder (a `path` grant only).
    pub fn root(&self) -> Result<PathBuf> {
        match self.grant["method"].as_str() {
            Some("path") => Ok(PathBuf::from(self.grant["path"].as_str().unwrap_or(""))),
            _ => Err("this workspace is not on a shared filesystem".into()),
        }
    }
    fn prefix(&self) -> &str {
        self.grant["prefix"].as_str().unwrap_or("")
    }
    async fn s3(&self, method: &str, key: &str, body: Vec<u8>, query: &str) -> Result<reqwest::Response> {
        let encoded = key.split('/').map(uri_encode).collect::<Vec<_>>().join("/");
        let mut url = format!("{}/{}/{encoded}", self.grant["endpoint"].as_str().unwrap_or("").trim_end_matches('/'), self.grant["bucket"].as_str().unwrap_or(""));
        if !query.is_empty() {
            url = format!("{url}?{query}");
        }
        let parsed = reqwest::Url::parse(&url)?;
        let region = self.grant["region"].as_str().unwrap_or("us-east-1");
        let mut request = self.http.request(reqwest::Method::from_bytes(method.as_bytes())?, parsed.clone());
        for (k, v) in s3_headers(method, &parsed, region, &body) {
            request = request.header(k, v);
        }
        if method == "PUT" {
            request = request.body(body);
        }
        Ok(request.send().await?)
    }
    pub async fn read(&self, path: &str) -> Result<Vec<u8>> {
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            return Ok(tokio::fs::read(root.join(clean)).await?);
        }
        let res = self.s3("GET", &format!("{}{clean}", self.prefix()), vec![], "").await?;
        if !res.status().is_success() {
            return Err(format!("read {path}: {}", res.status()).into());
        }
        Ok(res.bytes().await?.to_vec())
    }
    pub async fn read_text(&self, path: &str) -> Result<String> {
        Ok(String::from_utf8_lossy(&self.read(path).await?).into_owned())
    }
    pub async fn write(&self, path: &str, data: impl AsRef<[u8]>) -> Result<()> {
        self.writable()?;
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            let target = root.join(clean);
            if let Some(parent) = target.parent() {
                tokio::fs::create_dir_all(parent).await?;
            }
            tokio::fs::write(target, data).await?;
            return Ok(());
        }
        let res = self.s3("PUT", &format!("{}{clean}", self.prefix()), data.as_ref().to_vec(), "").await?;
        if !res.status().is_success() {
            return Err(format!("write {path}: {}", res.status()).into());
        }
        Ok(())
    }
    pub async fn exists(&self, path: &str) -> Result<bool> {
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            return Ok(tokio::fs::metadata(root.join(clean)).await.is_ok());
        }
        Ok(self.s3("HEAD", &format!("{}{clean}", self.prefix()), vec![], "").await?.status().as_u16() == 200)
    }
    pub async fn list(&self, prefix: &str) -> Result<Vec<String>> {
        if let Ok(root) = self.root() {
            let mut found = vec![];
            let mut stack = vec![root.clone()];
            while let Some(dir) = stack.pop() {
                let Ok(mut entries) = tokio::fs::read_dir(&dir).await else { continue };
                while let Some(entry) = entries.next_entry().await? {
                    let path = entry.path();
                    if entry.file_type().await?.is_dir() {
                        stack.push(path);
                    } else if let Ok(rel) = path.strip_prefix(&root) {
                        let rel = rel.to_string_lossy().replace(std::path::MAIN_SEPARATOR, "/");
                        if rel.starts_with(prefix) {
                            found.push(rel);
                        }
                    }
                }
            }
            found.sort();
            return Ok(found);
        }
        let query = format!("list-type=2&prefix={}", uri_encode(&format!("{}{prefix}", self.prefix())));
        let text = self.s3("GET", "", vec![], &query).await?.text().await?;
        let cut = self.prefix().len();
        let mut found: Vec<String> = text.split("<Key>").skip(1).filter_map(|s| s.split("</Key>").next()).map(|k| k[cut.min(k.len())..].to_string()).collect();
        found.sort();
        Ok(found)
    }
}

// ---- effects ---------------------------------------------------------------------------------

/// What an effect sees of its invocation.
#[derive(Clone)]
pub struct EffectContext {
    pub invocation: String,
    pub effect: String,
    pub version: String,
    pub key: String,
    pub run: String,
    pub agent: String,
    pub policy: Value,
    pub workspace: Option<Workspace>,
}

type Handler = Arc<dyn Fn(Value, EffectContext) -> BoxFuture<std::result::Result<Value, EffectError>> + Send + Sync>;

/// An effect: its declaration and the function that carries it out.
#[derive(Clone)]
pub struct Effect {
    pub name: String,
    pub version: String,
    policy: String,
    workspace: String,
    timeout: f64,
    description: String,
    input_schema: Value,
    handler: Option<Handler>,
}

impl Effect {
    /// `policy`: read_only, idempotent, deduplicated or non_repeatable (what a repeat means).
    pub fn new(name: &str, version: &str, policy: &str) -> Effect {
        Effect {
            name: name.into(),
            version: version.into(),
            policy: policy.into(),
            workspace: "none".into(),
            timeout: 60.0,
            description: String::new(),
            input_schema: json!({"type": "object"}),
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
    /// The run's workspace this effect needs: none, read or write.
    pub fn workspace(mut self, need: &str) -> Self {
        self.workspace = need.into();
        self
    }
    pub fn timeout(mut self, seconds: f64) -> Self {
        self.timeout = seconds;
        self
    }
    pub fn handler<F, Fut>(mut self, run: F) -> Self
    where
        F: Fn(Value, EffectContext) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = std::result::Result<Value, EffectError>> + Send + 'static,
    {
        self.handler = Some(Arc::new(move |args, ctx| Box::pin(run(args, ctx))));
        self
    }
    pub fn definition(&self) -> Value {
        let mut declared = json!({"kind": "effect", "name": self.name, "version": self.version, "description": self.description,
            "input_schema": self.input_schema, "output_schema": null, "policy": {"kind": self.policy, "timeout": self.timeout},
            "workspace": self.workspace});
        declared["digest"] = json!(format!("sha256:{}", digest(&declared)));
        declared
    }
}

// ---- agents ----------------------------------------------------------------------------------

type StateFn = Arc<dyn Fn(Context, Data) -> BoxFuture<Result<(Outcome, Data)>> + Send + Sync>;

/// An agent: a named state machine whose states run in this worker.
#[derive(Clone)]
pub struct Agent {
    pub name: String,
    pub version: String,
    start: Option<String>,
    order: Vec<String>,
    states: HashMap<String, StateFn>,
    requires: Data,
    optional: Data,
    spawns: Vec<String>,
    workspace: String,
    input_schema: Value,
    description: String,
}

impl Agent {
    pub fn new(name: &str, version: &str) -> Agent {
        Agent {
            name: name.into(),
            version: version.into(),
            start: None,
            order: vec![],
            states: HashMap::new(),
            requires: Map::new(),
            optional: Map::new(),
            spawns: vec![],
            workspace: "optional".into(),
            input_schema: Value::Null,
            description: String::new(),
        }
    }
    pub fn start(mut self, state: &str) -> Self {
        self.start = Some(state.into());
        self
    }
    /// An effect this agent calls, by version range (`^1`, `*`).
    pub fn requires(mut self, effect: &str, range: &str) -> Self {
        self.requires.insert(effect.into(), json!(range));
        self
    }
    pub fn optional(mut self, effect: &str, range: &str) -> Self {
        self.optional.insert(effect.into(), json!(range));
        self
    }
    pub fn spawns<I: IntoIterator<Item = S>, S: Into<String>>(mut self, agents: I) -> Self {
        self.spawns = agents.into_iter().map(Into::into).collect();
        self
    }
    /// none, optional, read or write.
    pub fn workspace(mut self, mode: &str) -> Self {
        self.workspace = mode.into();
        self
    }
    pub fn input_schema(mut self, schema: Value) -> Self {
        self.input_schema = schema;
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
    pub fn definition(&self) -> Value {
        let start = self.start.clone().or_else(|| self.order.first().cloned()).unwrap_or_default();
        let mut states = vec![start.clone()];
        states.extend(self.order.iter().filter(|s| **s != start).cloned());
        let mut declared = json!({"kind": "agent", "name": self.name, "version": self.version, "description": self.description,
            "states": states, "start": start, "requires": self.requires, "optional": self.optional, "spawns": self.spawns,
            "workspace": self.workspace, "input_schema": self.input_schema});
        declared["digest"] = json!(format!("sha256:{}", digest(&declared)));
        declared
    }
}

// ---- the engine connection -------------------------------------------------------------------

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
    async fn send(&self, method: reqwest::Method, path: &str, body: Option<&Value>, headers: &[(&str, &str)]) -> Result<Answer> {
        let mut last = None;
        for attempt in 0..5u32 {
            let mut request = self.client.request(method.clone(), format!("{}{path}", self.url));
            if let Some(token) = &self.token {
                request = request.bearer_auth(token);
            }
            for (k, v) in headers {
                request = request.header(*k, *v);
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

    async fn json(&self, method: reqwest::Method, path: &str, body: Option<&Value>, headers: &[(&str, &str)]) -> Result<Value> {
        let answer = self.send(method.clone(), path, body, headers).await?;
        if answer.status >= 400 {
            return Err(format!("{method} {path}: {} {}", answer.status, answer.body).into());
        }
        Ok(answer.body)
    }
}

// ---- the context a state gets ----------------------------------------------------------------

struct Shared {
    task: Value,
    http: Http,
    unavailable_wait: f64,
    signals: Mutex<Vec<Value>>,
    notes: Mutex<Data>,
    signals_seen: AtomicUsize,
    counts: Mutex<HashMap<String, u64>>,
}

/// What a state works with. Cloning it is cheap (it is shared).
#[derive(Clone)]
pub struct Context {
    inner: Arc<Shared>,
    pub run_id: String,
    pub agent_id: String,
    pub name: Option<String>,
    pub state: String,
    pub step: i64,
    pub input: Value,
    pub woke: Value,
    /// Description, input schema and policy of each effect this agent resolved.
    pub specs: Data,
    pub workspace: Value,
}

impl Context {
    fn new(task: Value, http: Http, unavailable_wait: f64) -> Context {
        Context {
            run_id: task["run_id"].as_str().unwrap_or("").into(),
            agent_id: task["agent_id"].as_str().unwrap_or("").into(),
            name: task["name"].as_str().map(String::from),
            state: task["state"].as_str().unwrap_or("").into(),
            step: task["step"].as_i64().unwrap_or(0),
            input: task.get("input").cloned().unwrap_or(json!({})),
            woke: task.get("wake").cloned().unwrap_or(Value::Null),
            specs: task["specs"].as_object().cloned().unwrap_or_default(),
            workspace: task.get("workspace").cloned().unwrap_or(Value::Null),
            inner: Arc::new(Shared {
                task,
                http,
                unavailable_wait,
                signals: Mutex::new(vec![]),
                notes: Mutex::new(Map::new()),
                signals_seen: AtomicUsize::new(0),
                counts: Mutex::new(HashMap::new()),
            }),
        }
    }

    async fn attempt(&self, method: reqwest::Method, path: &str, body: Option<&Value>) -> Result<Value> {
        let credential = self.inner.task["credential"].as_str().unwrap_or("").to_string();
        let base = format!("/v2/attempts/{}", self.inner.task["attempt_id"].as_str().unwrap_or(""));
        self.inner.http.json(method, &format!("{base}/{path}"), body, &[(CREDENTIAL, &credential)]).await
    }

    /// Messages sent to this agent; reading them marks them seen when the step commits.
    pub fn mailbox(&self) -> Vec<Value> {
        let mailbox = self.inner.task["mailbox"].as_array().cloned().unwrap_or_default();
        self.inner.signals_seen.store(mailbox.len(), Ordering::SeqCst);
        mailbox
    }

    /// Send a signal at commit: STOP, CONT, TERM, KILL, or a message (`message`).
    pub fn signal(&self, agent_id: &str, signal: &str, message: Option<Value>) {
        let sig = match message {
            Some(m) => json!(["USR", m]),
            None => json!(signal),
        };
        self.inner.signals.lock().unwrap().push(json!([agent_id, sig]));
    }

    pub fn note(&self, key: &str, value: Value) {
        self.inner.notes.lock().unwrap().insert(key.into(), value);
    }

    /// Call an effect this agent requires (the n-th call of an effect in a state is its own request).
    pub async fn effect(&self, name: &str, arguments: Value) -> Result<Value> {
        self.effect_with(name, arguments, None, None).await
    }

    /// Call an effect: `key` names the request across steps, `call` names it within the state.
    pub async fn effect_with(&self, name: &str, arguments: Value, key: Option<&str>, call: Option<&str>) -> Result<Value> {
        let mut body = json!({"effect": name, "digest": digest(&arguments)});
        if let Some(key) = key {
            body["key"] = json!(key);
        } else {
            let call = match call {
                Some(c) => c.to_string(),
                None => {
                    let mut counts = self.inner.counts.lock().unwrap();
                    let n = counts.entry(name.to_string()).or_insert(0);
                    *n += 1;
                    format!("{name}#{n}")
                }
            };
            body["call_name"] = json!(call);
        }
        let give_up = Instant::now() + Duration::from_secs_f64(self.inner.unavailable_wait);
        let mut asked = 0;
        loop {
            let mut request = body.clone();
            request["operation"] = json!(op());
            let decision = self.attempt(reqwest::Method::POST, "invocations", Some(&request)).await?;
            let reason = decision["reason"].as_str().unwrap_or("").to_string();
            match decision["decision"].as_str().unwrap_or("") {
                "recorded" => return self.result(&decision["read"]).await,
                "invoke" => match self.send(decision, &arguments).await {
                    Err(e) if is_indeterminate(&e) && asked < 2 => asked += 1, // the journal decides: resend or block
                    Err(e) => return Err(e),
                    Ok(Some(value)) => return Ok(value),
                    Ok(None) if Instant::now() < give_up => tokio::time::sleep(Duration::from_millis(250)).await,
                    Ok(None) => return Err(Box::new(EffectError::new("unavailable", format!("no reachable worker serves {name}")))),
                },
                "pending" => match self.settled(decision["invocation_id"].as_str().unwrap_or(""), None).await {
                    Err(e) if is_indeterminate(&e) && asked < 2 => asked += 1,
                    other => return other,
                },
                "blocked" => return Err(Box::new(EffectError::new("blocked", reason))),
                "unavailable" if Instant::now() < give_up => tokio::time::sleep(Duration::from_millis(250)).await,
                other => return Err(Box::new(EffectError::new(if other.is_empty() { "refused" } else { other }, reason))),
            }
        }
    }

    async fn result(&self, grant: &Value) -> Result<Value> {
        let data = get_object(&self.inner.http.client, grant).await?;
        let value: Value = serde_json::from_slice(&data)?;
        Ok(value["result"].clone())
    }

    /// The result, or None when the invocation was not sent and no other worker is reachable now.
    async fn send(&self, mut decision: Value, arguments: &Value) -> Result<Option<Value>> {
        for _ in 0..8 {
            let inv = decision["invocation_id"].as_str().unwrap_or("").to_string();
            let timeout = (decision["expires"].as_f64().unwrap_or(now() + 60.0) - now()).max(1.0);
            let body = json!({"token": decision["token"], "arguments": arguments});
            match invoke(&self.inner.http.client, &decision["connectivity"], &body, timeout).await {
                Err(Sent::Not) => {
                    decision = self.attempt(reqwest::Method::POST, &format!("invocations/{inv}/unreachable"), Some(&json!({}))).await?;
                    if decision["decision"] != "invoke" {
                        return Ok(None);
                    }
                }
                Err(Sent::Maybe) => return self.settled(&inv, None).await.map(Some),
                Ok(answer) => return self.settled(&inv, Some(answer)).await.map(Some),
            }
        }
        Ok(None)
    }

    async fn settled(&self, inv: &str, answer: Option<Answer>) -> Result<Value> {
        loop {
            let status = self.inner.http.json(reqwest::Method::GET, &format!("/v2/invocations/{inv}"), None, &[]).await?;
            match status["status"].as_str().unwrap_or("") {
                "completed" => {
                    if let Some(a) = &answer {
                        if a.status == 200 && a.body["sha256"] == status["sha256"] {
                            return Ok(a.body["result"].clone());
                        }
                    }
                    return self.result(&status["read"]).await;
                }
                "failed" => {
                    let e = &status["error"];
                    let mut error = EffectError::new(e["class"].as_str().unwrap_or("failed"), e["message"].as_str().unwrap_or("the effect failed"));
                    error.details = e["details"].clone();
                    return Err(Box::new(error));
                }
                "indeterminate" => return Err(Box::new(EffectError::new("indeterminate", format!("invocation {inv} has an unknown outcome")))),
                _ => {}
            }
            if let Some(a) = &answer {
                if [400, 403, 404].contains(&a.status) {
                    let e = &a.body["error"];
                    return Err(Box::new(EffectError::new(e["class"].as_str().unwrap_or("refused"), e["message"].as_str().unwrap_or("refused"))));
                }
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    /// Publish an artifact (JSON) at commit; returns its reference.
    pub async fn publish(&self, kind: &str, payload: &Value) -> Result<String> {
        let data = canonical(payload).into_bytes();
        let sha = sha256(&data);
        let found = self.attempt(reqwest::Method::POST, "artifacts", Some(&json!({"operation": op(), "kind": kind, "sha256": sha}))).await?;
        put_object(&self.inner.http.client, &found["write"], &data).await?;
        let reference = found["ref"].as_str().unwrap_or("").to_string();
        let stage = json!({"operation": op(), "kind": kind, "ref": reference, "sha256": sha, "summary": {}});
        self.attempt(reqwest::Method::POST, "artifacts", Some(&stage)).await?;
        Ok(reference)
    }

    /// An artifact published in this run (`by` a child's name or agent id when several did), as JSON.
    pub async fn read(&self, kind: &str, by: Option<&str>) -> Result<Value> {
        let path = match by {
            Some(b) => format!("artifacts/{}?by={}", uri_encode(kind), uri_encode(b)),
            None => format!("artifacts/{}", uri_encode(kind)),
        };
        let found = self.attempt(reqwest::Method::GET, &path, None).await?;
        let data = get_object(&self.inner.http.client, &found["read"]).await?;
        Ok(serde_json::from_slice(&data)?)
    }

    /// This agent's children: name, id, status, view, result.
    pub async fn children(&self) -> Result<Vec<Value>> {
        Ok(self.attempt(reqwest::Method::GET, "children", None).await?.as_array().cloned().unwrap_or_default())
    }
}

// ---- the data plane --------------------------------------------------------------------------

enum Sent {
    /// Nothing was sent: another worker may be tried.
    Not,
    /// It may have been received.
    Maybe,
}

async fn invoke(http: &reqwest::Client, connectivity: &Value, body: &Value, timeout: f64) -> std::result::Result<Answer, Sent> {
    if connectivity["kind"] == "ipc" {
        return invoke_ipc(connectivity["path"].as_str().unwrap_or(""), body, timeout).await;
    }
    let url = format!("{}/invoke", connectivity["url"].as_str().unwrap_or("").trim_end_matches('/'));
    match http.post(url).json(body).timeout(Duration::from_secs_f64(timeout)).send().await {
        Ok(res) => {
            let status = res.status().as_u16();
            let body = res.json().await.unwrap_or(Value::Null);
            Ok(Answer { status, body })
        }
        Err(e) if e.is_connect() => Err(Sent::Not),
        Err(_) => Err(Sent::Maybe),
    }
}

#[cfg(unix)]
async fn invoke_ipc(path: &str, body: &Value, timeout: f64) -> std::result::Result<Answer, Sent> {
    let mut stream = tokio::net::UnixStream::connect(path).await.map_err(|_| Sent::Not)?;
    let text = body.to_string();
    let request = format!("POST /invoke HTTP/1.1\r\nhost: ipc\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{text}", text.len());
    let exchange = async {
        stream.write_all(request.as_bytes()).await?;
        let mut raw = vec![];
        stream.read_to_end(&mut raw).await?;
        Ok::<_, std::io::Error>(raw)
    };
    let raw = tokio::time::timeout(Duration::from_secs_f64(timeout), exchange).await.map_err(|_| Sent::Maybe)?.map_err(|_| Sent::Maybe)?;
    let text = String::from_utf8_lossy(&raw);
    let (head, rest) = text.split_once("\r\n\r\n").ok_or(Sent::Maybe)?;
    let status = head.split(' ').nth(1).and_then(|s| s.parse().ok()).unwrap_or(0);
    Ok(Answer { status, body: serde_json::from_str(rest).unwrap_or(Value::Null) })
}

#[cfg(not(unix))]
async fn invoke_ipc(_path: &str, _body: &Value, _timeout: f64) -> std::result::Result<Answer, Sent> {
    Err(Sent::Not)
}

async fn serve_connection<S>(stream: S, worker: Arc<Inner>)
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
{
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    if reader.read_line(&mut line).await.is_err() {
        return;
    }
    let mut parts = line.split_whitespace();
    let (method, path) = (parts.next().unwrap_or("").to_string(), parts.next().unwrap_or("").to_string());
    let mut length = 0usize;
    loop {
        let mut header = String::new();
        if reader.read_line(&mut header).await.unwrap_or(0) == 0 || header == "\r\n" {
            break;
        }
        if let Some((k, v)) = header.split_once(':') {
            if k.trim().eq_ignore_ascii_case("content-length") {
                length = v.trim().parse().unwrap_or(0);
            }
        }
    }
    let mut raw = vec![0u8; length.min(64 * 1024 * 1024)];
    if reader.read_exact(&mut raw).await.is_err() {
        return;
    }
    let (status, answer) = if method == "POST" && path.trim_end_matches('/') == "/invoke" {
        match serde_json::from_slice::<Value>(&raw) {
            Ok(body) => worker.handle(body).await,
            Err(_) => (400, json!({"error": {"class": "invalid", "message": "not JSON"}})),
        }
    } else {
        (404, json!({"error": {"class": "invalid", "message": format!("no route {method} {path}")}}))
    };
    let text = answer.to_string();
    let reply = format!("HTTP/1.1 {status} Status\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{text}", text.len());
    let mut stream = reader.into_inner();
    let _ = stream.write_all(reply.as_bytes()).await;
    let _ = stream.shutdown().await;
}

// ---- the worker ------------------------------------------------------------------------------

type Inflight = tokio::sync::Mutex<HashMap<String, Arc<tokio::sync::OnceCell<(u16, Value)>>>>;

struct Inner {
    http: Http,
    agents: HashMap<(String, String), Agent>,
    effects: HashMap<(String, String), Effect>,
    session: Mutex<Option<String>>,
    invocation_key: Mutex<String>,
    heartbeat: Mutex<f64>,
    running: AtomicBool,
    unavailable_wait: f64,
    inflight: Inflight,
    steps: AtomicUsize,
}

impl Inner {
    fn session(&self) -> String {
        self.session.lock().unwrap().clone().unwrap_or_default()
    }

    async fn handle(self: &Arc<Self>, body: Value) -> (u16, Value) {
        let key = self.invocation_key.lock().unwrap().clone();
        let claims = match verify_token(&key, body["token"].as_str().unwrap_or("")) {
            Ok(c) => c,
            Err(e) => return (403, json!({"error": {"class": "refused", "message": e}})),
        };
        let args = body.get("arguments").cloned().unwrap_or(json!({}));
        if claims["digest"].as_str() != Some(digest(&args).as_str()) {
            return (403, json!({"error": {"class": "refused", "message": "the arguments are not the ones authorized"}}));
        }
        let id = (claims["effect"].as_str().unwrap_or("").to_string(), claims["version"].as_str().unwrap_or("").to_string());
        let Some(effect) = self.effects.get(&id).cloned() else {
            return (404, json!({"error": {"class": "refused", "message": format!("{} {} is not served here", id.0, id.1)}}));
        };
        let inv = claims["inv"].as_str().unwrap_or("").to_string();
        let cell = self.inflight.lock().await.entry(inv.clone()).or_insert_with(|| Arc::new(tokio::sync::OnceCell::new())).clone();
        let me = self.clone();
        let answer = cell.get_or_init(|| async move { me.carry_out(effect, claims, args).await }).await.clone();
        self.inflight.lock().await.remove(&inv);
        answer
    }

    async fn carry_out(&self, effect: Effect, claims: Value, args: Value) -> (u16, Value) {
        let inv = claims["inv"].as_str().unwrap_or("").to_string();
        for required in effect.input_schema["required"].as_array().cloned().unwrap_or_default() {
            if let Some(k) = required.as_str() {
                if args.get(k).is_none() {
                    let error = json!({"class": "invalid", "message": format!("'{k}' is required")});
                    self.report(&inv, json!({"outcome": "failed", "error": error})).await;
                    return (422, json!({"error": error}));
                }
            }
        }
        let workspace = claims.get("grant").filter(|g| !g.is_null()).map(|g| Workspace {
            grant: g.clone(),
            id: g["workspace"].as_str().unwrap_or("").into(),
            access: g["access"].as_str().unwrap_or("read").into(),
            http: self.http.client.clone(),
        });
        let ctx = EffectContext {
            invocation: inv.clone(),
            effect: effect.name.clone(),
            version: effect.version.clone(),
            key: claims["key"].as_str().unwrap_or("").into(),
            run: claims["run"].as_str().unwrap_or("").into(),
            agent: claims["agent"].as_str().unwrap_or("").into(),
            policy: claims["policy"].clone(),
            workspace,
        };
        let Some(handler) = effect.handler.clone() else {
            return (500, json!({"error": {"class": "failed", "message": "the effect has no handler"}}));
        };
        let result = match tokio::time::timeout(Duration::from_secs_f64(effect.timeout), handler(args, ctx)).await {
            Ok(Ok(v)) => v,
            Ok(Err(e)) => {
                let outcome = if e.kind == "indeterminate" { "unknown" } else { "failed" };
                self.report(&inv, json!({"outcome": outcome, "error": e.to_json()})).await;
                return (422, json!({"error": e.to_json()}));
            }
            Err(_) => {
                let error = json!({"class": "timeout", "message": format!("{} took longer than {}s", effect.name, effect.timeout)});
                self.report(&inv, json!({"outcome": "unknown", "error": error})).await;
                return (504, json!({"error": error}));
            }
        };
        let data = json!({"result": result}).to_string().into_bytes();
        if let Err(e) = put_object(&self.http.client, &claims["result"], &data).await {
            let error = json!({"class": "indeterminate", "message": format!("the result could not be stored: {e}")});
            self.report(&inv, json!({"outcome": "unknown", "error": error})).await;
            return (503, json!({"error": error}));
        }
        let sha = sha256(&data);
        let reference = format!("results/{}/{inv}.json", claims["run"].as_str().unwrap_or(""));
        if !self.report(&inv, json!({"outcome": "completed", "result_ref": reference, "sha256": sha})).await {
            return (503, json!({"error": {"class": "indeterminate", "message": "the engine did not take the report"}}));
        }
        (200, json!({"result": result, "result_ref": reference, "sha256": sha}))
    }

    async fn report(&self, inv: &str, mut body: Value) -> bool {
        body["operation"] = json!(op());
        let session = self.session();
        match self.http.send(reqwest::Method::POST, &format!("/v2/invocations/{inv}/report"), Some(&body), &[(SESSION, &session)]).await {
            Ok(answer) => answer.status < 400,
            Err(_) => false,
        }
    }

    async fn run_task(&self, task: Value) {
        let id = (task["type"].as_str().unwrap_or("").to_string(), task["version"].as_str().unwrap_or("").to_string());
        let ctx = Context::new(task.clone(), self.http.clone(), self.unavailable_wait);
        let data = task["data"].as_object().cloned().unwrap_or_default();
        let (outcome, spawns, data) = match self.agents.get(&id) {
            None => (json!({"fault": format!("this worker has no {} {}", id.0, id.1)}), json!({}), data),
            Some(agent) => match agent.states.get(&ctx.state).cloned() {
                None => (json!({"fault": format!("{} has no state {}", agent.name, ctx.state)}), json!({}), data),
                Some(state) => match state(ctx.clone(), data.clone()).await {
                    Ok((Outcome::Goto { state, spawns }, data)) => {
                        if agent.states.contains_key(&state) {
                            (json!({"goto": state}), Value::Object(spawns), data)
                        } else {
                            (json!({"fault": format!("{}: the next state names no state: {state}", agent.name)}), json!({}), data)
                        }
                    }
                    Ok((Outcome::Finish(result), data)) => (json!({"finish": result}), json!({}), data),
                    Ok((Outcome::Wait { wait, then }, data)) => (json!({"wait": wait, "then": then}), json!({}), data),
                    Err(e) => (json!({"fault": e.to_string().chars().take(2000).collect::<String>()}), json!({}), data),
                },
            },
        };
        let signals = ctx.inner.signals.lock().unwrap().clone();
        let notes = ctx.inner.notes.lock().unwrap().clone();
        let body = json!({"operation": op(), "data": data, "outcome": outcome, "spawns": spawns, "signals": signals,
            "signals_seen": ctx.inner.signals_seen.load(Ordering::SeqCst), "notes": notes});
        let credential = task["credential"].as_str().unwrap_or("").to_string();
        let path = format!("/v2/attempts/{}/complete", task["attempt_id"].as_str().unwrap_or(""));
        let _ = self.http.send(reqwest::Method::POST, &path, Some(&body), &[(CREDENTIAL, &credential)]).await;
        self.steps.fetch_add(1, Ordering::SeqCst);
    }
}

/// A worker: runs agent states and serves effects for an engine.
pub struct Worker {
    url: String,
    token: Option<String>,
    worker_id: String,
    agents: Vec<Agent>,
    effects: Vec<Effect>,
    concurrency: usize,
    listen: String,
    advertise: Option<String>,
    ipc: Option<PathBuf>,
    poll_wait: f64,
}

/// A started worker; `stop` ends it.
pub struct Running {
    inner: Arc<Inner>,
    tasks: Vec<tokio::task::JoinHandle<()>>,
}

impl Running {
    pub fn session(&self) -> String {
        self.inner.session()
    }
    pub fn steps(&self) -> usize {
        self.inner.steps.load(Ordering::SeqCst)
    }
    pub async fn stop(self) {
        self.inner.running.store(false, Ordering::SeqCst);
        for t in &self.tasks {
            t.abort();
        }
        let session = self.inner.session();
        let _ = self.inner.http.send(reqwest::Method::DELETE, &format!("/v2/sessions/{session}"), None, &[]).await;
    }
}

impl Worker {
    pub fn new(url: &str) -> Worker {
        Worker {
            url: url.trim_end_matches('/').into(),
            token: std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty()),
            worker_id: format!("rust-{}-{}", std::process::id(), &op()[..4]),
            agents: vec![],
            effects: vec![],
            concurrency: 4,
            listen: "127.0.0.1:0".into(),
            advertise: None,
            ipc: None,
            poll_wait: 20.0,
        }
    }
    pub fn token(mut self, token: &str) -> Self {
        self.token = Some(token.into());
        self
    }
    pub fn worker_id(mut self, id: &str) -> Self {
        self.worker_id = id.into();
        self
    }
    pub fn agent(mut self, agent: Agent) -> Self {
        self.agents.push(agent);
        self
    }
    pub fn effect(mut self, effect: Effect) -> Self {
        self.effects.push(effect);
        self
    }
    pub fn concurrency(mut self, n: usize) -> Self {
        self.concurrency = n.max(1);
        self
    }
    /// The data-plane address for effects (`host:port`).
    pub fn listen(mut self, address: &str) -> Self {
        self.listen = address.into();
        self
    }
    /// The URL agent workers use to reach this worker's effects.
    pub fn advertise(mut self, url: &str) -> Self {
        self.advertise = Some(url.into());
        self
    }
    /// Serve effects on a Unix socket (agents on the same host).
    pub fn ipc(mut self, path: impl AsRef<Path>) -> Self {
        self.ipc = Some(path.as_ref().to_path_buf());
        self
    }
    pub fn poll_wait(mut self, seconds: f64) -> Self {
        self.poll_wait = seconds;
        self
    }

    fn accept<L>(inner: Arc<Inner>, listener: L) -> tokio::task::JoinHandle<()>
    where
        L: Listener + Send + 'static,
    {
        tokio::spawn(async move {
            let mut listener = listener;
            while let Some(stream) = listener.next().await {
                tokio::spawn(stream.serve(inner.clone()));
            }
        })
    }

    /// Open the session and start serving; the returned handle stops it.
    pub async fn start(self) -> Result<Running> {
        let http = Http { url: self.url.clone(), token: self.token.clone(), client: reqwest::Client::new() };
        let inner = Arc::new(Inner {
            http,
            agents: self.agents.iter().map(|a| ((a.name.clone(), a.version.clone()), a.clone())).collect(),
            effects: self.effects.iter().map(|e| ((e.name.clone(), e.version.clone()), e.clone())).collect(),
            session: Mutex::new(None),
            invocation_key: Mutex::new(String::new()),
            heartbeat: Mutex::new(5.0),
            running: AtomicBool::new(true),
            unavailable_wait: 10.0,
            inflight: tokio::sync::Mutex::new(HashMap::new()),
            steps: AtomicUsize::new(0),
        });
        let mut tasks = vec![];
        let mut connectivity = Value::Null;
        if !self.effects.is_empty() {
            match &self.ipc {
                #[cfg(unix)]
                Some(path) => {
                    let _ = std::fs::remove_file(path);
                    tasks.push(Self::accept(inner.clone(), tokio::net::UnixListener::bind(path)?));
                    connectivity = json!({"kind": "ipc", "path": path, "host": hostname()});
                }
                _ => {
                    let listener = tokio::net::TcpListener::bind(&self.listen).await?;
                    let bound = listener.local_addr()?;
                    tasks.push(Self::accept(inner.clone(), listener));
                    connectivity = json!({"kind": "http", "url": self.advertise.clone().unwrap_or(format!("http://{bound}"))});
                }
            }
        }
        let hello = json!({
            "worker_id": self.worker_id, "language": "rust", "sdk": SDK, "sdk_version": SDK_VERSION, "protocol": [PROTOCOL],
            "host": hostname(), "connectivity": connectivity,
            "agents": self.agents.iter().map(Agent::definition).collect::<Vec<_>>(),
            "effects": self.effects.iter().map(Effect::definition).collect::<Vec<_>>(),
        });
        open_session(&inner, &hello).await?;
        let me = inner.clone();
        tasks.push(tokio::spawn(async move {
            while me.running.load(Ordering::SeqCst) {
                let beat = *me.heartbeat.lock().unwrap();
                tokio::time::sleep(Duration::from_secs_f64(beat)).await;
                let session = me.session();
                if let Ok(answer) = me.http.send(reqwest::Method::POST, &format!("/v2/sessions/{session}/beat"), None, &[]).await {
                    if answer.status == 404 {
                        let _ = open_session(&me, &hello).await;
                    }
                }
            }
        }));
        if !self.agents.is_empty() {
            for _ in 0..self.concurrency {
                let me = inner.clone();
                let wait = self.poll_wait;
                tasks.push(tokio::spawn(async move {
                    while me.running.load(Ordering::SeqCst) {
                        let session = me.session();
                        let poll = json!({"operation": op(), "wait": wait});
                        match me.http.send(reqwest::Method::POST, &format!("/v2/sessions/{session}/poll"), Some(&poll), &[]).await {
                            Ok(answer) if answer.status == 200 => me.run_task(answer.body).await,
                            Ok(answer) if answer.status == 204 => {}
                            _ => tokio::time::sleep(Duration::from_millis(500)).await,
                        }
                    }
                }));
            }
        }
        Ok(Running { inner, tasks })
    }

    /// Serve until the process is interrupted.
    pub async fn run(self) -> Result<()> {
        let running = self.start().await?;
        let _ = tokio::signal::ctrl_c().await;
        running.stop().await;
        Ok(())
    }
}

/// A data-plane listener (TCP or Unix socket).
trait Listener {
    fn next(&mut self) -> impl Future<Output = Option<Stream>> + Send;
}

enum Stream {
    Tcp(tokio::net::TcpStream),
    #[cfg(unix)]
    Unix(tokio::net::UnixStream),
}

impl Stream {
    async fn serve(self, inner: Arc<Inner>) {
        match self {
            Stream::Tcp(s) => serve_connection(s, inner).await,
            #[cfg(unix)]
            Stream::Unix(s) => serve_connection(s, inner).await,
        }
    }
}

impl Listener for tokio::net::TcpListener {
    async fn next(&mut self) -> Option<Stream> {
        self.accept().await.ok().map(|(s, _)| Stream::Tcp(s))
    }
}

#[cfg(unix)]
impl Listener for tokio::net::UnixListener {
    async fn next(&mut self) -> Option<Stream> {
        self.accept().await.ok().map(|(s, _)| Stream::Unix(s))
    }
}

async fn open_session(inner: &Arc<Inner>, definitions: &Value) -> Result<()> {
    let hello = inner.http.json(reqwest::Method::POST, "/v2/sessions", Some(definitions), &[]).await?;
    if hello["refused"].as_array().is_some_and(|r| !r.is_empty()) {
        return Err(format!("the engine refused definitions: {}", hello["refused"]).into());
    }
    *inner.session.lock().unwrap() = hello["session_id"].as_str().map(String::from);
    *inner.invocation_key.lock().unwrap() = hello["invocation_key"].as_str().unwrap_or("").to_string();
    *inner.heartbeat.lock().unwrap() = hello["heartbeat"].as_f64().unwrap_or(5.0);
    Ok(())
}

fn hostname() -> String {
    std::env::var("HOSTNAME")
        .ok()
        .or_else(|| std::fs::read_to_string("/etc/hostname").ok().map(|h| h.trim().to_string()))
        .unwrap_or_else(|| "localhost".into())
}

// ---- the management API ----------------------------------------------------------------------

/// The engine's management API, for starting and following runs from Rust.
#[derive(Clone)]
pub struct Client {
    http: Http,
}

impl Client {
    pub fn new(url: &str) -> Client {
        let token = std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty());
        Client { http: Http { url: url.trim_end_matches('/').into(), token, client: reqwest::Client::new() } }
    }
    pub fn token(mut self, token: &str) -> Self {
        self.http.token = Some(token.into());
        self
    }
    pub async fn start(&self, agent: &str, input: Value, run: Option<&str>) -> Result<Value> {
        let mut body = json!({"agent": agent, "input": input});
        if let Some(run) = run {
            body["run"] = json!(run);
        }
        self.http.json(reqwest::Method::POST, "/api/runs", Some(&body), &[]).await
    }
    pub async fn run(&self, id: &str) -> Result<Value> {
        self.http.json(reqwest::Method::GET, &format!("/api/runs/{}", uri_encode(id)), None, &[]).await
    }
    pub async fn questions(&self, run: Option<&str>) -> Result<Vec<Value>> {
        let path = run.map(|r| format!("/api/questions?run={}", uri_encode(r))).unwrap_or("/api/questions".into());
        Ok(self.http.json(reqwest::Method::GET, &path, None, &[]).await?.as_array().cloned().unwrap_or_default())
    }
    pub async fn answer(&self, question_id: &str, answer: Value) -> Result<()> {
        self.http.json(reqwest::Method::POST, &format!("/api/questions/{question_id}/answer"), Some(&json!({"answer": answer})), &[]).await?;
        Ok(())
    }
    /// The run once it ends, or once it waits on a person or an operator.
    pub async fn wait(&self, id: &str, timeout: Duration) -> Result<Value> {
        let deadline = Instant::now() + timeout;
        loop {
            let row = self.run(id).await?;
            let mut kinds: Vec<String> = vec![];
            let tree = row["tree"].as_array().cloned().unwrap_or_default();
            for r in std::iter::once(&row).chain(tree.iter()) {
                for x in r["reasons"].as_array().cloned().unwrap_or_default() {
                    kinds.push(x["kind"].as_str().unwrap_or("").into());
                }
            }
            let ended = ["succeeded", "terminated"].contains(&row["status"].as_str().unwrap_or(""));
            if ended || kinds.iter().any(|k| k == "fault" || k == "answer") {
                return Ok(row);
            }
            if Instant::now() > deadline {
                return Err(format!("{id} is still {}", row["view"]).into());
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_json_matches_the_other_sdks() {
        assert_eq!(canonical(&json!({"b": [2.0, 0.5, "é"], "a": 1})), r#"{"a":1,"b":[2,0.5,"é"]}"#);
    }

    #[test]
    fn tokens_are_checked() {
        let body = B64.encode(json!({"inv": "i", "exp": now() + 60.0}).to_string());
        let mut mac = Hmac::<Sha256>::new_from_slice(b"k").unwrap();
        mac.update(body.as_bytes());
        let token = format!("{body}.{}", B64.encode(mac.finalize().into_bytes()));
        assert_eq!(verify_token("k", &token).unwrap()["inv"], "i");
        assert!(verify_token("other", &token).is_err());
    }

    #[test]
    fn dates_are_utc_civil_dates() {
        assert_eq!(amz_date(0), ("19700101".into(), "19700101T000000Z".into()));
        assert_eq!(amz_date(1_709_210_096), ("20240229".into(), "20240229T123456Z".into()));
    }
}
