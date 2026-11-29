//! The engine's HTTP surface: the worker protocol (`/v2`), the management API (`/api`) and the
//! console's files (`/`). A guard turns the bearer token into a principal; with no token
//! configured only loopback callers are served, as the operator.

use crate::core::*;
use crate::identity::Principal;
use axum::body::Bytes;
use axum::extract::{ConnectInfo, Path, Query, Request, State};
use axum::http::{HeaderMap, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, delete, get, post};
use axum::{Extension, Router};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::Arc;

pub const CREDENTIAL: &str = "x-entelia-credential";
pub const SESSION: &str = "x-entelia-session";

#[derive(Clone)]
pub struct App {
    pub engine: Arc<Engine>,
    /// A token given on the command line: an admin token besides the stored ones.
    pub token: Option<String>,
    pub started: f64,
}

type Q = Query<HashMap<String, String>>;

fn reply(status: u16, value: Value) -> Response {
    let status = StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    (status, [("content-type", "application/json")], serde_json::to_string(&value).unwrap_or_default()).into_response()
}

fn ok(value: Value) -> Response {
    reply(200, value)
}

fn fail(r: Refused) -> Response {
    reply(r.status, json!({"error": r.message}))
}

fn done<T>(result: Result<T, Refused>, f: impl FnOnce(T) -> Response) -> Response {
    match result {
        Ok(v) => f(v),
        Err(e) => fail(e),
    }
}

fn body_of(bytes: &Bytes) -> Result<Value, Refused> {
    if bytes.is_empty() {
        return Ok(json!({}));
    }
    match serde_json::from_slice::<Value>(bytes) {
        Ok(v @ Value::Object(_)) => Ok(v),
        Ok(_) => Err(refused(400, "the body must be a JSON object")),
        Err(e) => Err(refused(400, format!("the body is not JSON: {e}"))),
    }
}

fn need(p: &Principal, scope: &str) -> Result<(), Refused> {
    if p.allows(scope) {
        Ok(())
    } else {
        Err(refused(403, format!("{} may not {scope}", p.name)))
    }
}

fn owns(p: &Principal, run: &str) -> Result<(), Refused> {
    if p.owns(entelia_store::root_of(run)) {
        Ok(())
    } else {
        Err(refused(403, format!("{} may not touch {run}", p.name)))
    }
}

pub fn router(app: App) -> Router {
    Router::new()
        .route("/", get(console_index))
        .route("/console/{file}", get(console_file))
        .route("/api/health", get(health))
        .route("/api/capabilities", get(capabilities))
        .route("/api/metrics", get(metrics))
        .route("/api/agents", get(agents))
        .route("/api/agents/{name}", get(agent))
        .route("/api/effects", get(effects))
        .route("/api/effects/{name}", get(effect))
        .route("/api/definitions/{kind}/{name}/{version}/lifecycle", post(lifecycle))
        .route("/api/workers", get(workers))
        .route("/api/workers/{id}", delete(disconnect))
        .route("/api/check", post(check))
        .route("/api/runs", get(runs).post(start_run))
        .route("/api/runs/{id}", get(run))
        .route("/api/runs/{id}/signals", post(signal))
        .route("/api/runs/{id}/invocations", get(run_invocations))
        .route("/api/runs/{id}/history", get(run_history))
        .route("/api/runs/{id}/events", get(run_events))
        .route("/api/runs/{id}/agents/{*agent}", get(agent_detail))
        .route("/api/questions", get(questions))
        .route("/api/questions/{*rest}", post(answer))
        .route("/api/invocations", get(all_invocations))
        .route("/api/invocations/{id}/resolve", post(resolve_invocation))
        .route("/api/invocations/{id}/result", get(invocation_result))
        .route("/api/workspaces", get(workspaces).post(create_workspace))
        .route("/api/workspaces/{id}/grants", post(grant))
        .route("/api/workspaces/{id}/grants/{run}", delete(revoke_grant))
        .route("/api/workspaces/{id}/files", get(workspace_files))
        .route("/api/workspaces/{id}/file", get(workspace_file))
        .route("/api/artifacts", get(artifacts))
        .route("/api/artifacts/{sha}", get(artifact_content))
        .route("/api/auth/tokens", get(tokens).post(add_token))
        .route("/api/auth/tokens/{name}", delete(revoke_token))
        .route("/api/maintenance", get(maintenance).post(set_maintenance))
        .route("/api/runtime", post(attach_runtime))
        .route("/api/runtime/processes", get(processes))
        .route("/api/runtime/processes/{*rest}", any(process_action))
        .route("/v2/sessions", post(hello))
        .route("/v2/sessions/{s}/definitions", post(definitions))
        .route("/v2/sessions/{s}/beat", post(beat))
        .route("/v2/sessions/{s}/poll", post(poll))
        .route("/v2/sessions/{s}", delete(close))
        .route("/v2/attempts/{*rest}", any(attempt_route))
        .route("/v2/invocations/{id}", get(invocation_status))
        .route("/v2/invocations/{id}/{action}", post(invocation_action))
        .layer(middleware::from_fn_with_state(app.clone(), guard))
        .with_state(app)
}

async fn guard(State(app): State<App>, ConnectInfo(peer): ConnectInfo<SocketAddr>, mut request: Request, next: Next) -> Response {
    let path = request.uri().path().to_string();
    if path == "/" || path.starts_with("/console/") || path == "/api/health" {
        return next.run(request).await;
    }
    let given = request.headers().get("authorization").and_then(|v| v.to_str().ok()).and_then(|v| v.strip_prefix("Bearer ")).map(String::from);
    let principal = match given {
        Some(secret) if app.token.as_deref() == Some(secret.as_str()) => Some(Principal::operator()),
        Some(secret) => app.engine.principal_for(&secret),
        None if app.token.is_none() && !app.engine.tokens_exist() && peer.ip().is_loopback() => Some(Principal::operator()),
        None => None,
    };
    match principal {
        Some(p) => {
            request.extensions_mut().insert(p);
            next.run(request).await
        }
        None if peer.ip().is_loopback() || app.token.is_some() || app.engine.tokens_exist() => reply(401, json!({"error": "a valid token is required (Authorization: Bearer …)"})),
        None => reply(403, json!({"error": "without a token only loopback callers are served"})),
    }
}

// ---- console -------------------------------------------------------------------------------
async fn console_index() -> Response {
    ([("content-type", "text/html; charset=utf-8")], include_str!("../../../console/index.html")).into_response()
}

async fn console_file(Path(file): Path<String>) -> Response {
    match file.as_str() {
        "app.js" => ([("content-type", "text/javascript; charset=utf-8")], include_str!("../../../console/app.js")).into_response(),
        "style.css" => ([("content-type", "text/css; charset=utf-8")], include_str!("../../../console/style.css")).into_response(),
        _ => fail(refused(404, "no such file")),
    }
}

// ---- management ----------------------------------------------------------------------------
async fn health(State(app): State<App>) -> Response {
    ok(json!({"ok": true, "started": app.started, "engine": "rust", "version": env!("CARGO_PKG_VERSION")}))
}

async fn capabilities(State(app): State<App>) -> Response {
    ok(app.engine.capabilities())
}

async fn metrics(State(app): State<App>, Extension(p): Extension<Principal>, Query(q): Q) -> Response {
    if let Err(e) = need(&p, "read") {
        return fail(e);
    }
    let found = app.engine.metrics();
    if q.get("format").map(String::as_str) == Some("json") {
        return ok(found);
    }
    ([("content-type", "text/plain; version=0.0.4")], crate::operate::prometheus(&found)).into_response()
}

async fn agents(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| ok(app.engine.agents_view()))
}

async fn agent(State(app): State<App>, Extension(p): Extension<Principal>, Path(name): Path<String>) -> Response {
    done(need(&p, "read"), |_| {
        let all: Vec<Value> = app.engine.agents_view().as_array().cloned().unwrap_or_default().into_iter().filter(|a| a["name"] == json!(name)).collect();
        if all.is_empty() { fail(refused(404, format!("no agent {name}"))) } else { ok(json!(all)) }
    })
}

async fn effects(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| ok(app.engine.effects_view()))
}

async fn effect(State(app): State<App>, Extension(p): Extension<Principal>, Path(name): Path<String>) -> Response {
    done(need(&p, "read"), |_| {
        let all: Vec<Value> = app.engine.effects_view().as_array().cloned().unwrap_or_default().into_iter().filter(|a| a["name"] == json!(name)).collect();
        if all.is_empty() { fail(refused(404, format!("no effect {name}"))) } else { ok(json!(all)) }
    })
}

async fn lifecycle(State(app): State<App>, Extension(p): Extension<Principal>, Path((kind, name, version)): Path<(String, String, String)>, bytes: Bytes) -> Response {
    let result = need(&p, "admin").and_then(|_| body_of(&bytes)).and_then(|b| {
        let state = b.get("state").and_then(Value::as_str).unwrap_or("").to_string();
        app.engine.set_lifecycle(&kind, &name, &version, &state)
    });
    done(result, ok)
}

async fn workers(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| ok(app.engine.workers()))
}

async fn disconnect(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "admin").and_then(|_| app.engine.disconnect_worker(&id)), |_| ok(json!({"disconnected": id})))
}

async fn check(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    done(need(&p, "read").and_then(|_| body_of(&bytes)), |b| ok(app.engine.check(&b)))
}

async fn runs(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| {
        let rows: Vec<Value> = app.engine.runs().as_array().cloned().unwrap_or_default().into_iter().filter(|r| p.owns(r["id"].as_str().unwrap_or(""))).collect();
        ok(json!(rows))
    })
}

async fn start_run(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    let result = need(&p, "control").and_then(|_| body_of(&bytes)).and_then(|b| {
        if let Some(prefix) = &p.prefix {
            let id = b.get("run").and_then(Value::as_str).unwrap_or("");
            if !id.starts_with(prefix.as_str()) {
                return Err(refused(403, format!("{} must name the run (one starting {prefix})", p.name)));
            }
        }
        app.engine.start_run(&b)
    });
    done(result, |v| reply(201, v))
}

async fn run(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "read").and_then(|_| owns(&p, &id)).and_then(|_| app.engine.run_view(&id)), ok)
}

async fn agent_detail(State(app): State<App>, Extension(p): Extension<Principal>, Path((run, agent)): Path<(String, String)>) -> Response {
    let id = if agent.starts_with(&run) { agent } else { format!("{run}/{agent}") };
    done(need(&p, "read").and_then(|_| owns(&p, &run)).and_then(|_| app.engine.agent_detail(&id)), ok)
}

async fn signal(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, bytes: Bytes) -> Response {
    let result = need(&p, "control").and_then(|_| owns(&p, &id)).and_then(|_| body_of(&bytes)).and_then(|b| {
        let agent = b.get("agent").and_then(Value::as_str).map(String::from).unwrap_or(id.clone());
        let sig = b.get("signal").cloned().unwrap_or(Value::Null);
        let sig = if sig == json!("USR") { json!(["USR", b.get("message").cloned().unwrap_or(Value::Null)]) } else { sig };
        app.engine.signal(&agent, &sig)
    });
    done(result, |_| StatusCode::NO_CONTENT.into_response())
}

async fn run_invocations(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "read").and_then(|_| owns(&p, &id)), |_| ok(app.engine.invocations_of(&id)))
}

async fn run_history(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "read").and_then(|_| owns(&p, &id)).and_then(|_| app.engine.run_history(&id)), ok)
}

async fn run_events(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, Query(q): Q, headers: HeaderMap) -> Response {
    if let Err(e) = need(&p, "read").and_then(|_| owns(&p, &id)) {
        return fail(e);
    }
    if app.engine.store.load(&id).is_err() {
        return fail(refused(404, format!("no run {id}")));
    }
    let since = q
        .get("since")
        .cloned()
        .or_else(|| headers.get("last-event-id").and_then(|v| v.to_str().ok()).map(String::from))
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0);
    let follow = !matches!(q.get("follow").map(String::as_str), Some("0" | "false"));
    let engine = app.engine.clone();
    let (tx, rx) = tokio::sync::mpsc::channel::<Result<String, std::io::Error>>(64);
    tokio::spawn(async move {
        let mut last = since;
        let mut quiet = 0u32;
        loop {
            let found = engine.events(&id, last).unwrap_or_default();
            for event in &found {
                last = event["seq"].as_i64().unwrap_or(last);
                if tx.send(Ok(format!("id: {last}\ndata: {}\n\n", serde_json::to_string(event).unwrap_or_default()))).await.is_err() {
                    return;
                }
            }
            if !follow {
                return;
            }
            quiet = if found.is_empty() { quiet + 1 } else { 0 };
            if quiet >= 30 {
                quiet = 0;
                if tx.send(Ok(": keep-alive\n\n".into())).await.is_err() {
                    return;
                }
            }
            tokio::time::sleep(std::time::Duration::from_millis(300)).await;
        }
    });
    let stream = futures_util::stream::unfold(rx, |mut rx| async move { rx.recv().await.map(|item| (item, rx)) });
    ([("content-type", "text/event-stream"), ("cache-control", "no-cache")], axum::body::Body::from_stream(stream)).into_response()
}

async fn questions(State(app): State<App>, Extension(p): Extension<Principal>, Query(q): Q) -> Response {
    done(need(&p, "read"), |_| {
        let rows: Vec<Value> = app.engine.questions(q.get("run").map(String::as_str)).as_array().cloned().unwrap_or_default().into_iter().filter(|r| p.owns(r["run"].as_str().unwrap_or(""))).collect();
        ok(json!(rows))
    })
}

async fn answer(State(app): State<App>, Extension(p): Extension<Principal>, Path(rest): Path<String>, bytes: Bytes) -> Response {
    let Some(question) = rest.strip_suffix("/answer") else { return fail(refused(404, "POST /api/questions/<id>/answer")) };
    let result = need(&p, "control").and_then(|_| owns(&p, question)).and_then(|_| body_of(&bytes)).and_then(|b| {
        let answer = b.get("answer").cloned().ok_or_else(|| refused(400, "'answer' is required"))?;
        let by = if p.name == "operator" { b.get("by").and_then(Value::as_str).unwrap_or("person").to_string() } else { p.name.clone() };
        app.engine.answer(question, &answer, &by)
    });
    done(result, |_| StatusCode::NO_CONTENT.into_response())
}

/// Invocations across runs, newest first; `?status=` keeps one status (e.g. `indeterminate`, the
/// ones an operator must resolve), `?run=` one run, `?limit=` (default 200).
async fn all_invocations(State(app): State<App>, Extension(p): Extension<Principal>, Query(q): Q) -> Response {
    if let Err(e) = need(&p, "read") {
        return fail(e);
    }
    let mut rows: Vec<Value> = app
        .engine
        .store
        .docs("invocation", "")
        .unwrap_or_default()
        .into_iter()
        .filter(|i| q.get("status").is_none_or(|s| i["status"] == json!(s)))
        .filter(|i| q.get("run").is_none_or(|r| i["run"] == json!(r)))
        .filter(|i| p.owns(i["run"].as_str().unwrap_or("")))
        .collect();
    rows.sort_by(|a, b| b["created"].as_f64().unwrap_or(0.0).total_cmp(&a["created"].as_f64().unwrap_or(0.0)));
    rows.truncate(q.get("limit").and_then(|l| l.parse().ok()).unwrap_or(200));
    ok(json!(rows))
}

async fn resolve_invocation(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, bytes: Bytes) -> Response {
    done(need(&p, "admin").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.resolve_invocation(&id, &b)), ok)
}

async fn invocation_result(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "read").and_then(|_| app.engine.invocation_result(&id)), ok)
}

async fn workspaces(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| ok(app.engine.workspaces()))
}

async fn create_workspace(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    done(need(&p, "control").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.create_workspace(&b)), |v| reply(201, v))
}

async fn grant(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, bytes: Bytes) -> Response {
    done(need(&p, "control").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.grant_workspace(&id, &b, &p.name)), ok)
}

async fn revoke_grant(State(app): State<App>, Extension(p): Extension<Principal>, Path((id, run)): Path<(String, String)>) -> Response {
    done(need(&p, "control").and_then(|_| app.engine.revoke_grant(&id, &run)), |_| StatusCode::NO_CONTENT.into_response())
}

async fn workspace_files(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, Query(q): Q) -> Response {
    done(need(&p, "read").and_then(|_| app.engine.workspace_files(&id, q.get("prefix").map(String::as_str).unwrap_or(""))), ok)
}

async fn workspace_file(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>, Query(q): Q) -> Response {
    let result = need(&p, "read").and_then(|_| {
        let path = q.get("path").filter(|p| !p.is_empty()).ok_or_else(|| refused(400, "give ?path="))?;
        app.engine.workspace_file(&id, path)
    });
    done(result, |bytes| ([("content-type", "application/octet-stream")], bytes).into_response())
}

async fn artifacts(State(app): State<App>, Extension(p): Extension<Principal>, Query(q): Q) -> Response {
    let result = need(&p, "read").and_then(|_| {
        let run = q.get("run").ok_or_else(|| refused(400, "give ?run="))?;
        owns(&p, run)?;
        Ok(app.engine.artifacts_of(run))
    });
    done(result, ok)
}

async fn tokens(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "admin"), |_| ok(app.engine.tokens()))
}

async fn add_token(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    done(need(&p, "admin").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.add_token(&b)), |v| reply(201, v))
}

async fn revoke_token(State(app): State<App>, Extension(p): Extension<Principal>, Path(name): Path<String>) -> Response {
    done(need(&p, "admin").and_then(|_| app.engine.revoke_token(&name)), |_| StatusCode::NO_CONTENT.into_response())
}

async fn maintenance(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    done(need(&p, "read"), |_| ok(json!({"on": app.engine.maintenance()})))
}

async fn set_maintenance(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    let result = need(&p, "admin").and_then(|_| body_of(&bytes)).and_then(|b| {
        let on = b.get("on").and_then(Value::as_bool).ok_or_else(|| refused(400, "'on' must be true or false"))?;
        app.engine.set_maintenance(on)
    });
    done(result, |on| ok(json!({"on": on})))
}

async fn attach_runtime(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    done(need(&p, "admin").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.attach_runtime(&b)), ok)
}

/// An artifact's bytes by its digest (content-addressed: `objects/artifacts/<sha256>`).
async fn artifact_content(State(app): State<App>, Extension(p): Extension<Principal>, Path(sha): Path<String>) -> Response {
    if let Err(e) = need(&p, "read") {
        return fail(e);
    }
    if sha.len() != 64 || !sha.bytes().all(|b| b.is_ascii_hexdigit()) {
        return fail(refused(400, "an artifact is named by its sha256"));
    }
    match app.engine.files.get("objects", &format!("artifacts/{}", sha.to_ascii_lowercase())) {
        Ok(bytes) => ([("content-type", "application/octet-stream")], bytes).into_response(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => fail(refused(404, "no such artifact")),
        Err(e) => fail(refused(500, e.to_string())),
    }
}

/// The attached Runtime Manager's process API, through the engine: the console talks to one
/// origin, and the engine's tokens guard it (reading needs `read`, actions need `admin`).
async fn processes(State(app): State<App>, Extension(p): Extension<Principal>) -> Response {
    proxy(app, p, Method::GET, String::new(), Bytes::new()).await
}

async fn process_action(State(app): State<App>, Extension(p): Extension<Principal>, method: Method, Path(rest): Path<String>, bytes: Bytes) -> Response {
    proxy(app, p, method, rest, bytes).await
}

async fn proxy(app: App, p: Principal, method: Method, rest: String, bytes: Bytes) -> Response {
    let scope = if method == Method::GET { "read" } else { "admin" };
    if let Err(e) = need(&p, scope) {
        return fail(e);
    }
    let Some(base) = app.engine.runtime_url() else {
        return fail(refused(404, "no Runtime Manager is attached (process management is off)"));
    };
    if rest.split('/').any(|s| s == ".." || s.is_empty()) && !rest.is_empty() {
        return fail(refused(400, "bad process path"));
    }
    let url = if rest.is_empty() { format!("{base}/runtime/processes") } else { format!("{base}/runtime/processes/{rest}") };
    let found = tokio::task::spawn_blocking(move || {
        let agent = ureq::AgentBuilder::new().timeout(std::time::Duration::from_secs(30)).build();
        let request = agent.request(method.as_str(), &url).set("content-type", "application/json");
        let answer = if bytes.is_empty() { request.call() } else { request.send_bytes(&bytes) };
        match answer {
            Ok(r) | Err(ureq::Error::Status(_, r)) => {
                let status = r.status();
                Ok((status, r.into_string().unwrap_or_default()))
            }
            Err(e) => Err(e.to_string()),
        }
    })
    .await;
    match found {
        Ok(Ok((status, text))) => {
            let status = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
            (status, [("content-type", "application/json")], text).into_response()
        }
        Ok(Err(e)) => fail(refused(502, format!("the Runtime Manager did not answer: {e}"))),
        Err(e) => fail(refused(500, e.to_string())),
    }
}

// ---- worker protocol -----------------------------------------------------------------------
async fn hello(State(app): State<App>, Extension(p): Extension<Principal>, bytes: Bytes) -> Response {
    let result = need(&p, "worker").and_then(|_| body_of(&bytes)).and_then(|b| app.engine.hello(&b, &p.name, p.registers.as_deref()));
    done(result, |v| reply(201, v))
}

async fn definitions(State(app): State<App>, Extension(p): Extension<Principal>, Path(s): Path<String>, bytes: Bytes) -> Response {
    let result = need(&p, "worker").and_then(|_| body_of(&bytes)).and_then(|b| {
        if !app.engine.session_exists(&s) {
            return Err(refused(404, "no such session (expired or closed): open a new one"));
        }
        let (accepted, refusals) = app.engine.add_definitions(&s, &json!({"agents": b.pointer("/add").and_then(Value::as_array).map(|a| a.iter().filter(|d| d["kind"] == "agent").cloned().collect::<Vec<_>>()),
            "effects": b.pointer("/add").and_then(Value::as_array).map(|a| a.iter().filter(|d| d["kind"] != "agent").cloned().collect::<Vec<_>>())}), p.registers.as_deref());
        app.engine.withdraw(&s, b.get("withdraw").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]));
        app.engine.notify();
        Ok(json!({"accepted": accepted, "refused": refusals}))
    });
    done(result, ok)
}

async fn beat(State(app): State<App>, Path(s): Path<String>) -> Response {
    done(app.engine.beat(&s), ok)
}

async fn close(State(app): State<App>, Path(s): Path<String>) -> Response {
    app.engine.close_session(&s);
    ok(json!({"ok": true}))
}

async fn poll(State(app): State<App>, Path(s): Path<String>, bytes: Bytes) -> Response {
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Ok(operation) = op_of(&body) else { return fail(refused(400, "every changing request carries an `operation` id")) };
    let wait = body.get("wait").and_then(Value::as_f64).unwrap_or(0.0);
    match app.engine.poll(&s, &operation, wait).await {
        Ok(Some(task)) => ok(task),
        Ok(None) => StatusCode::NO_CONTENT.into_response(),
        Err(e) => fail(e),
    }
}

/// `/v2/attempts/<agent id>@<epoch>/<operation…>`: an attempt id holds slashes.
async fn attempt_route(State(app): State<App>, method: Method, Path(rest): Path<String>, Query(q): Q, headers: HeaderMap, bytes: Bytes) -> Response {
    let Some(at) = rest.rfind('@') else { return fail(refused(404, "no such attempt")) };
    let (id, tail) = match rest[at..].find('/') {
        Some(slash) => (&rest[..at + slash], &rest[at + slash + 1..]),
        None => (rest.as_str(), ""),
    };
    let credential = headers.get(CREDENTIAL).and_then(|v| v.to_str().ok());
    let engine = &app.engine;
    let attempt = match engine.attempt(id, credential) {
        Ok(a) => a,
        Err(e) => return fail(e),
    };
    let parts: Vec<&str> = tail.split('/').collect();
    let body = || body_of(&bytes);
    let result: Result<Value, Refused> = match (method.clone(), parts.as_slice()) {
        (Method::POST, ["invocations"]) => body().and_then(|b| engine.intent(&attempt, &b)),
        (Method::POST, ["invocations", inv, "unreachable"]) => engine.unreachable(&attempt, inv),
        (Method::POST, ["artifacts"]) => body().and_then(|b| engine.publish(&attempt, &b)),
        (Method::GET, ["artifacts", kind]) => engine.artifact_for(&attempt, kind, q.get("by").map(String::as_str).filter(|s| !s.is_empty())),
        (Method::GET, ["children"]) => Ok(engine.children_of(&attempt)),
        (Method::POST, ["complete"]) => body().and_then(|b| engine.complete(&attempt, &b)),
        _ => Err(refused(404, format!("no route {method} {tail}"))),
    };
    done(result, ok)
}

async fn invocation_status(State(app): State<App>, Extension(p): Extension<Principal>, Path(id): Path<String>) -> Response {
    done(need(&p, "worker").and_then(|_| app.engine.invocation_status(&id)), ok)
}

async fn invocation_action(State(app): State<App>, Extension(p): Extension<Principal>, Path((id, action)): Path<(String, String)>, headers: HeaderMap, bytes: Bytes) -> Response {
    let session = headers.get(SESSION).and_then(|v| v.to_str().ok()).map(String::from);
    let result = need(&p, "worker").and_then(|_| body_of(&bytes)).and_then(|b| match action.as_str() {
        "report" => app.engine.report(&id, session.as_deref(), &b),
        "progress" => app.engine.progress(&id, &b),
        other => Err(refused(404, format!("no invocation action {other}"))),
    });
    done(result, ok)
}
