//! The HTTP surface: the worker protocol (`/v1/...`, docs/protocol.md) and the client operations
//! the Python server also serves (`/agents`, `/questions`, `/health`). Without a token only
//! loopback callers are served; with one, every request but `/health` carries it.

use crate::engine::{refused, Engine, Refused};
use axum::body::Bytes;
use axum::extract::{ConnectInfo, Path, Query, Request, State};
use axum::http::{HeaderMap, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::Router;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::Arc;

pub const CREDENTIAL: &str = "x-entelia-credential";

#[derive(Clone)]
pub struct App {
    pub engine: Arc<Engine>,
    pub token: Option<String>,
    pub started: f64,
}

fn reply(status: u16, value: Value) -> Response {
    let status = StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    (status, [("content-type", "application/json")], entelia_store::pyjson::dumps(&value)).into_response()
}

fn ok(value: Value) -> Response {
    reply(200, value)
}

fn fail(r: Refused) -> Response {
    reply(r.status, json!({"error": r.message}))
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

pub fn router(app: App) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/v1/sessions", post(hello))
        .route("/v1/sessions/{session}/beat", post(beat))
        .route("/v1/sessions/{session}/poll", post(poll))
        .route("/v1/sessions/{session}", axum::routing::delete(close))
        .route("/v1/attempts/{*rest}", any(attempt_route))
        .route("/v1/registry", get(registry))
        .route("/v1/registry/agents/{name}/lifecycle", post(set_lifecycle))
        .route("/v1/check", post(check))
        .route("/v1/mcp", post(register_mcp))
        .route("/agents", get(runs).post(spawn))
        .route("/agents/{*rest}", any(agent_route))
        .route("/questions", get(questions))
        .route("/faults", get(faults))
        .route("/metrics", get(metrics))
        .route("/maintenance", get(maintenance).post(set_maintenance))
        .route("/openapi.json", get(openapi))
        .route("/registry/agents", get(registry_agents))
        .route("/registry/tools", get(registry_tools))
        .route("/registry/providers", get(registry_providers))
        .route("/calls/{*rest}", post(resolve))
        .route("/questions/{*rest}", post(answer))
        .layer(middleware::from_fn_with_state(app.clone(), guard))
        .with_state(app)
}

async fn guard(State(app): State<App>, ConnectInfo(peer): ConnectInfo<SocketAddr>, request: Request, next: Next) -> Response {
    if request.uri().path() == "/health" {
        return next.run(request).await;
    }
    match &app.token {
        Some(token) => {
            let given = request
                .headers()
                .get("authorization")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.strip_prefix("Bearer "));
            if given != Some(token.as_str()) {
                return reply(401, json!({"error": "a token is required"}));
            }
        }
        None => {
            if !peer.ip().is_loopback() {
                return reply(403, json!({"error": "without a token only loopback callers are served"}));
            }
        }
    }
    next.run(request).await
}

async fn health(State(app): State<App>) -> Response {
    ok(json!({"ok": true, "started": app.started, "engine": "rust", "version": env!("CARGO_PKG_VERSION")}))
}

async fn hello(State(app): State<App>, bytes: Bytes) -> Response {
    match body_of(&bytes).and_then(|b| app.engine.hello(&b)) {
        Ok(v) => reply(201, v),
        Err(e) => fail(e),
    }
}

async fn beat(State(app): State<App>, Path(session): Path<String>) -> Response {
    app.engine.beat(&session).map(ok).unwrap_or_else(fail)
}

async fn close(State(app): State<App>, Path(session): Path<String>) -> Response {
    app.engine.close_session(&session);
    ok(json!({"ok": true}))
}

async fn poll(State(app): State<App>, Path(session): Path<String>, bytes: Bytes) -> Response {
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Some(operation) = body.get("operation").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
        return fail(refused(400, "every changing request carries an `operation` id"));
    };
    let wait = body.get("wait").and_then(Value::as_f64).unwrap_or(0.0);
    match app.engine.poll(&session, operation, wait).await {
        Ok(Some(task)) => ok(task),
        Ok(None) => StatusCode::NO_CONTENT.into_response(),
        Err(e) => fail(e),
    }
}

async fn registry(State(app): State<App>) -> Response {
    ok(app.engine.registry())
}

async fn set_lifecycle(State(app): State<App>, Path(name): Path<String>, bytes: Bytes) -> Response {
    body_of(&bytes).and_then(|b| app.engine.set_lifecycle(&name, &b)).map(ok).unwrap_or_else(fail)
}

async fn register_mcp(State(app): State<App>, bytes: Bytes) -> Response {
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    match app.engine.register_mcp(&body).await {
        Ok(listed) => reply(201, listed),
        Err(e) => fail(e),
    }
}

async fn check(State(app): State<App>, bytes: Bytes) -> Response {
    body_of(&bytes).map(|b| ok(app.engine.check(&b))).unwrap_or_else(fail)
}

/// `/v1/attempts/<agent id>@<epoch>/<operation...>`: an attempt id holds slashes.
async fn attempt_route(
    State(app): State<App>,
    method: Method,
    Path(rest): Path<String>,
    Query(query): Query<HashMap<String, String>>,
    headers: HeaderMap,
    bytes: Bytes,
) -> Response {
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
        (Method::POST, ["effects"]) => match body() {
            Ok(b) => engine.effect(attempt, b).await,
            Err(e) => Err(e),
        },
        (Method::POST, ["effects", intent, "report"]) => match body() {
            Ok(b) => engine.report(attempt, intent, b).await,
            Err(e) => Err(e),
        },
        (Method::POST, ["artifacts"]) => body().and_then(|b| engine.write_artifact(&attempt, &b)),
        (Method::GET, ["artifacts", kind]) => {
            let by = query.get("by").map(String::as_str).filter(|s| !s.is_empty());
            if query.get("has").is_some_and(|h| !h.is_empty()) {
                engine.has_artifact(&attempt, kind, by).map(|has| json!({"has": has}))
            } else {
                engine.read_artifact(&attempt, kind, by)
            }
        }
        (Method::GET, ["state"]) => Ok(engine.state_of(&attempt)),
        (Method::GET, ["children"]) => Ok(engine.children_of(&attempt)),
        (Method::POST, ["files"]) => body().and_then(|b| engine.file_op(&attempt, &b)),
        (Method::POST, ["complete"]) => body().and_then(|b| engine.complete(&attempt, &b)),
        _ => Err(refused(404, format!("no route {method} {tail}"))),
    };
    result.map(ok).unwrap_or_else(fail)
}

async fn runs(State(app): State<App>) -> Response {
    ok(app.engine.runs())
}

async fn spawn(State(app): State<App>, bytes: Bytes) -> Response {
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Some(agent) = body.get("agent").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
        return fail(refused(400, "'agent' must name an agent"));
    };
    let input = body.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
    let root = body.get("root").and_then(Value::as_str);
    match app.engine.spawn(agent, input, root) {
        Ok(root) => reply(201, json!({"root": root})),
        Err(e) => fail(e),
    }
}

/// `/agents/<id>`, `/agents/<id>/signals`, `/agents/<root>/artifacts/<kind>`: ids hold slashes.
async fn agent_route(
    State(app): State<App>,
    method: Method,
    Path(rest): Path<String>,
    Query(query): Query<HashMap<String, String>>,
    bytes: Bytes,
) -> Response {
    let engine = &app.engine;
    if let Some((id, kind)) = rest.rsplit_once("/artifacts/") {
        let by = query.get("by").map(String::as_str).filter(|s| !s.is_empty());
        return engine.artifact(id, kind, by).map(ok).unwrap_or_else(fail);
    }
    if let Some(id) = rest.strip_suffix("/signals") {
        if method != Method::POST {
            return fail(refused(405, "POST a signal"));
        }
        let body = match body_of(&bytes) {
            Ok(b) => b,
            Err(e) => return fail(e),
        };
        let signal = body.get("signal").cloned().unwrap_or(Value::Null);
        let signal = if signal == json!("USR") { json!(["USR", body.get("message").cloned().unwrap_or(Value::Null)]) } else { signal };
        return engine.signal(id, &signal).map(|_| StatusCode::NO_CONTENT.into_response()).unwrap_or_else(fail);
    }
    if let Some(id) = rest.strip_suffix("/repin") {
        if method != Method::POST {
            return fail(refused(405, "POST to repin"));
        }
        return engine.repin(id).map(ok).unwrap_or_else(fail);
    }
    if let Some(root) = rest.strip_suffix("/budget") {
        if method == Method::POST {
            let body = match body_of(&bytes) {
                Ok(b) => b,
                Err(e) => return fail(e),
            };
            return engine.set_budget(root, body.get("limit")).map(ok).unwrap_or_else(fail);
        }
        return ok(engine.budget(root));
    }
    if method != Method::GET {
        return fail(refused(405, "not allowed"));
    }
    if let Some(id) = rest.strip_suffix("/history") {
        return engine.history(id).map(ok).unwrap_or_else(fail);
    }
    if let Some(id) = rest.strip_suffix("/calls") {
        return engine.calls_of(id).map(ok).unwrap_or_else(fail);
    }
    if let Some(id) = rest.strip_suffix("/attempts") {
        return engine.attempts(id).map(ok).unwrap_or_else(fail);
    }
    if let Some(root) = rest.strip_suffix("/files") {
        let prefix = query.get("prefix").map(String::as_str).unwrap_or("");
        return engine.root_files(root, prefix).map(ok).unwrap_or_else(fail);
    }
    if let Some(root) = rest.strip_suffix("/file") {
        let Some(path) = query.get("path").filter(|p| !p.is_empty()) else { return fail(refused(400, "give ?path=")) };
        return match engine.root_file(root, path) {
            Ok(bytes) => ([("content-type", "application/octet-stream")], bytes).into_response(),
            Err(e) => fail(e),
        };
    }
    if let Some(root) = rest.strip_suffix("/events") {
        let since = query.get("since").and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
        let follow = query.get("follow").map(String::as_str) != Some("0");
        return events(app.engine.clone(), root.to_string(), since, follow);
    }
    if query.get("tree").is_some_and(|t| !t.is_empty() && t != "0") {
        return engine.tree(&rest).map(ok).unwrap_or_else(fail);
    }
    engine.get(&rest).map(ok).unwrap_or_else(fail)
}

async fn questions(State(app): State<App>) -> Response {
    ok(app.engine.questions())
}

async fn answer(State(app): State<App>, Path(rest): Path<String>, bytes: Bytes) -> Response {
    let Some(question) = rest.strip_suffix("/answer") else {
        return fail(refused(404, "POST /questions/<id>/answer"));
    };
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Some(answer) = body.get("answer") else { return fail(refused(400, "'answer' is required")) };
    let by = body.get("by").and_then(Value::as_str).unwrap_or("person");
    app.engine.answer(question, answer, by).map(|_| StatusCode::NO_CONTENT.into_response()).unwrap_or_else(fail)
}

/// Server-sent events from the durable log: every event after `since` (`id` is its sequence),
/// then, when following, new ones as they are written, with a keep-alive comment while quiet.
fn events(engine: Arc<Engine>, root: String, since: i64, follow: bool) -> Response {
    if engine.tree(&root).is_err() {
        return fail(refused(404, "no such root"));
    }
    let (tx, rx) = tokio::sync::mpsc::channel::<Result<String, std::io::Error>>(64);
    tokio::spawn(async move {
        let mut last = since;
        let mut quiet = 0u32;
        loop {
            let found = engine.events(&root, last).unwrap_or_default();
            for event in &found {
                last = event["seq"].as_i64().unwrap_or(last);
                let line = format!("id: {last}\ndata: {}\n\n", entelia_store::pyjson::dumps(event));
                if tx.send(Ok(line)).await.is_err() {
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
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        }
    });
    let stream = futures_util::stream::unfold(rx, |mut rx| async move { rx.recv().await.map(|item| (item, rx)) });
    (
        [("content-type", "text/event-stream"), ("cache-control", "no-cache")],
        axum::body::Body::from_stream(stream),
    )
        .into_response()
}

async fn faults(State(app): State<App>) -> Response {
    ok(app.engine.faults())
}

async fn metrics(State(app): State<App>, Query(query): Query<HashMap<String, String>>) -> Response {
    let found = app.engine.metrics();
    if query.get("format").map(String::as_str) == Some("json") {
        return ok(found);
    }
    ([("content-type", "text/plain; version=0.0.4")], crate::operate::prometheus(&found)).into_response()
}

async fn maintenance(State(app): State<App>) -> Response {
    ok(json!({"on": app.engine.maintenance()}))
}

async fn set_maintenance(State(app): State<App>, bytes: Bytes) -> Response {
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Some(on) = body.get("on").and_then(Value::as_bool) else { return fail(refused(400, "'on' must be true or false")) };
    app.engine.set_maintenance(on).map(|on| ok(json!({"on": on}))).unwrap_or_else(fail)
}

/// The API as an OpenAPI 3.1 document: the one document both engines serve
/// (docs/openapi.json, generated from the Python engine's route table and checked by a test).
async fn openapi() -> Response {
    ([("content-type", "application/json")], include_str!("../../../docs/openapi.json")).into_response()
}

async fn registry_agents(State(app): State<App>) -> Response {
    ok(app.engine.registry_agents())
}

async fn registry_tools(State(app): State<App>) -> Response {
    ok(app.engine.registry_tools())
}

async fn registry_providers(State(app): State<App>) -> Response {
    ok(app.engine.registry_providers())
}

/// `POST /calls/<key>/resolve`: keys hold slashes.
async fn resolve(State(app): State<App>, Path(rest): Path<String>, bytes: Bytes) -> Response {
    let Some(key) = rest.strip_suffix("/resolve") else { return fail(refused(404, "POST /calls/<key>/resolve")) };
    let body = match body_of(&bytes) {
        Ok(b) => b,
        Err(e) => return fail(e),
    };
    let Some(outcome) = body.get("outcome").and_then(Value::as_str) else {
        return fail(refused(400, "'outcome' must be completed, failed or replay"));
    };
    app.engine.resolve_call(key, outcome, body.get("result"), "operator").map(ok).unwrap_or_else(fail)
}
