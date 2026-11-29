//! `entelia-engine serve --config engine.yaml [--host H] [--port P] [--token T]`
//!
//! The same engine config as `entelia serve` (store, workspace, runtime), the same store format
//! and the same protocol: workers of any language connect to either engine.

mod engine;
mod http;
mod pyjson;
mod schema;
mod store;
mod versions;
mod workspace;

use engine::{now, Config, Engine};
use serde_json::Value;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};

fn usage() -> ! {
    eprintln!("usage: entelia-engine serve --config FILE [--host HOST] [--port PORT] [--token TOKEN]");
    std::process::exit(2)
}

fn number(v: &Value, key: &str, default: f64) -> f64 {
    v.get(key).and_then(Value::as_f64).unwrap_or(default)
}

fn relative(base: &Path, given: &str) -> PathBuf {
    let p = PathBuf::from(given);
    if p.is_absolute() { p } else { base.join(p) }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("serve") {
        if args.first().map(String::as_str) == Some("--version") {
            println!("entelia-engine {}", env!("CARGO_PKG_VERSION"));
            return;
        }
        usage();
    }
    let mut config = None;
    let mut host = "127.0.0.1".to_string();
    let mut port = 8000u16;
    let mut token = std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty());
    let mut i = 1;
    while i < args.len() {
        let value = args.get(i + 1).cloned().unwrap_or_else(|| usage());
        match args[i].as_str() {
            "--config" => config = Some(value),
            "--host" => host = value,
            "--port" => port = value.parse().unwrap_or_else(|_| usage()),
            "--token" => token = Some(value),
            _ => usage(),
        }
        i += 2;
    }
    let config = config.unwrap_or_else(|| usage());
    let text = std::fs::read_to_string(&config).unwrap_or_else(|e| {
        eprintln!("cannot read {config}: {e}");
        std::process::exit(2)
    });
    let doc: Value = serde_yaml::from_str(&text).unwrap_or_else(|e| {
        eprintln!("{config} is not valid YAML: {e}");
        std::process::exit(2)
    });
    // Relative paths resolve against the working directory, as the Python engine does.
    let base = std::env::current_dir().unwrap_or_default();
    let store_cfg = &doc["store"];
    if store_cfg.get("provider").and_then(Value::as_str).unwrap_or("sqlite") != "sqlite" {
        eprintln!("entelia-engine serves the sqlite store only (for now)");
        std::process::exit(2)
    }
    let store_path = relative(&base, store_cfg.get("path").and_then(Value::as_str).unwrap_or(".entelia/state.db"));
    let ws_cfg = &doc["workspace"];
    if ws_cfg.get("provider").and_then(Value::as_str).unwrap_or("local") != "local" {
        eprintln!("entelia-engine serves the local workspace only (for now)");
        std::process::exit(2)
    }
    let ws_root = relative(&base, ws_cfg.get("root").and_then(Value::as_str).unwrap_or(".entelia/workspaces"));
    if let Some(parent) = store_path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let _ = std::fs::create_dir_all(&ws_root);
    let store = store::Store::open(&store_path).unwrap_or_else(|e| {
        eprintln!("cannot open the store {}: {e}", store_path.display());
        std::process::exit(1)
    });
    let rt = &doc["runtime"];
    let heartbeat = std::env::var("ENTELIA_HEARTBEAT").ok().and_then(|v| v.parse().ok()).unwrap_or(5.0);
    let cfg = Config {
        lease_ttl: number(rt, "lease_ttl", 30.0),
        beat: number(rt, "beat", 10.0),
        scan_every: number(rt, "scan_every", 1.0),
        heartbeat,
        pickup: 30.0,
    };
    let runtime = tokio::runtime::Runtime::new().expect("a tokio runtime");
    runtime.block_on(async move {
        let engine = Engine::new(cfg, store, workspace::Workspaces::new(&ws_root));
        tokio::spawn(engine.clone().executor());
        tokio::spawn(engine.clone().expire_loop());
        let app = http::App { engine, token, started: now() };
        let addr: SocketAddr = format!("{host}:{port}").parse().unwrap_or_else(|_| usage());
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap_or_else(|e| {
            eprintln!("cannot listen on {addr}: {e}");
            std::process::exit(1)
        });
        println!("entelia-engine {} serving on http://{addr} (store {})", env!("CARGO_PKG_VERSION"), store_path.display());
        let router = http::router(app).into_make_service_with_connect_info::<SocketAddr>();
        let shutdown = async {
            let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).expect("signals");
            tokio::select! { _ = term.recv() => {}, _ = tokio::signal::ctrl_c() => {} }
        };
        axum::serve(listener, router).with_graceful_shutdown(shutdown).await.expect("serve");
    });
}
