//! The worker: runs agent states and serves effects for an engine (worker protocol `/v3`).
//!
//! ```no_run
//! # async fn run(agent: entelia_sdk::AgentDef, effect: entelia_sdk::EffectDef) -> entelia_sdk::Result<()> {
//! entelia_sdk::Worker::new("http://127.0.0.1:8080").agent(agent).effect(effect).run().await
//! # }
//! ```
//!
//! It takes three kinds of task: a **step** (run a state's handler on the run's frozen snapshot and
//! report the transition it returns), an **invoke** (run an effect, write its result through the
//! granted object, report it by reference), a **reconcile** (ask an effect's provider what became
//! of a key). Heartbeats renew the leases of what is running and carry cancellations. Reports are
//! retried with the same body until the engine answers; a repeat is answered with the first answer.
//!
//! The worker decides nothing: the engine validates every transition and owns every state.

use crate::agent::AgentDef;
use crate::context::{Context, TransitionError};
use crate::effect::{EffectContext, EffectDef, EffectError, Reconciled};
use crate::protocol::{canonical, get_object, operation, put_object, sha256, Workspace};
use crate::Result;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

pub const PROTOCOL: &str = "3";
pub const SDK: &str = "entelia-rust";
pub const SDK_VERSION: &str = env!("CARGO_PKG_VERSION");

/// The longest fault message reported to the engine.
const FAULT_LIMIT: usize = 4000;

fn lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

fn warn(message: impl std::fmt::Display) {
    eprintln!("entelia worker: {message}");
}

fn panic_message(e: tokio::task::JoinError) -> String {
    match e.try_into_panic() {
        Ok(p) => p.downcast_ref::<&str>().map(|s| s.to_string()).or_else(|| p.downcast_ref::<String>().cloned()).unwrap_or_else(|| "a panic".into()),
        Err(e) => e.to_string(),
    }
}

/// A worker: the agents and effects it serves, and how it talks to the engine.
pub struct Worker {
    url: String,
    token: Option<String>,
    worker_id: String,
    agents: Vec<AgentDef>,
    effects: Vec<EffectDef>,
    steps: usize,
    invocations: usize,
    publish: bool,
    poll_wait: f64,
}

struct Inner {
    http: reqwest::Client,
    url: String,
    token: Option<String>,
    agents: HashMap<String, AgentDef>,
    effects: HashMap<String, EffectDef>,
    hello: Value,
    poll_wait: f64,
    session: Mutex<String>,
    heartbeat: Mutex<f64>,
    reopening: tokio::sync::Mutex<()>,
    running: Mutex<HashMap<String, Value>>,
    cancel: Mutex<HashMap<String, Arc<AtomicBool>>>,
    stopping: AtomicBool,
    /// While stopping: when reports stop being retried.
    give_up_at: Mutex<Option<Instant>>,
    inflight: AtomicUsize,
    done: AtomicUsize,
}

/// A started worker; `stop` ends it.
pub struct Running {
    inner: Arc<Inner>,
    beat: tokio::task::JoinHandle<()>,
    loops: Vec<tokio::task::JoinHandle<()>>,
}

impl Worker {
    pub fn new(url: &str) -> Worker {
        Worker {
            url: url.trim_end_matches('/').into(),
            token: std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty()),
            worker_id: format!("rust-{}-{}", std::process::id(), &operation()[..4]),
            agents: vec![],
            effects: vec![],
            steps: 4,
            invocations: 16,
            publish: true,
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
    pub fn agent(mut self, agent: AgentDef) -> Self {
        self.agents.push(agent);
        self
    }
    pub fn effect(mut self, effect: EffectDef) -> Self {
        self.effects.push(effect);
        self
    }
    /// How many steps run at once (default 4).
    pub fn steps(mut self, n: usize) -> Self {
        self.steps = n.max(1);
        self
    }
    /// How many invocations run at once (default 16).
    pub fn invocations(mut self, n: usize) -> Self {
        self.invocations = n.max(1);
        self
    }
    /// Publish the definitions when the session opens (default true).
    pub fn publish(mut self, yes: bool) -> Self {
        self.publish = yes;
        self
    }
    /// How long a poll waits for tasks, in seconds (default 20).
    pub fn poll_wait(mut self, seconds: f64) -> Self {
        self.poll_wait = seconds;
        self
    }

    /// Open the session and start serving; the returned handle stops it.
    pub async fn start(self) -> Result<Running> {
        let mut publish = vec![];
        let mut serves = vec![];
        for a in &self.agents {
            let d = a.try_definition()?;
            serves.push(json!({"kind": "agent", "name": a.name, "version": a.version, "digest": a.digest()}));
            publish.push(d);
        }
        for e in &self.effects {
            e.check()?;
            serves.push(json!({"kind": "effect", "name": e.name, "version": e.version, "digest": e.digest()}));
            publish.push(e.definition());
        }
        if !self.publish {
            publish.clear();
        }
        let hello = json!({"protocol": [PROTOCOL], "worker_id": self.worker_id, "language": "rust", "sdk": SDK,
                           "sdk_version": SDK_VERSION, "publish": publish, "serves": serves});
        let inner = Arc::new(Inner {
            http: reqwest::Client::new(),
            url: self.url.clone(),
            token: self.token.clone(),
            agents: self.agents.iter().map(|a| (a.id(), a.clone())).collect(),
            effects: self.effects.iter().map(|e| (e.id(), e.clone())).collect(),
            hello,
            poll_wait: self.poll_wait,
            session: Mutex::new(String::new()),
            heartbeat: Mutex::new(10.0),
            reopening: tokio::sync::Mutex::new(()),
            running: Mutex::new(HashMap::new()),
            cancel: Mutex::new(HashMap::new()),
            stopping: AtomicBool::new(false),
            give_up_at: Mutex::new(None),
            inflight: AtomicUsize::new(0),
            done: AtomicUsize::new(0),
        });
        inner.open().await?;
        let beat = tokio::spawn(inner.clone().beat_loop());
        let mut loops = vec![];
        if !self.agents.is_empty() {
            loops.push(tokio::spawn(inner.clone().poll_loop(vec!["step"], self.steps)));
        }
        if !self.effects.is_empty() {
            loops.push(tokio::spawn(inner.clone().poll_loop(vec!["invoke", "reconcile"], self.invocations)));
        }
        Ok(Running { inner, beat, loops })
    }

    /// Serve until the process is interrupted (Ctrl-C) or terminated (SIGTERM, on unix), then
    /// stop gracefully.
    pub async fn run(self) -> Result<()> {
        let running = self.start().await?;
        #[cfg(unix)]
        {
            use tokio::signal::unix::{signal, SignalKind};
            match signal(SignalKind::terminate()) {
                Ok(mut term) => {
                    tokio::select! {
                        _ = tokio::signal::ctrl_c() => {}
                        _ = term.recv() => {}
                    }
                }
                Err(_) => {
                    let _ = tokio::signal::ctrl_c().await;
                }
            }
        }
        #[cfg(not(unix))]
        let _ = tokio::signal::ctrl_c().await;
        running.stop().await;
        Ok(())
    }
}

impl Running {
    /// The session the engine gave this worker.
    pub fn session(&self) -> String {
        lock(&self.inner.session).clone()
    }

    /// How many tasks this worker has handled.
    pub fn handled(&self) -> usize {
        self.inner.done.load(Ordering::SeqCst)
    }

    /// Stop taking tasks, let running ones finish (up to 30 seconds), close the session.
    pub async fn stop(self) {
        self.stop_within(Duration::from_secs(30)).await
    }

    /// Stop taking tasks; let running ones finish (up to `grace`) while heartbeats keep their
    /// leases and reports are still retried; then close the session.
    pub async fn stop_within(mut self, grace: Duration) {
        let deadline = Instant::now() + grace;
        *lock(&self.inner.give_up_at) = Some(deadline);
        self.inner.stopping.store(true, Ordering::SeqCst);
        for l in &self.loops {
            l.abort();
        }
        while self.inner.inflight.load(Ordering::SeqCst) > 0 && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        // the heartbeats went on while the tasks finished; now they end
        self.beat.abort();
        let _ = (&mut self.beat).await;
        let session = self.session();
        if session.is_empty() {
            return; // the engine forgot it, and no new one could be opened
        }
        let mut request = self.inner.http.delete(format!("{}/v3/sessions/{session}", self.inner.url)).timeout(Duration::from_secs(5));
        if let Some(t) = &self.inner.token {
            request = request.bearer_auth(t);
        }
        let _ = request.send().await;
    }
}

impl Inner {
    fn session(&self) -> String {
        lock(&self.session).clone()
    }

    fn stopping(&self) -> bool {
        self.stopping.load(Ordering::SeqCst)
    }

    /// Whether a report is past its last retry (only while stopping: after the grace deadline).
    fn given_up(&self) -> bool {
        lock(&self.give_up_at).is_some_and(|at| Instant::now() > at)
    }

    /// POST with retries on network errors and 5xx (the same body: the engine answers a repeat with
    /// its first answer). While stopping, retries go on until the grace deadline.
    async fn post(&self, path: &str, body: &Value, retry: bool) -> Result<(u16, Value)> {
        let mut delay = 0.2;
        loop {
            let mut request = self.http.post(format!("{}{path}", self.url)).json(body).timeout(Duration::from_secs_f64(self.poll_wait + 30.0));
            if let Some(t) = &self.token {
                request = request.bearer_auth(t);
            }
            let failure = match request.send().await {
                Ok(response) => {
                    let status = response.status().as_u16();
                    let text = response.text().await.unwrap_or_default();
                    if status >= 500 && retry {
                        let failure = format!("{status}: {}", text.chars().take(200).collect::<String>());
                        if self.given_up() {
                            return Err(failure.into());
                        }
                        failure
                    } else {
                        let body = if text.is_empty() { json!({}) } else { serde_json::from_str(&text).unwrap_or_else(|_| json!({"error": text})) };
                        return Ok((status, body));
                    }
                }
                Err(e) if !retry || self.given_up() => return Err(e.into()),
                Err(e) => e.to_string(),
            };
            warn(format!("engine unreachable ({failure}); retrying in {delay:.1}s"));
            tokio::time::sleep(Duration::from_secs_f64(delay)).await;
            delay = (delay * 2.0_f64).min(10.0);
        }
    }

    /// Open (or resume) the session.
    async fn open(&self) -> Result<()> {
        let mut body = self.hello.clone();
        let current = self.session();
        if !current.is_empty() {
            body["resume"] = json!(current);
        }
        let (status, ans) = self.post("/v3/sessions", &body, true).await?;
        if status >= 400 {
            return Err(format!("the engine refused the worker: {}", ans.get("error").unwrap_or(&ans)).into());
        }
        if ans["refused"].as_array().is_some_and(|r| !r.is_empty()) {
            return Err(format!("the engine refused to let this worker serve: {}", ans["refused"]).into());
        }
        *lock(&self.session) = ans["session"].as_str().unwrap_or("").to_string();
        *lock(&self.heartbeat) = ans["heartbeat"].as_f64().filter(|h| *h > 0.0).unwrap_or(10.0);
        Ok(())
    }

    /// The engine forgot session `seen`: open a new one, once however many loops notice (a loop
    /// that finds it already reopened does nothing). A failure is retried after a pause.
    async fn reopen(&self, seen: &str) {
        let _one = self.reopening.lock().await;
        if self.session() != seen {
            return; // another loop reopened it already
        }
        warn(format!("the engine forgot session {seen}; opening a new one"));
        lock(&self.session).clear();
        while !self.stopping() {
            match self.open().await {
                Ok(()) => return,
                Err(e) => {
                    warn(format!("cannot open a session: {e}; retrying in 5s"));
                    tokio::time::sleep(Duration::from_secs(5)).await;
                }
            }
        }
    }

    // heartbeats go on while stopping (running tasks keep their leases until they report); `stop`
    // ends this loop
    async fn beat_loop(self: Arc<Self>) {
        loop {
            let wait = *lock(&self.heartbeat);
            tokio::time::sleep(Duration::from_secs_f64(wait)).await;
            let session = self.session();
            let running: Vec<Value> = lock(&self.running).values().cloned().collect();
            let (status, ans) = match self.post(&format!("/v3/sessions/{session}/beat"), &json!({"running": running}), true).await {
                Ok(x) => x,
                Err(e) => {
                    warn(format!("heartbeat failed: {e}"));
                    continue;
                }
            };
            if status == 404 {
                self.reopen(&session).await;
                continue;
            }
            for c in ans["cancel"].as_array().into_iter().flatten() {
                if let Some(flag) = lock(&self.cancel).get(c["invocation"].as_str().unwrap_or("")) {
                    flag.store(true, Ordering::SeqCst);
                }
            }
            drop_leases(&mut lock(&self.running), &ans["drop"]);
        }
    }

    async fn poll_loop(self: Arc<Self>, kinds: Vec<&'static str>, size: usize) {
        let slots = Arc::new(Semaphore::new(size));
        while !self.stopping() {
            let Ok(one) = slots.clone().acquire_owned().await else { return };
            let mut permits: Vec<OwnedSemaphorePermit> = vec![one];
            while permits.len() < size {
                match slots.clone().try_acquire_owned() {
                    Ok(p) => permits.push(p),
                    Err(_) => break,
                }
            }
            let session = self.session();
            let body = json!({"operation": operation(), "wait": self.poll_wait, "max": permits.len(), "kinds": kinds});
            let (status, ans) = match self.post(&format!("/v3/sessions/{session}/poll"), &body, true).await {
                Ok(x) => x,
                Err(e) => {
                    // never let one poll end the loop
                    warn(format!("poll failed: {e}"));
                    drop(permits);
                    tokio::time::sleep(Duration::from_secs(1)).await;
                    continue;
                }
            };
            if status == 404 {
                drop(permits);
                self.reopen(&session).await;
                continue;
            }
            if status >= 400 {
                warn(format!("poll refused ({status}): {}", ans["error"]));
                drop(permits);
                tokio::time::sleep(Duration::from_secs(5)).await;
                continue;
            }
            for t in ans["tasks"].as_array().cloned().unwrap_or_default() {
                let permit = permits.pop();
                let me = self.clone();
                me.inflight.fetch_add(1, Ordering::SeqCst);
                tokio::spawn(async move {
                    let kind = t["kind"].as_str().unwrap_or("").to_string();
                    let outcome = match kind.as_str() {
                        "step" => me.step(t).await,
                        "invoke" => me.invoke(t).await,
                        "reconcile" => me.reconcile(t).await,
                        other => Err(format!("unknown task kind {other:?}").into()),
                    };
                    if let Err(e) = outcome {
                        warn(format!("task {kind} failed: {e}"));
                    }
                    me.done.fetch_add(1, Ordering::SeqCst);
                    me.inflight.fetch_sub(1, Ordering::SeqCst);
                    drop(permit);
                });
            }
        }
    }

    // ---- steps -------------------------------------------------------------------------------

    /// The snapshot's values stored by reference, fetched before the handler runs (it does no I/O).
    async fn values(&self, task: &Value) -> Result<HashMap<String, Value>> {
        let mut out = HashMap::new();
        for (pid, p) in task["snapshot"]["promises"].as_object().into_iter().flatten() {
            let read = &p["value"]["read"];
            if read.is_object() {
                let data = get_object(&self.http, read).await?;
                out.insert(pid.clone(), if data.is_empty() { Value::Null } else { serde_json::from_slice(&data)? });
            }
        }
        Ok(out)
    }

    async fn step(self: &Arc<Self>, t: Value) -> Result<()> {
        let run = t["run"].as_str().unwrap_or("").to_string();
        let key = format!("{run}|{}", t["agent"].as_str().unwrap_or(""));
        let mine = json!({"run": run, "agent": t["agent"], "ep": t["ep"], "credential": t["credential"]});
        lock(&self.running).insert(key.clone(), mine.clone());
        let result = self.run_step(&t, &key, &mine, &run).await;
        release(&mut lock(&self.running), &key, &mine);
        result
    }

    /// What the step's handler returns, or its fault: everything up to the outcome (fetching the
    /// values, finding the state, running the handler) is the step's, so a failure is reported.
    async fn outcome(&self, t: &Value) -> std::result::Result<Value, String> {
        let id = format!("{}@{}", t["definition"]["name"].as_str().unwrap_or(""), t["definition"]["version"].as_str().unwrap_or(""));
        let state_name = t["state"].as_str().unwrap_or("");
        let Some(agent) = self.agents.get(&id) else { return Err(format!("TransitionError: this worker does not serve {id}")) };
        let Some(handler) = agent.states.get(state_name).map(|s| s.handler.clone()) else {
            return Err(format!("TransitionError: {id} has no state {state_name}"));
        };
        let values = self.values(t).await.map_err(|e| format!("the snapshot's values could not be fetched: {e}"))?;
        let mut ctx = Context::new(t.clone(), values);
        // a plain handler runs off the runtime's threads, so heartbeats go on
        match tokio::task::spawn_blocking(move || handler(&mut ctx)).await {
            Ok(Ok(transition)) => Ok(transition.body),
            Ok(Err(e)) => Err(match e.downcast_ref::<TransitionError>() {
                Some(te) => format!("TransitionError: {te}"),
                None => e.to_string(),
            }),
            Err(e) => Err(format!("panic: {}", panic_message(e))),
        }
    }

    async fn run_step(&self, t: &Value, key: &str, mine: &Value, run: &str) -> Result<()> {
        let outcome = self.outcome(t).await.unwrap_or_else(|message| json!({"kind": "fault", "message": message.chars().take(FAULT_LIMIT).collect::<String>()}));
        if lock(&self.running).get(key) != Some(mine) {
            return Ok(()); // dropped by the engine while running
        }
        let body = json!({"agent": t["agent"], "step": t["step"], "ep": t["ep"], "credential": t["credential"], "outcome": outcome});
        let (status, ans) = self.post(&format!("/v3/runs/{run}/complete"), &body, true).await?;
        if status >= 400 {
            warn(format!("complete {run} {} refused: {}", t["agent"], ans["error"]));
        } else if ans["receipt"] == "invalid" {
            warn(format!("the engine refused the transition of {}: {}", t["agent"], ans["reason"]));
        }
        Ok(())
    }

    // ---- effects -----------------------------------------------------------------------------

    /// The context of an effect call; an unusable workspace grant is an error for the invocation.
    fn context(self: &Arc<Self>, t: &Value, cancelled: Arc<AtomicBool>) -> Result<EffectContext> {
        let workspace = match &t["workspace"] {
            g if g.is_object() => Some(Workspace::new(g.clone(), self.http.clone())?),
            _ => None,
        };
        let me = Arc::downgrade(self);
        let (run, inv, credential) = (t["run"].clone(), t["invocation"].clone(), t["credential"].clone());
        let progress = move |message: String, fraction: Option<f64>| {
            let (Some(me), Ok(rt)) = (me.upgrade(), tokio::runtime::Handle::try_current()) else { return };
            let body = json!({"invocation": inv, "credential": credential, "message": message, "fraction": fraction});
            let path = format!("/v3/runs/{}/progress", run.as_str().unwrap_or(""));
            rt.spawn(async move {
                let _ = me.post(&path, &body, false).await;
            });
        };
        Ok(EffectContext {
            invocation: t["invocation"].as_str().unwrap_or("").into(),
            effect: t["effect"].as_str().unwrap_or("").into(),
            version: t["version"].as_str().unwrap_or("").into(),
            key: t["key"].as_str().unwrap_or("").into(),
            run: t["run"].as_str().unwrap_or("").into(),
            attempt: t["ep"].as_u64().unwrap_or(0),
            args: if t["args"].is_null() { json!({}) } else { t["args"].clone() },
            workspace,
            cancelled,
            progress: Arc::new(progress),
        })
    }

    /// Write a result to the granted object; its reference and digest.
    async fn store(&self, grant: &Value, value: &Value) -> Result<Value> {
        let data = canonical(value).into_bytes();
        put_object(&self.http, &grant["grant"], &data).await?;
        Ok(json!({"ref": grant["ref"], "sha256": sha256(&data)}))
    }

    async fn invoke(self: &Arc<Self>, t: Value) -> Result<()> {
        let run = t["run"].as_str().unwrap_or("").to_string();
        let inv = t["invocation"].as_str().unwrap_or("").to_string();
        let key = format!("{run}|{inv}");
        let mine = json!({"run": run, "invocation": inv, "ep": t["ep"], "credential": t["credential"]});
        lock(&self.running).insert(key.clone(), mine.clone());
        let cancelled = Arc::new(AtomicBool::new(false));
        lock(&self.cancel).insert(inv.clone(), cancelled.clone());
        let result = self.run_invoke(&t, &run, cancelled).await;
        release(&mut lock(&self.running), &key, &mine);
        lock(&self.cancel).remove(&inv);
        result
    }

    async fn run_invoke(self: &Arc<Self>, t: &Value, run: &str, cancelled: Arc<AtomicBool>) -> Result<()> {
        let id = format!("{}@{}", t["effect"].as_str().unwrap_or(""), t["version"].as_str().unwrap_or(""));
        let handler = self.effects.get(&id).and_then(|e| e.handler.clone());
        let ran: std::result::Result<Value, EffectError> = match (handler, self.context(t, cancelled)) {
            (None, _) => Err(EffectError::failed(format!("this worker has no handler for {id}"))),
            (_, Err(e)) => Err(EffectError::failed(format!("the workspace grant cannot be used: {e}"))),
            (Some(h), Ok(ctx)) => {
                let args = ctx.args.clone();
                match tokio::spawn(h(ctx, args)).await {
                    Ok(result) => result,
                    Err(e) => Err(EffectError::failed(format!("panic: {}", panic_message(e)))),
                }
            }
        };
        let outcome = match ran {
            Err(e) => Err(e),
            Ok(value) => {
                // the effect ran: its result must be stored before it is reported; if it cannot
                // be, nothing is reported (the lease expires, and the policy decides: retry or
                // unknown), never a failure for work that happened
                let mut stored = None;
                for attempt in 0..4 {
                    match self.store(&t["result"], &value).await {
                        Ok(r) => {
                            stored = Some(r);
                            break;
                        }
                        Err(e) => {
                            warn(format!("cannot store the result of {} ({e}); retrying", t["invocation"]));
                            tokio::time::sleep(Duration::from_millis(500 << attempt)).await;
                        }
                    }
                }
                match stored {
                    Some(r) => Ok(r),
                    None => {
                        warn(format!("the result of {} could not be stored; it is not reported", t["invocation"]));
                        return Ok(());
                    }
                }
            }
        };
        let mut body = json!({"invocation": t["invocation"], "ep": t["ep"], "credential": t["credential"]});
        match outcome {
            Ok(result) => {
                body["outcome"] = json!("ok");
                body["result"] = result;
            }
            Err(e) => {
                body["outcome"] = json!("fail");
                body["error"] = e.to_json();
            }
        }
        let (status, ans) = self.post(&format!("/v3/runs/{run}/report"), &body, true).await?;
        if status >= 400 {
            warn(format!("report {} refused: {}", t["invocation"], ans["error"]));
        }
        Ok(())
    }

    async fn reconcile(self: &Arc<Self>, t: Value) -> Result<()> {
        let id = format!("{}@{}", t["effect"].as_str().unwrap_or(""), t["version"].as_str().unwrap_or(""));
        let Some(check) = self.effects.get(&id).and_then(|e| e.reconcile.clone()) else {
            warn(format!("{id} has no reconcile hook"));
            return Ok(());
        };
        let ctx = self.context(&t, Arc::new(AtomicBool::new(false)))?;
        let found = match tokio::spawn(check(ctx)).await {
            Ok(Ok(found)) => found,
            Ok(Err(e)) => return Err(Box::new(e)),
            Err(e) => return Err(format!("the reconcile hook of {id} panicked: {}", panic_message(e)).into()),
        };
        let answer = match found {
            Reconciled::Absent => json!({"absent": true}),
            Reconciled::AppliedFailed => json!({"applied": {"outcome": "fail"}}),
            Reconciled::Applied(value) => json!({"applied": {"outcome": "ok", "result": self.store(&t["result"], &value).await?}}),
        };
        let body = json!({"invocation": t["invocation"], "credential": t["credential"], "answer": answer});
        let (status, ans) = self.post(&format!("/v3/runs/{}/reconciled", t["run"].as_str().unwrap_or("")), &body, true).await?;
        if status >= 400 {
            warn(format!("reconciled {} refused: {}", t["invocation"], ans["error"]));
        }
        Ok(())
    }
}

/// Remove a finished task's running entry, only if it is still its own (a newer task under the
/// same key is kept).
fn release(running: &mut HashMap<String, Value>, key: &str, mine: &Value) {
    if running.get(key) == Some(mine) {
        running.remove(key);
    }
}

/// Forget the leases a heartbeat's answer dropped: only the dropped lease (same credential), so a
/// newer task under the same `run|agent` (or `run|invocation`) key is kept.
fn drop_leases(running: &mut HashMap<String, Value>, drops: &Value) {
    for d in drops.as_array().into_iter().flatten() {
        let what = d["agent"].as_str().or_else(|| d["invocation"].as_str()).unwrap_or("");
        let key = format!("{}|{what}", d["run"].as_str().unwrap_or(""));
        if running.get(&key).is_some_and(|held| held["credential"] == d["credential"]) {
            running.remove(&key);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_heartbeat_drops_only_the_lease_the_engine_dropped() {
        let mut running = HashMap::new();
        running.insert("r|a".to_string(), json!({"run": "r", "agent": "a", "ep": 2, "credential": "new"})); // a newer step
        running.insert("r|i".to_string(), json!({"run": "r", "invocation": "i", "ep": 1, "credential": "c1"}));
        running.insert("r|b".to_string(), json!({"run": "r", "agent": "b", "ep": 1, "credential": "cb"}));
        drop_leases(
            &mut running,
            &json!([{"run": "r", "agent": "a", "credential": "old"}, {"run": "r", "invocation": "i", "credential": "c1"}, {"run": "r", "agent": "zz", "credential": "x"}]),
        );
        let mut keys: Vec<&String> = running.keys().collect();
        keys.sort();
        assert_eq!(keys, ["r|a", "r|b"]);
        assert_eq!(running["r|a"]["credential"], "new");
    }

    #[test]
    fn a_finished_task_removes_only_its_own_entry() {
        let mut running = HashMap::new();
        let old = json!({"run": "r", "agent": "a", "ep": 1, "credential": "old"});
        let new = json!({"run": "r", "agent": "a", "ep": 2, "credential": "new"});
        running.insert("r|a".to_string(), new.clone());
        release(&mut running, "r|a", &old);
        assert_eq!(running.get("r|a"), Some(&new));
        release(&mut running, "r|a", &new);
        assert!(running.is_empty());
    }
}
