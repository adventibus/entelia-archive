//! Routes: the worker protocol (`/v3`) and the management API (`/api`, api_version 2); docs/protocol.md.
//! docs/plans/0.0.5.md §5 and §6.

use super::{fail, now, Fail, Session, Svc};
use axum::body::Bytes;
use axum::extract::{Path, Query, RawQuery, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::sse::{Event as SseEvent, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use entelia_kernel::exec::{Pid, Sig};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::convert::Infallible;

fn reply(r: Result<Value, Fail>) -> Response {
    match r {
        Ok(v) => (StatusCode::OK, Json(v)).into_response(),
        Err(f) => (
            StatusCode::from_u16(f.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(json!({"error": {"code": f.code, "message": f.message, "details": f.details}})),
        )
            .into_response(),
    }
}

fn body(bytes: &Bytes) -> Result<Value, Fail> {
    if bytes.is_empty() {
        return Ok(json!({}));
    }
    serde_json::from_slice(bytes).map_err(|e| fail(400, "bad_request", format!("the body is not JSON: {e}")))
}

fn auth(svc: &Svc, h: &HeaderMap) -> Result<(), Fail> {
    match &svc.token {
        None => Ok(()),
        Some(t) => {
            let given = h.get("authorization").and_then(|v| v.to_str().ok()).and_then(|v| v.strip_prefix("Bearer ")).unwrap_or("");
            // compared in constant time: no timing hint about the token
            let (a, b) = (given.as_bytes(), t.as_bytes());
            let same = a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0;
            if same {
                Ok(())
            } else {
                Err(fail(401, "unauthorized", "a bearer token is required"))
            }
        }
    }
}

async fn blocking<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> T {
    tokio::task::spawn_blocking(f).await.expect("blocking task")
}

macro_rules! guarded {
    ($svc:expr, $h:expr, $e:expr) => {{
        if let Err(f) = auth(&$svc, &$h) {
            return reply(Err(f));
        }
        let svc = $svc.clone();
        reply(blocking(move || $e(svc)).await)
    }};
}

pub fn router(svc: Svc) -> Router {
    Router::new()
        .route("/", get(root))
        .route("/api/health", get(health))
        .route("/api/capabilities", get(capabilities))
        .route("/api/runtime", post(attach_runtime))
        .route("/api/runtime/processes", get(processes))
        .route("/api/runtime/processes/{*rest}", axum::routing::any(process_action))
        .route("/api/definitions", post(publish))
        .route("/api/compile", post(compile))
        .route("/api/agents", get(agents))
        .route("/api/effects", get(effects))
        .route("/api/definitions/{kind}/{name}/{version}", get(definition))
        .route("/api/runs", get(runs).post(start))
        .route("/api/runs/{run}", get(run))
        .route("/api/runs/{run}/promises", get(promises))
        .route("/api/runs/{run}/steps", get(steps))
        .route("/api/runs/{run}/signals", post(signal))
        .route("/api/runs/{run}/decide", post(decide))
        .route("/api/runs/{run}/answer", post(answer))
        .route("/api/invocations", get(invocations))
        .route("/api/tasks", get(tasks))
        .route("/api/workers", get(workers))
        .route("/api/events", get(events))
        .route("/api/objects", get(object))
        .route("/v3/sessions", post(hello))
        .route("/v3/sessions/{s}", delete(bye))
        .route("/v3/sessions/{s}/beat", post(beat))
        .route("/v3/sessions/{s}/poll", post(poll))
        .route("/v3/runs/{run}/complete", post(complete))
        .route("/v3/runs/{run}/report", post(report))
        .route("/v3/runs/{run}/progress", post(progress))
        .route("/v3/runs/{run}/reconciled", post(reconciled))
        .fallback(|| async { reply(Err(fail(404, "not_found", "no such route"))) })
        .with_state(svc)
}

// ---- management --------------------------------------------------------------------------------

async fn health(State(svc): State<Svc>) -> Response {
    reply(Ok(json!({"ok": true, "engine": "entelia-engine", "version": env!("CARGO_PKG_VERSION"), "uptime": now() - svc.started})))
}

async fn capabilities(State(svc): State<Svc>) -> Response {
    // a runtime manager that attached in the last 30 seconds manages the processes
    let runtime = svc.runtime.lock().unwrap_or_else(|e| e.into_inner()).clone().filter(|(_, t)| now() - t < 30.0).map(|(u, _)| u);
    reply(Ok(json!({
        "engine": "entelia-engine", "engine_version": env!("CARGO_PKG_VERSION"), "api_version": "2", "protocol": ["3"],
        "store": svc.store_kind, "workspace": {"provider": svc.workspace_kind, "methods": svc.files.methods()},
        "runtime": runtime.as_ref().map(|u| json!({"url": u})),
        "capabilities": {"events": true, "compile": true, "worker_registration": true, "workspace_management": false,
                         "tokens": false, "process_management": runtime.is_some()}
    })))
}

/// A runtime manager attaches (and re-attaches every few seconds): `{url}` of its process API.
async fn attach_runtime(State(svc): State<Svc>, h: HeaderMap, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let url = v["url"].as_str().filter(|u| origin_ok(u))
            .ok_or_else(|| fail(400, "bad_request", "url is the runtime manager's origin: http(s)://host[:port], no path or query"))?;
        *svc.runtime.lock().unwrap_or_else(|e| e.into_inner()) = Some((url.trim_end_matches('/').to_string(), now()));
        Ok(json!({"attached": true}))
    })
}

/// A runtime manager's origin: `http(s)://host[:port]`, nothing else (no path, query or user).
fn origin_ok(u: &str) -> bool {
    let Some(rest) = u.strip_prefix("http://").or_else(|| u.strip_prefix("https://")) else { return false };
    let rest = rest.strip_suffix('/').unwrap_or(rest);
    !rest.is_empty() && rest.chars().all(|c| c.is_ascii_alphanumeric() || ".-:[]".contains(c))
}

async fn root() -> Response {
    Json(json!({"engine": "entelia-engine", "api": "/api", "worker": "/v3"})).into_response()
}

async fn processes(State(svc): State<Svc>, h: HeaderMap, RawQuery(query): RawQuery) -> Response {
    proxy(svc, h, axum::http::Method::GET, String::new(), query, Bytes::new()).await
}

async fn process_action(State(svc): State<Svc>, h: HeaderMap, method: axum::http::Method, Path(rest): Path<String>, RawQuery(query): RawQuery, b: Bytes) -> Response {
    proxy(svc, h, method, rest, query, b).await
}

/// The attached runtime manager's process API, through the engine: the app talks to one origin,
/// under the engine's token.
async fn proxy(svc: Svc, h: HeaderMap, method: axum::http::Method, rest: String, query: Option<String>, bytes: Bytes) -> Response {
    if let Err(f) = auth(&svc, &h) {
        return reply(Err(f));
    }
    let base = svc.runtime.lock().unwrap_or_else(|e| e.into_inner()).clone().filter(|(_, t)| now() - t < 30.0).map(|(u, _)| u);
    let Some(base) = base else {
        return reply(Err(fail(404, "not_found", "no runtime manager is attached (process management is off)")));
    };
    // only the routes of the process API: GET list, GET {name}, GET {name}/logs,
    // POST {name}/start|stop|restart; a name is one plain segment
    let parts: Vec<&str> = if rest.is_empty() { vec![] } else { rest.split('/').collect() };
    let name_ok = |n: &str| !n.is_empty() && n.len() <= 64 && n.chars().all(|c| c.is_ascii_alphanumeric() || "._-".contains(c)) && !n.chars().all(|c| c == '.');
    let allowed = match (method.as_str(), parts.as_slice()) {
        ("GET", []) => true,
        ("GET", [n]) | ("GET", [n, "logs"]) => name_ok(n),
        ("POST", [n, "start" | "stop" | "restart"]) => name_ok(n),
        _ => false,
    };
    if !allowed {
        return reply(Err(fail(404, "not_found", "no such process route")));
    }
    let mut url = if rest.is_empty() { format!("{base}/runtime/processes") } else { format!("{base}/runtime/processes/{rest}") };
    // the query passes through as given (`lines` for logs), but only plain key=value pairs
    if let Some(q) = query.filter(|q| q.chars().all(|c| c.is_ascii_alphanumeric() || "=&_-.%".contains(c))) {
        url = format!("{url}?{q}");
    }
    let found = blocking(move || {
        let agent = ureq::AgentBuilder::new().timeout(std::time::Duration::from_secs(30)).build();
        let request = agent.request(method.as_str(), &url).set("content-type", "application/json");
        let answer = if bytes.is_empty() { request.call() } else { request.send_bytes(&bytes) };
        match answer {
            Ok(r) | Err(ureq::Error::Status(_, r)) => Ok((r.status(), r.into_string().unwrap_or_default())),
            Err(e) => Err(e.to_string()),
        }
    })
    .await;
    match found {
        Ok((status, text)) => {
            let status = axum::http::StatusCode::from_u16(status).unwrap_or(axum::http::StatusCode::BAD_GATEWAY);
            (status, [("content-type", "application/json")], text).into_response()
        }
        Err(e) => reply(Err(fail(502, "runtime", format!("the runtime manager did not answer: {e}")))),
    }
}

async fn publish(State(svc): State<Svc>, h: HeaderMap, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let list = v["definitions"].as_array().cloned().unwrap_or_else(|| vec![v.clone()]);
        let mut out = vec![];
        for d in list {
            out.push(svc.publish(&d)?);
        }
        Ok(json!({"published": out}))
    })
}

async fn compile(State(svc): State<Svc>, h: HeaderMap, b: Bytes) -> Response {
    guarded!(svc, h, |_svc: Svc| -> Result<Value, Fail> {
        let d = body(&b)?;
        Ok(match d["kind"].as_str() {
            Some("agent") => {
                let (def, problems) = super::defs::compile_agent(&d);
                json!({"ok": def.is_some(), "problems": problems, "digest": super::defs::digest(&d),
                       "analysis": def.as_ref().map(super::defs::analyse), "graph": def})
            }
            _ => match super::defs::compile_effect(&d) {
                Ok(info) => json!({"ok": true, "problems": [], "info": info, "digest": super::defs::digest(&d)}),
                Err(p) => json!({"ok": false, "problems": p}),
            },
        })
    })
}

/// A page of a list: `?limit=&cursor=` -> `{items, next}` (the cursor is an offset).
fn page(items: Vec<Value>, q: &BTreeMap<String, String>) -> Value {
    let start: usize = q.get("cursor").and_then(|c| c.parse().ok()).unwrap_or(0);
    let limit: usize = q.get("limit").and_then(|c| c.parse().ok()).unwrap_or(100).clamp(1, 1000);
    let n = items.len();
    let got: Vec<Value> = items.into_iter().skip(start).take(limit).collect();
    let next = if start + got.len() < n { json!((start + got.len()).to_string()) } else { Value::Null };
    json!({"items": got, "next": next})
}

fn served(svc: &Svc, kind: &str, id: &str) -> Vec<String> {
    svc.sessions
        .lock()
        .unwrap()
        .values()
        .filter(|s| if kind == "agent" { s.agents.contains(id) } else { s.effects.contains(id) })
        .map(|s| s.id.clone())
        .collect()
}

fn listing(svc: &Svc, kind: &str) -> Result<Value, Fail> {
    let rows = svc.definitions(kind)?;
    let items: Vec<Value> = rows
        .into_iter()
        .map(|r| {
            let id = format!("{}@{}", r["name"].as_str().unwrap_or(""), r["version"].as_str().unwrap_or(""));
            json!({"name": r["name"], "version": r["version"], "digest": r["digest"], "lifecycle": r["lifecycle"],
                   "description": r["definition"]["description"], "served_by": served(svc, kind, &id),
                   "input_schema": r["definition"]["input_schema"], "policy": r["definition"]["policy"],
                   "graph": if kind == "agent" { r["definition"]["states"].clone() } else { Value::Null },
                   "start": r["definition"]["start"], "imports": r["definition"]["imports"], "analysis": r["analysis"]})
        })
        .collect();
    Ok(json!({"items": items, "next": null}))
}

async fn agents(State(svc): State<Svc>, h: HeaderMap) -> Response {
    guarded!(svc, h, |svc: Svc| listing(&svc, "agent"))
}

async fn effects(State(svc): State<Svc>, h: HeaderMap) -> Response {
    guarded!(svc, h, |svc: Svc| listing(&svc, "effect"))
}

async fn definition(State(svc): State<Svc>, h: HeaderMap, Path((kind, name, version)): Path<(String, String, String)>) -> Response {
    guarded!(svc, h, |svc: Svc| svc.definition(&kind, &name, &version))
}

async fn start(State(svc): State<Svc>, h: HeaderMap, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| svc.start(&body(&b)?))
}

fn run_summary(d: &super::RunDoc) -> Value {
    let root = d.state.k.agents.get(&d.id);
    json!({"id": d.id, "agent": d.agent, "status": d.status(), "created": d.created, "updated": d.updated,
           "result": root.and_then(|a| a.result.clone()), "how": root.map(|a| a.how),
           "agents": d.state.k.agents.len(), "promises": d.state.k.proms.len(),
           "attention": attention(d)})
}

fn attention(d: &super::RunDoc) -> Vec<Value> {
    let mut out = vec![];
    for (a, x) in &d.state.k.agents {
        if x.life == entelia_kernel::exec::Life::Faulted {
            out.push(json!({"kind": "fault", "agent": a, "fault": d.faults.get(a)}));
        }
    }
    for (p, i) in &d.state.journal {
        if i.st == crate::exec::InvSt::Unknown {
            out.push(json!({"kind": "unknown", "invocation": p}));
        }
        if i.st == crate::exec::InvSt::Running && d.state.k.proms.get(p).and_then(|r| r.effect.as_deref()) == Some("human:ask") {
            out.push(json!({"kind": "task", "invocation": p}));
        }
    }
    out
}

async fn runs(State(svc): State<Svc>, h: HeaderMap, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let mut docs = svc.runs()?;
        docs.sort_by(|a, b| b.created.partial_cmp(&a.created).unwrap_or(std::cmp::Ordering::Equal));
        let items: Vec<Value> = docs
            .iter()
            .filter(|d| q.get("status").is_none_or(|s| d.status() == s))
            .filter(|d| q.get("agent").is_none_or(|s| d.agent.starts_with(s.as_str())))
            .map(run_summary)
            .collect();
        Ok(page(items, &q))
    })
}

async fn run(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let d = svc.load(&id)?;
        let agents: Vec<Value> = d
            .state
            .k
            .agents
            .iter()
            .map(|(a, x)| {
                let open: Vec<String> = d.state.k.proms.iter().filter(|(p, r)| p.agent == *a && !r.obs.settled()).map(|(p, _)| p.to_string()).collect();
                let children: Vec<&String> = d.state.k.agents.iter().filter(|(_, y)| y.pp.as_ref().is_some_and(|p| p.agent == *a)).map(|(c, _)| c).collect();
                json!({"id": a, "parent": x.pp.as_ref().map(|p| p.agent.clone()), "definition": x.def, "life": x.life, "state": x.st,
                       "step": x.step, "how": x.how, "result": x.result, "data": x.ctx, "input": d.input_of(a),
                       "pending": x.life == entelia_kernel::exec::Life::Active && d.state.snap.get(a).is_none(),
                       "seq": x.seq, "handled": d.state.handled.get(a), "open": open, "children": children,
                       "labels": d.state.k.labels.iter().filter(|((o, _), _)| o == a).map(|((_, l), ps)| (l.clone(), ps.iter().map(|p| p.to_string()).collect::<Vec<_>>())).collect::<BTreeMap<_, _>>(),
                       "inbox": d.state.k.inbox.get(a).map(|i| i.len()).unwrap_or(0),
                       "fault": if x.life == entelia_kernel::exec::Life::Faulted { d.faults.get(a).cloned() } else { None }})
            })
            .collect();
        let mut s = run_summary(&d);
        s["agents"] = json!(agents);
        s["input"] = d.input.clone();
        s["workspace"] = json!(d.workspace);
        s["definitions"] = json!(d.defs.keys().collect::<Vec<_>>());
        Ok(s)
    })
}

async fn promises(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let d = svc.load(&id)?;
        let items: Vec<Value> = d
            .state
            .k
            .proms
            .keys()
            .filter(|p| q.get("agent").is_none_or(|a| p.agent == *a))
            .map(|p| svc.promise_view(&d, p, false))
            .filter(|v| q.get("label").is_none_or(|l| v["label"].as_str() == Some(l)))
            .collect();
        Ok(page(items, &q))
    })
}

async fn steps(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let since: u64 = q.get("cursor").and_then(|c| c.parse().ok()).unwrap_or(0);
        let limit: usize = q.get("limit").and_then(|c| c.parse().ok()).unwrap_or(200).clamp(1, 1000);
        let items = svc.events(since, Some(&id), limit)?;
        let next = if items.len() == limit { items.last().map(|e| e["seq"].to_string()) } else { None };
        Ok(json!({"items": items, "next": next}))
    })
}

async fn signal(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let sig = match v["signal"].as_str() {
            Some("STOP") => Sig::Stop,
            Some("CONT") => Sig::Cont,
            Some("TERM") => Sig::Term,
            Some("KILL") => Sig::Kill,
            Some("USR") => Sig::Usr,
            _ => return Err(fail(400, "bad_request", "signal is STOP, CONT, TERM, KILL or USR")),
        };
        let agent = v["agent"].as_str().unwrap_or(&id).to_string();
        svc.signal(&id, v["operation"].as_str(), &agent, sig, v.get("message").cloned())
    })
}

async fn decide(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let p = v["invocation"].as_str().and_then(Pid::parse).ok_or_else(|| fail(400, "bad_request", "invocation"))?;
        let ok = match v["outcome"].as_str() {
            Some("ok") => true,
            Some("fail") => false,
            _ => return Err(fail(400, "bad_request", "outcome is ok or fail")),
        };
        svc.decide(&id, v["operation"].as_str(), &p, ok, v.get("value").cloned())
    })
}

async fn answer(State(svc): State<Svc>, h: HeaderMap, Path(id): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let p = v["invocation"].as_str().and_then(Pid::parse).ok_or_else(|| fail(400, "bad_request", "invocation"))?;
        svc.answer(&id, v["operation"].as_str(), &p, v["answer"].clone())
    })
}

async fn invocations(State(svc): State<Svc>, h: HeaderMap, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let mut items = vec![];
        for d in svc.runs()? {
            if q.get("run").is_some_and(|r| *r != d.id) {
                continue;
            }
            for (p, i) in &d.state.journal {
                let st = serde_json::to_value(i.st).unwrap();
                if q.get("status").is_some_and(|s| st.as_str() != Some(s)) {
                    continue;
                }
                let r = &d.state.k.proms[p];
                items.push(json!({"id": p, "run": d.id, "agent": p.agent, "effect": r.effect, "version": r.effect.as_ref().and_then(|e| d.state.run.link.get(e)),
                                  "policy": r.effect.as_ref().and_then(|e| d.state.run.effects.get(e)).map(|x| x.policy),
                                  "status": i.st, "ep": i.ep, "args": r.args, "result": i.val, "source": i.src, "decision": i.dec, "error": d.errors.get(p),
                                  "promise": r.obs}));
            }
        }
        Ok(page(items, &q))
    })
}

async fn tasks(State(svc): State<Svc>, h: HeaderMap, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let mut items = vec![];
        for d in svc.runs()? {
            for (p, i) in &d.state.journal {
                let r = &d.state.k.proms[p];
                if r.effect.as_deref() == Some("human:ask") && i.st == crate::exec::InvSt::Running {
                    items.push(json!({"id": p, "run": d.id, "agent": p.agent, "question": r.args.as_ref().map(|a| a["question"].clone()),
                                      "schema": r.args.as_ref().map(|a| a["schema"].clone()), "default": r.args.as_ref().map(|a| a["default"].clone())}));
                }
            }
        }
        Ok(page(items, &q))
    })
}

async fn workers(State(svc): State<Svc>, h: HeaderMap) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let s = svc.sessions.lock().unwrap_or_else(|e| e.into_inner());
        let items: Vec<Value> = s.values().map(|x| json!({"session": x.id, "worker": x.worker, "language": x.language, "agents": x.agents,
                                                           "effects": x.effects, "last_beat": now() - x.last, "started": x.started})).collect();
        Ok(json!({"items": items, "next": null}))
    })
}

async fn events(State(svc): State<Svc>, h: HeaderMap, Query(q): Query<BTreeMap<String, String>>) -> Response {
    if let Err(f) = auth(&svc, &h) {
        return reply(Err(f));
    }
    // `since=latest`: from the newest event on (a client that has just loaded its pages follows
    // only what happens next, without reading the history)
    let latest = || {
        let svc = svc.clone();
        async move { blocking(move || svc.events_head()).await }
    };
    let since: u64 = match h.get("last-event-id").and_then(|v| v.to_str().ok()).and_then(|s| s.parse().ok()) {
        Some(n) => n,
        None if q.get("since").map(String::as_str) == Some("latest") => match latest().await {
            Ok(n) => n,
            Err(f) => return reply(Err(f)),
        },
        None => q.get("since").and_then(|s| s.parse().ok()).unwrap_or(0),
    };
    let run = q.get("run").cloned();
    let sse = h.get("accept").and_then(|v| v.to_str().ok()).is_some_and(|a| a.contains("text/event-stream"));
    if sse {
        let stream = futures_util::stream::unfold((svc.clone(), since, run), |(svc, mut since, run)| async move {
            loop {
                let waker = svc.clone();
                let notified = waker.notify.notified();
                let s2 = svc.clone();
                let r2 = run.clone();
                let got = blocking(move || s2.events(since, r2.as_deref(), 500)).await.unwrap_or_default();
                if !got.is_empty() {
                    since = got.last().and_then(|e| e["seq"].as_u64()).unwrap_or(since);
                    let evs: Vec<Result<SseEvent, Infallible>> = got
                        .into_iter()
                        .map(|e| Ok(SseEvent::default().id(e["seq"].to_string()).event(e["kind"].as_str().unwrap_or("event")).data(e.to_string())))
                        .collect();
                    return Some((futures_util::stream::iter(evs), (svc, since, run)));
                }
                tokio::select! {
                    _ = notified => {}
                    _ = tokio::time::sleep(std::time::Duration::from_secs(15)) => {}
                }
            }
        });
        use futures_util::StreamExt;
        return Sse::new(stream.flatten()).keep_alive(KeepAlive::default()).into_response();
    }
    let wait: f64 = q.get("wait").and_then(|s| s.parse().ok()).unwrap_or(0.0);
    let deadline = now() + wait.min(60.0);
    loop {
        let notified = svc.notify.notified();
        let s2 = svc.clone();
        let r2 = run.clone();
        let got = blocking(move || s2.events(since, r2.as_deref(), 500)).await;
        match got {
            Ok(v) if !v.is_empty() || now() >= deadline => {
                let next = v.last().and_then(|e| e["seq"].as_u64()).unwrap_or(since);
                return reply(Ok(json!({"items": v, "next": next})));
            }
            Err(f) => return reply(Err(f)),
            _ => {}
        }
        tokio::select! {
            _ = notified => {}
            _ = tokio::time::sleep(std::time::Duration::from_secs_f64((deadline - now()).max(0.05))) => {}
        }
    }
}

async fn object(State(svc): State<Svc>, h: HeaderMap, Query(q): Query<BTreeMap<String, String>>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let r = q.get("ref").ok_or_else(|| fail(400, "bad_request", "ref"))?;
        let g = svc.files.object_grant("objects", r, "read", now() + 60.0).map_err(|e| fail(400, "bad_request", e))?;
        let path = g["path"].as_str().ok_or_else(|| fail(501, "unsupported", "this provider gives no path"))?;
        let bytes = std::fs::read(path).map_err(|_| fail(404, "not_found", "no such object"))?;
        use base64::Engine as _;
        Ok(match serde_json::from_slice::<Value>(&bytes) {
            Ok(v) => json!({"json": v}),
            Err(_) => json!({"base64": base64::engine::general_purpose::STANDARD.encode(&bytes)}),
        })
    })
}

// ---- workers -----------------------------------------------------------------------------------

async fn hello(State(svc): State<Svc>, h: HeaderMap, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        if !v["protocol"].as_array().is_some_and(|p| p.iter().any(|x| x == "3")) {
            return Err(fail(400, "protocol", "this engine speaks protocol 3; upgrade the SDK"));
        }
        let mut published = vec![];
        for d in v["publish"].as_array().cloned().unwrap_or_default() {
            published.push(svc.publish(&d)?);
        }
        // what the worker serves: {kind, name, version, digest}; refused if unknown or another digest
        let mut agents = BTreeSet::new();
        let mut effects = BTreeSet::new();
        let mut accepted = vec![];
        let mut refused = vec![];
        for x in v["serves"].as_array().cloned().unwrap_or_default() {
            let (kind, name, version) = (x["kind"].as_str().unwrap_or(""), x["name"].as_str().unwrap_or(""), x["version"].as_str().unwrap_or(""));
            match svc.definition(kind, name, version) {
                Ok(row) if x["digest"].is_null() || x["digest"] == row["digest"] => {
                    let id = format!("{name}@{version}");
                    if kind == "agent" {
                        agents.insert(id);
                    } else {
                        effects.insert(id);
                    }
                    accepted.push(x.clone());
                }
                Ok(row) => refused.push(json!({"serves": x, "reason": format!("published with digest {}", row["digest"])})),
                Err(_) => refused.push(json!({"serves": x, "reason": "not published"})),
            }
        }
        // a worker that reconnects after an engine restart resumes its session (its leases stay)
        let id = v["resume"].as_str().filter(|r| !svc.closed.lock().unwrap_or_else(|e| e.into_inner()).contains(*r)).map(String::from)
            .unwrap_or_else(|| uuid::Uuid::new_v4().simple().to_string());
        let s = Session { id: id.clone(), worker: v["worker_id"].as_str().unwrap_or("worker").into(), language: v["language"].as_str().unwrap_or("").into(),
                          agents, effects, last: now(), started: now() };
        svc.sessions.lock().unwrap_or_else(|e| e.into_inner()).insert(id.clone(), s);
        svc.notify.notify_waiters();
        Ok(json!({"session": id, "heartbeat": svc.beat_ttl / 3.0, "published": published, "accepted": accepted, "refused": refused}))
    })
}

async fn bye(State(svc): State<Svc>, h: HeaderMap, Path(s): Path<String>) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        svc.close(&s);
        Ok(json!({"closed": true}))
    })
}

async fn beat(State(svc): State<Svc>, h: HeaderMap, Path(s): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| -> Result<Value, Fail> {
        let v = body(&b)?;
        let running = v["running"].as_array().cloned().unwrap_or_default();
        svc.beat(&s, &running)
    })
}

async fn poll(State(svc): State<Svc>, h: HeaderMap, Path(s): Path<String>, b: Bytes) -> Response {
    if let Err(f) = auth(&svc, &h) {
        return reply(Err(f));
    }
    let v = match body(&b) {
        Ok(v) => v,
        Err(f) => return reply(Err(f)),
    };
    let wait = v["wait"].as_f64().unwrap_or(20.0).min(60.0);
    let max = v["max"].as_u64().unwrap_or(4).max(1) as usize;
    let kinds: BTreeSet<String> = v["kinds"].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_else(|| ["step", "invoke", "reconcile"].iter().map(|x| x.to_string()).collect());
    let deadline = now() + wait;
    let op = v["operation"].as_str().map(String::from);
    loop {
        let session = match svc.sessions.lock().unwrap_or_else(|e| e.into_inner()).get_mut(&s) {
            Some(x) => {
                x.last = now();
                x.clone()
            }
            None => return reply(Err(fail(404, "session", "no such session: open a new one"))),
        };
        let notified = svc.notify.notified();
        let (s2, k2, op2, sid) = (svc.clone(), kinds.clone(), op.clone(), s.clone());
        // the answer is recorded in the same blocking call that takes the tasks, so a repeat of
        // this poll (its answer was lost, or it is still running) gets the same tasks, never new ones
        let got = blocking(move || {
            let _one = s2.poll_lock.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(op) = &op2 {
                let polls = s2.polls.lock().unwrap_or_else(|e| e.into_inner());
                if let Some((_, t)) = polls.get(&sid).and_then(|l| l.iter().find(|(k, _)| k == op)) {
                    return Ok(t.clone());
                }
            }
            let t = s2.take(&session, max, &k2)?;
            if let (Some(op), false) = (&op2, t.is_empty()) {
                let mut polls = s2.polls.lock().unwrap_or_else(|e| e.into_inner());
                let l = polls.entry(sid).or_default();
                l.push((op.clone(), t.clone()));
                if l.len() > 8 {
                    l.remove(0);
                }
            }
            Ok(t)
        })
        .await;
        match got {
            Ok(t) if !t.is_empty() => return reply(Ok(json!({"tasks": t}))),
            Err(f) => return reply(Err(f)),
            _ => {}
        }
        if now() >= deadline {
            return reply(Ok(json!({"tasks": []})));
        }
        tokio::select! {
            _ = notified => {}
            _ = tokio::time::sleep(std::time::Duration::from_secs_f64((deadline - now()).clamp(0.05, 1.0))) => {}
        }
    }
}

async fn complete(State(svc): State<Svc>, h: HeaderMap, Path(run): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| svc.complete(&run, &body(&b)?))
}

async fn report(State(svc): State<Svc>, h: HeaderMap, Path(run): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| svc.report_result(&run, &body(&b)?))
}

async fn progress(State(svc): State<Svc>, h: HeaderMap, Path(run): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| svc.progress(&run, &body(&b)?))
}

async fn reconciled(State(svc): State<Svc>, h: HeaderMap, Path(run): Path<String>, b: Bytes) -> Response {
    guarded!(svc, h, |svc: Svc| svc.reconciled(&run, &body(&b)?))
}
