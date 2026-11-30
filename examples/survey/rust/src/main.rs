//! The survey's Rust worker: the `survey:inspect-rs` agent and the `survey:record` effect. A
//! `survey:run` spawns and joins its children here and in other languages, in one durable tree.
//!
//!   cargo run -p survey-inspect -- --url http://127.0.0.1:8080 [--crash-marker DIR]
//!
//! With `--crash-marker DIR`, the first inspection of a site whose input says `crash` ends the
//! process in the middle of its state (a power cut): the engine gives the step to the next worker.

use entelia_sdk::{call, AgentDef, EffectDef, EffectError, StateDecl, Worker, FAIL, FINISH};
use serde_json::{json, Value};

fn record() -> EffectDef {
    EffectDef::new("survey:record", "1.0.0", "idempotent")
        .description("Write a site's finding to the run's workspace.")
        .workspace("write")
        .input_schema(json!({"type": "object", "properties": {"site": {"type": "string"}, "finding": {"type": "object"}}, "required": ["site", "finding"]}))
        .handler(|ctx, args: Value| async move {
            let site = args["site"].as_str().ok_or_else(|| EffectError::new("invalid", "site is a string"))?.to_string();
            let workspace = ctx.workspace.ok_or_else(|| EffectError::new("invalid", "no workspace"))?;
            let path = format!("sites/{site}.json");
            workspace.write(&path, args["finding"].to_string()).await.map_err(|e| EffectError::failed(e.to_string()))?;
            Ok(json!(path))
        })
}

fn inspect(crash_marker: Option<String>) -> AgentDef {
    AgentDef::new("survey:inspect-rs", "1.0.0")
        .workspace("write")
        .import_effect("measure", "survey:measure", "^1")
        .import_effect("record", "survey:record", "^1")
        .state("inspect", StateDecl::start().to(["record"]).uses("measure", 1), |ctx| {
            Ok(ctx.emit([call("measure", json!({"site": ctx.input["site"]}))], "measure", "record")?)
        })
        .state("record", StateDecl::new().to(["report", FAIL]).uses("record", 1), move |ctx| {
            let m = ctx.promises("measure");
            if !m.all_resolved() {
                return Ok(ctx.pending());
            }
            if !m[0].ok() {
                return Ok(ctx.fail(m[0].error.clone())?);
            }
            if let (Some(dir), true) = (&crash_marker, ctx.input["crash"].as_bool().unwrap_or(false)) {
                let marker = std::path::Path::new(dir).join(format!("{}.crashed", ctx.agent.replace('/', "_")));
                if !marker.exists() {
                    std::fs::write(&marker, std::process::id().to_string())?;
                    std::process::exit(17); // a power cut: no cleanup, nothing committed
                }
            }
            ctx.data.insert("finding".into(), m[0].value.clone());
            Ok(ctx.emit([call("record", json!({"site": ctx.input["site"], "finding": m[0].value}))], "record", "report")?)
        })
        .state("report", StateDecl::new().to([FINISH, FAIL]), |ctx| {
            let r = ctx.promises("record");
            if !r.all_resolved() {
                return Ok(ctx.pending());
            }
            if !r[0].ok() {
                return Ok(ctx.fail(r[0].error.clone())?);
            }
            let found = &ctx.data["finding"];
            let result = json!({"site": ctx.input["site"], "grade": found["grade"], "score": found["score"], "file": r[0].value, "by": "rust"});
            Ok(ctx.finish(result)?)
        })
}

#[tokio::main]
async fn main() -> entelia_sdk::Result<()> {
    let args: Vec<String> = std::env::args().collect();
    let flag = |name: &str| args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned();
    let url = flag("--url").unwrap_or_else(|| "http://127.0.0.1:8080".into());
    let mut worker = Worker::new(&url).agent(inspect(flag("--crash-marker"))).effect(record()).poll_wait(2.0);
    if let Some(id) = flag("--worker-id") {
        worker = worker.worker_id(&id);
    }
    println!("survey-inspect: rust worker -> {url}");
    worker.run().await
}
