//! The survey's Rust worker: the `survey:inspect-rs` agent and the `survey:record` effect. A
//! Python `survey:run` spawns and joins its children here and in TypeScript, in one durable tree.
//!
//!   cargo run -p survey-inspect -- --url http://127.0.0.1:8080 [--crash-marker DIR]
//!
//! With `--crash-marker DIR`, the first inspection of a site whose input says `crash` ends the
//! process in the middle of its state (a power cut): the engine gives the step to the next worker.

use entelia_sdk::{done, Agent, Effect, EffectError, Worker};
use serde_json::{json, Value};

fn record() -> Effect {
    Effect::new("survey:record", "1.0.0", "idempotent")
        .description("Write a site's finding to the run's workspace.")
        .workspace("write")
        .input_schema(json!({"type": "object", "properties": {"site": {"type": "string"}, "finding": {"type": "object"}}, "required": ["site", "finding"]}))
        .handler(|args: Value, ctx| async move {
            let site = args["site"].as_str().ok_or_else(|| EffectError::new("invalid", "site is a string"))?.to_string();
            let workspace = ctx.workspace.ok_or_else(|| EffectError::new("invalid", "no workspace"))?;
            let path = format!("sites/{site}.json");
            workspace.write(&path, args["finding"].to_string()).await.map_err(|e| EffectError::new("failed", e.to_string()))?;
            Ok(json!(path))
        })
}

fn inspect(crash_marker: Option<String>) -> Agent {
    Agent::new("survey:inspect-rs", "1.0.0")
        .requires("survey:measure", "^1")
        .requires("survey:record", "^1")
        .state("inspect", move |ctx, data| {
            let crash_marker = crash_marker.clone();
            async move {
                let site = ctx.input["site"].as_str().unwrap_or("").to_string();
                let found = ctx.effect("survey:measure", json!({"site": site})).await?;
                if let (Some(dir), true) = (&crash_marker, ctx.input["crash"].as_bool().unwrap_or(false)) {
                    let marker = std::path::Path::new(dir).join(format!("{}.crashed", ctx.agent_id.replace('/', "_")));
                    if !marker.exists() {
                        std::fs::write(&marker, std::process::id().to_string())?;
                        std::process::exit(17); // a power cut: no cleanup, nothing committed
                    }
                }
                let path = ctx.effect("survey:record", json!({"site": site, "finding": found})).await?;
                Ok((done(json!({"site": site, "grade": found["grade"], "score": found["score"], "file": path, "by": "rust"})), data))
            }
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
