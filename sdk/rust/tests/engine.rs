//! The Rust SDK on a real engine (skipped without an engine binary: build `entelia-engine` or set
//! ENTELIA_ENGINE_BIN).

mod common;

use common::Engine;
use entelia_sdk::{AgentDef, Client, Running, StateDecl, Worker, FINISH};
use serde_json::{json, Value};
use std::time::Duration;

const WAIT: Duration = Duration::from_secs(60);

async fn everything(url: &str) -> Running {
    Worker::new(url)
        .agent(common::adder())
        .agent(common::total())
        .agent(common::writer())
        .agent(common::careful())
        .agent(common::race())
        .effect(common::add())
        .effect(common::note())
        .effect(common::fail())
        .poll_wait(2.0)
        .start()
        .await
        .expect("the worker opens a session")
}

async fn result(client: &Client, run: &Value) -> Value {
    let row = client.wait(run["run"].as_str().unwrap(), WAIT).await.unwrap();
    assert_eq!(row["status"], "done", "{row}");
    row["result"].clone()
}

#[tokio::test(flavor = "multi_thread")]
async fn emit_pending_and_finish_with_the_effect_worker_coming_later() {
    let Some(engine) = Engine::start().await else { return };
    let client = Client::new(&engine.url);
    client.publish(&[common::add().definition()]).await.unwrap();
    let agents = Worker::new(&engine.url).agent(common::adder()).poll_wait(2.0).start().await.unwrap();
    let run = client.start("demo:add", json!({"a": 2, "b": 5})).await.unwrap();
    let id = run["run"].as_str().unwrap();
    // the agent emits, then its next state finds the sum pending
    let mut pending = false;
    for _ in 0..100 {
        let steps = client.steps(id, 0, 200).await.unwrap();
        pending = steps["items"].as_array().unwrap().iter().any(|e| e["kind"] == "step.pending");
        if pending {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(pending, "the done state ran on a pending sum");
    assert_eq!(client.run(id).await.unwrap()["status"], "running");
    let effects = Worker::new(&engine.url).effect(common::add()).poll_wait(2.0).start().await.unwrap();
    assert_eq!(result(&client, &run).await, json!(7));
    assert!(agents.handled() >= 3);
    agents.stop_within(Duration::from_secs(5)).await;
    effects.stop_within(Duration::from_secs(5)).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn spawn_join_all_and_a_human_task() {
    let Some(engine) = Engine::start().await else { return };
    let worker = everything(&engine.url).await;
    let client = Client::new(&engine.url);
    let run = client.start_with("demo:total", json!({}), entelia_sdk::StartOptions { run: Some("t1".into()), ..Default::default() }).await.unwrap();
    assert_eq!(run["run"], "t1");
    let row = client.wait("t1", WAIT).await.unwrap();
    assert_eq!(row["status"], "attention", "{row}");
    let tasks = client.tasks().await.unwrap();
    let items = tasks["items"].as_array().unwrap();
    assert_eq!(items.len(), 1);
    assert_eq!(items[0]["question"], "Multiply by?");
    client.answer("t1", items[0]["id"].as_str().unwrap(), json!(10)).await.unwrap();
    assert_eq!(result(&client, &run).await, json!({"total": 100}));
    let detail = client.run("t1").await.unwrap();
    let lives: Vec<&str> = detail["agents"].as_array().unwrap().iter().map(|a| a["life"].as_str().unwrap_or("")).collect();
    assert_eq!(lives, vec!["done"; 3]);
    worker.stop_within(Duration::from_secs(5)).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn the_first_of_a_race_wins_before_its_timer() {
    let Some(engine) = Engine::start().await else { return };
    let worker = everything(&engine.url).await;
    let client = Client::new(&engine.url);
    let out = result(&client, &client.start("demo:race", json!({})).await.unwrap()).await;
    let first = out["first"].as_array().unwrap();
    assert_eq!(first.len(), 1);
    assert!([json!(0), json!(2), json!(4)].contains(&first[0]), "{out}");
    worker.stop_within(Duration::from_secs(5)).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn an_effect_error_reaches_the_agent_as_a_failed_promise() {
    let Some(engine) = Engine::start().await else { return };
    let worker = everything(&engine.url).await;
    let client = Client::new(&engine.url);
    let out = result(&client, &client.start("demo:careful", json!({})).await.unwrap()).await;
    assert_eq!(out["status"], "fail");
    assert_eq!(out["error"], json!({"class": "refused", "message": "no stock", "details": {"why": "no stock"}}));
    worker.stop_within(Duration::from_secs(5)).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn an_effect_writes_in_the_runs_workspace() {
    let Some(engine) = Engine::start().await else { return };
    let worker = everything(&engine.url).await;
    let client = Client::new(&engine.url);
    let out = result(&client, &client.start("demo:writer", json!({"text": "hello"})).await.unwrap()).await;
    assert_eq!(out, json!("notes/a.txt"));
    let written: Vec<String> = engine.find("a.txt").iter().filter_map(|p| std::fs::read_to_string(p).ok()).collect();
    assert_eq!(written, vec!["hello".to_string()]);
    worker.stop_within(Duration::from_secs(5)).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_handler_error_or_panic_is_a_fault() {
    let Some(engine) = Engine::start().await else { return };
    let broken = AgentDef::new("demo:broken", "1.0.0")
        .state("go", StateDecl::start().to(["boom"]), |ctx| {
            if ctx.input["panic"] == true {
                panic!("the handler panicked");
            }
            Err("the handler gave up".into())
        })
        .state("boom", StateDecl::new().to([FINISH]), |ctx| Ok(ctx.finish(Value::Null)?));
    let worker = Worker::new(&engine.url).agent(broken).poll_wait(2.0).start().await.unwrap();
    let client = Client::new(&engine.url);
    for (input, reason) in [(json!({}), "the handler gave up"), (json!({"panic": true}), "panic: the handler panicked")] {
        let run = client.start("demo:broken", input).await.unwrap();
        let id = run["run"].as_str().unwrap();
        let row = client.wait(id, WAIT).await.unwrap();
        assert_eq!(row["status"], "attention", "{row}");
        let steps = client.steps(id, 0, 200).await.unwrap();
        let fault = steps["items"].as_array().unwrap().iter().find(|e| e["kind"] == "step.fault").cloned().unwrap_or_default();
        assert!(fault.to_string().contains(reason), "{steps}");
    }
    worker.stop_within(Duration::from_secs(5)).await;
}
