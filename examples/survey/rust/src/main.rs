//! The survey's `inspect` agent and `survey.measure` tool in Rust: the same results as the Python
//! and TypeScript ones (examples/survey/agents.py, ts/inspect.ts), so a Python `survey` can spawn
//! and join Rust children in one durable tree.
//!
//!   cargo run -p survey-inspect -- --url http://127.0.0.1:8080 [--worker-id NAME]

use entelia_sdk::{done, Agent, EffectError, Tool, Worker};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const CRASH_EXIT: i32 = 17;

fn measure() -> Tool {
    Tool::new("survey.measure", "read_only")
        .description("Measure a site: a condition score (0 to 100) and the class it falls in.")
        .input_schema(json!({"type": "object", "properties": {"site": {"type": "string"}}, "required": ["site"]}))
        .handler(|args: Value, _call| async move {
            let site = args["site"].as_str().ok_or_else(|| EffectError::new("invalid", "site is a string"))?.to_string();
            let score = (Sha256::digest(site.as_bytes())[0] as u64 * 100) / 255;
            let grade = if score >= 60 { "good" } else if score >= 30 { "fair" } else { "poor" };
            Ok(json!({"site": site, "score": score, "grade": grade}))
        })
}

fn inspect() -> Agent {
    Agent::new("inspect")
        .version("1.0.0-rs")
        .tools(["survey.measure"])
        .writes(["finding"])
        .state("measure", |ctx, data| async move {
            let site = ctx.input["site"].as_str().unwrap_or("").to_string();
            let found = ctx.call("survey.measure", json!({"site": site})).await?;
            let marker = format!("home/{}/private/crashed", ctx.id);
            let files = ctx.files();
            if ctx.input.get("crash").and_then(Value::as_bool).unwrap_or(false) && !files.exists(&marker).await? {
                files.write(&marker, std::process::id().to_string()).await?;
                std::process::exit(CRASH_EXIT); // a power cut: no cleanup, nothing published
            }
            files.write(&format!("shared/sites/{site}.json"), found.to_string()).await?;
            ctx.write("finding", found).await?;
            Ok((done(), data))
        })
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    let flag = |name: &str| args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned();
    let url = flag("--url").unwrap_or_else(|| "http://127.0.0.1:8080".into());
    let mut worker = Worker::new(&url).agent(inspect()).tool(measure());
    if let Some(id) = flag("--worker-id") {
        worker = worker.worker_id(&id);
    }
    let id = worker.worker_id.clone();
    let served = worker.run_with(|answer| eprintln!("entelia worker {id} (rust) serving {} for {url}", answer["serves"])).await;
    if let Err(e) = served {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
