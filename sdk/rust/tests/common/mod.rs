//! The agents and effects the tests run (the same as sdk/python/tests/demo.py), and an engine
//! process to run them on.
#![allow(dead_code)]

use entelia_sdk::{all, call, child, first, timer, AgentDef, EffectDef, EffectError, StateDecl, FAIL, FINISH};
use serde_json::json;
use std::path::{Path, PathBuf};
use std::process::{Child as Process, Command, Stdio};
use std::time::{Duration, Instant};

// ---- effects ---------------------------------------------------------------------------------

pub fn add() -> EffectDef {
    EffectDef::new("math:add", "1.0.0", "read_only")
        .description("Add two numbers.")
        .input_schema(json!({"properties": {"a": {"title": "A", "type": "number"}, "b": {"title": "B", "type": "number"}},
                             "required": ["a", "b"], "type": "object"}))
        .output_schema(json!({"type": "number"}))
        .handler(|_ctx, args| async move { Ok(json!(args["a"].as_f64().unwrap_or(0.0) + args["b"].as_f64().unwrap_or(0.0))) })
}

pub fn note() -> EffectDef {
    EffectDef::new("files:note", "1.0.0", "idempotent")
        .description("Write a file in the run's workspace.")
        .workspace("write")
        .input_schema(json!({"properties": {"path": {"title": "Path", "type": "string"}, "text": {"title": "Text", "type": "string"}},
                             "required": ["path", "text"], "type": "object"}))
        .output_schema(json!({"type": "string"}))
        .handler(|ctx, args| async move {
            let workspace = ctx.workspace.ok_or_else(|| EffectError::new("invalid", "no workspace was granted"))?;
            let path = args["path"].as_str().unwrap_or("").to_string();
            workspace.write(&path, args["text"].as_str().unwrap_or("")).await.map_err(|e| EffectError::failed(e.to_string()))?;
            Ok(json!(path))
        })
}

pub fn fail() -> EffectDef {
    EffectDef::new("demo:fail", "1.0.0", "read_only")
        .input_schema(json!({"properties": {"why": {"title": "Why", "type": "string"}}, "required": ["why"], "type": "object"}))
        .output_schema(json!({"type": "string"}))
        .handler(|_ctx, args| async move {
            let why = args["why"].as_str().unwrap_or("").to_string();
            Err(EffectError::new("refused", why.clone()).details(json!({"why": why})))
        })
}

// ---- agents ----------------------------------------------------------------------------------

/// Adds its two inputs with one effect call.
pub fn adder() -> AgentDef {
    AgentDef::new("demo:add", "1.0.0")
        .description("Adds its two inputs with one effect call.")
        .import_effect("plus", "math:add", "^1")
        .state("add", StateDecl::start().to(["done"]).uses("plus", 1), |ctx| {
            Ok(ctx.emit([call("plus", json!({"a": ctx.input["a"], "b": ctx.input["b"]}))], "sum", "done")?)
        })
        .state("done", StateDecl::new().to([FINISH, FAIL]), |ctx| {
            let s = ctx.promises("sum");
            if !s.all_resolved() {
                return Ok(ctx.pending());
            }
            Ok(if s[0].ok() { ctx.finish(s[0].value.clone())? } else { ctx.fail(s[0].error.clone())? })
        })
}

/// Spawns two adders, joins both, asks for a factor, and multiplies.
pub fn total() -> AgentDef {
    AgentDef::new("demo:total", "1.0.0")
        .description("Spawns two adders, joins both, asks for a factor, and multiplies.")
        .import_agent("adder", "demo:add", "^1")
        .import_effect("ask", "human:ask", "^1")
        .state("split", StateDecl::start().to(["gather"]).uses("adder", 2), |ctx| {
            Ok(ctx.spawn([child("adder", json!({"a": 1, "b": 2})), child("adder", json!({"a": 3, "b": 4}))], "parts", "gather")?)
        })
        .state("gather", StateDecl::new().to(["scale"]), |ctx| {
            if !ctx.joinable(&all("parts")) {
                return Ok(ctx.pending());
            }
            Ok(ctx.join(&all("parts"), "scale")?)
        })
        .state("scale", StateDecl::new().to(["multiply"]).uses("ask", 1), |ctx| {
            let sum: i64 = ctx.results("parts").iter().filter_map(|r| r.value.as_i64()).sum();
            ctx.data.insert("sum".into(), json!(sum));
            Ok(ctx.emit([call("ask", json!({"question": "Multiply by?", "schema": {"type": "integer"}}))], "factor", "multiply")?)
        })
        .state("multiply", StateDecl::new().to([FINISH]), |ctx| {
            let f = ctx.promises("factor");
            if !f.all_resolved() {
                return Ok(ctx.pending());
            }
            let sum = ctx.data["sum"].as_i64().unwrap_or(0);
            Ok(ctx.finish(json!({"total": sum * f[0].value.as_i64().unwrap_or(0)}))?)
        })
}

pub fn writer() -> AgentDef {
    AgentDef::new("demo:writer", "1.0.0")
        .workspace("write")
        .import_effect("write", "files:note", "^1")
        .state("go", StateDecl::start().to(["done"]).uses("write", 1), |ctx| {
            Ok(ctx.emit([call("write", json!({"path": "notes/a.txt", "text": ctx.input["text"]}))], "w", "done")?)
        })
        .state("done", StateDecl::new().to([FINISH]), |ctx| {
            let w = ctx.promises("w");
            Ok(if w.all_resolved() { ctx.finish(w[0].value.clone())? } else { ctx.pending() })
        })
}

/// An effect error reaches the agent as a failed promise with its class.
pub fn careful() -> AgentDef {
    AgentDef::new("demo:careful", "1.0.0")
        .description("An effect error reaches the agent as a failed promise with its class.")
        .import_effect("bad", "demo:fail", "^1")
        .state("try_it", StateDecl::start().to(["check"]).uses("bad", 1), |ctx| Ok(ctx.emit([call("bad", json!({"why": "no stock"}))], "try", "check")?))
        .state("check", StateDecl::new().to([FINISH]), |ctx| {
            let t = ctx.promises("try");
            if !t.all_resolved() {
                return Ok(ctx.pending());
            }
            Ok(ctx.finish(json!({"status": t[0].status, "error": t[0].error}))?)
        })
}

/// First of three adders wins; a timer bounds the wait; the losers are cancelled.
pub fn race() -> AgentDef {
    AgentDef::new("demo:race", "1.0.0")
        .description("First of three adders wins; a timer bounds the wait; the losers are cancelled.")
        .import_effect("plus", "math:add", "^1")
        .state("go", StateDecl::start().to(["arm"]).uses("plus", 3), |ctx| {
            Ok(ctx.emit((0..3).map(|i| call("plus", json!({"a": i, "b": i}))), "tries", "arm")?)
        })
        .state("arm", StateDecl::new().to(["wait"]), |ctx| Ok(ctx.emit([timer(30.0)], "deadline", "wait")?))
        .state("wait", StateDecl::new().to(["take", "late"]), |ctx| {
            if ctx.joinable(&first("tries")) {
                return Ok(ctx.join(&first("tries"), "take")?);
            }
            if ctx.joinable(&all("deadline")) {
                return Ok(ctx.join(&all("deadline"), "late")?);
            }
            Ok(ctx.pending())
        })
        .state("take", StateDecl::new().to([FINISH]), |ctx| Ok(ctx.finish(json!({"first": ctx.results("tries").into_iter().map(|r| r.value).collect::<Vec<_>>()}))?))
        .state("late", StateDecl::new().to([FAIL]), |ctx| Ok(ctx.fail(json!("too late"))?))
}

// ---- an engine process -----------------------------------------------------------------------

/// An engine on a fresh data folder; killed (and its folder removed) when dropped.
pub struct Engine {
    pub url: String,
    pub data: PathBuf,
    process: Process,
}

fn binary() -> Option<PathBuf> {
    let found = match std::env::var("ENTELIA_ENGINE_BIN") {
        Ok(b) if !b.is_empty() => PathBuf::from(b),
        _ => Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/debug/entelia-engine"),
    };
    found.is_file().then_some(found)
}

impl Engine {
    /// A running engine, or None (the test is skipped) when there is no engine binary.
    pub async fn start() -> Option<Engine> {
        let Some(bin) = binary() else {
            eprintln!("skipped: no engine binary (build entelia-engine or set ENTELIA_ENGINE_BIN)");
            return None;
        };
        let port = std::net::TcpListener::bind("127.0.0.1:0").ok()?.local_addr().ok()?.port();
        let data = std::env::temp_dir().join(format!("entelia-rust-sdk-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&data).ok()?;
        let log = std::fs::File::create(data.join("engine.log")).ok()?;
        let process = Command::new(bin)
            .args(["serve", "--port", &port.to_string(), "--data-dir"])
            .arg(data.join("data"))
            .stdout(Stdio::from(log.try_clone().ok()?))
            .stderr(Stdio::from(log))
            .spawn()
            .expect("the engine starts");
        let engine = Engine { url: format!("http://127.0.0.1:{port}"), data, process };
        let deadline = Instant::now() + Duration::from_secs(30);
        let http = reqwest::Client::new();
        loop {
            if let Ok(r) = http.get(format!("{}/api/health", engine.url)).timeout(Duration::from_secs(1)).send().await {
                if r.status().as_u16() < 500 {
                    return Some(engine);
                }
            }
            assert!(Instant::now() < deadline, "the engine did not answer: {}", std::fs::read_to_string(engine.data.join("engine.log")).unwrap_or_default());
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    /// The files under the data folder whose name is `name`.
    pub fn find(&self, name: &str) -> Vec<PathBuf> {
        let mut found = vec![];
        let mut stack = vec![self.data.clone()];
        while let Some(dir) = stack.pop() {
            for entry in std::fs::read_dir(&dir).into_iter().flatten().flatten() {
                let path = entry.path();
                if path.is_dir() {
                    stack.push(path);
                } else if path.file_name().is_some_and(|n| n == name) {
                    found.push(path);
                }
            }
        }
        found
    }
}

impl Drop for Engine {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        let _ = std::fs::remove_dir_all(&self.data);
    }
}
