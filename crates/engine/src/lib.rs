//! entelia's engine as a library: the executor, the protocol hub, effect policies and the HTTP
//! API, over the store and workspace ports only. It names no provider: a distribution (the
//! `entelia-engine` crate) registers the store and workspace providers it links, and the
//! configuration chooses among them by name.
//!
//!   entelia-engine serve --config engine.yaml [--host H] [--port P] [--token T]
//!   entelia-engine providers
//!
//! The same engine config as `entelia serve` (store, workspace, runtime), the same store format
//! and the same protocol: workers of any language connect to either engine.

pub mod engine;
pub mod http;
mod operate;
mod servers;
mod schema;
mod versions;

use entelia_effect::EffectFactory;
use entelia_store::StoreFactory;
use entelia_workspace::WorkspaceFactory;
use std::collections::BTreeMap;

use engine::{now, Config, Engine};
use serde_json::Map;
use serde_json::Value;
use std::net::SocketAddr;
use std::path::Path;

fn usage() -> ! {
    eprintln!("usage: entelia-engine serve [--config FILE] [--data-dir DIR] [--host HOST] [--port PORT] [--token TOKEN]\n       entelia-engine providers | probe [--port PORT]");
    std::process::exit(2)
}

/// The providers a distribution offers, by the name a configuration gives them.
#[derive(Default)]
pub struct Providers {
    stores: BTreeMap<String, StoreFactory>,
    workspaces: BTreeMap<String, WorkspaceFactory>,
    effects: BTreeMap<String, EffectFactory>,
    /// The sections a configuration that gives none uses (the distribution's standalone setup).
    defaults: Map<String, Value>,
}

impl Providers {
    pub fn new() -> Providers {
        Providers::default()
    }
    pub fn store(mut self, name: &str, factory: StoreFactory) -> Self {
        self.stores.insert(name.into(), factory);
        self
    }
    pub fn workspace(mut self, name: &str, factory: WorkspaceFactory) -> Self {
        self.workspaces.insert(name.into(), factory);
        self
    }
    /// An effect provider kind (`mcp`: what `POST /v1/mcp` registers).
    pub fn effect(mut self, name: &str, factory: EffectFactory) -> Self {
        self.effects.insert(name.into(), factory);
        self
    }
    /// What a configuration without a `store` or `workspace` section gets, e.g.
    /// `{"provider": "sqlite", "path": "engine.db"}` (relative to the data folder).
    pub fn default_section(mut self, name: &str, section: Value) -> Self {
        self.defaults.insert(name.into(), section);
        self
    }
    fn listing(&self) -> String {
        format!(
            "stores: {}; workspaces: {}; effects: {}",
            self.stores.keys().cloned().collect::<Vec<_>>().join(", "),
            self.workspaces.keys().cloned().collect::<Vec<_>>().join(", "),
            self.effects.keys().cloned().collect::<Vec<_>>().join(", ")
        )
    }
}

/// SIGTERM or Ctrl-C (Ctrl-C, or the console closing, on Windows).
async fn stopped() {
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).expect("signals");
        tokio::select! { _ = term.recv() => {}, _ = tokio::signal::ctrl_c() => {} }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}

/// `GET /health` on this host: what a container health check runs (the image has no curl).
fn probe(port: &str) -> bool {
    use std::io::{Read, Write};
    let Ok(mut stream) = std::net::TcpStream::connect(format!("127.0.0.1:{port}")) else { return false };
    let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(5)));
    if stream.write_all(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").is_err() {
        return false;
    }
    let mut answer = String::new();
    let _ = stream.read_to_string(&mut answer);
    answer.starts_with("HTTP/1.0 200") || answer.starts_with("HTTP/1.1 200")
}

/// A configuration section split into the provider's name and its own settings.
fn section(doc: &Value, name: &str, defaults: &Map<String, Value>) -> (String, Map<String, Value>) {
    let given = doc.get(name).filter(|v| !v.is_null()).or_else(|| defaults.get(name));
    let mut settings = given.and_then(Value::as_object).cloned().unwrap_or_default();
    match settings.remove("provider").and_then(|p| p.as_str().map(String::from)) {
        Some(provider) => (provider, settings),
        None => {
            eprintln!("{name}.provider names the {name} provider (see `entelia-engine providers`)");
            std::process::exit(2)
        }
    }
}

fn number(v: &Value, key: &str, default: f64) -> f64 {
    v.get(key).and_then(Value::as_f64).unwrap_or(default)
}

/// `${NAME}` in a string is the environment variable (an unset one is an error) and
/// `${NAME:-default}` names a default: the Python engine's configuration rule.
fn expand(value: &mut Value) -> Result<(), String> {
    match value {
        Value::String(text) => {
            let mut out = String::new();
            let mut rest = text.as_str();
            while let Some(start) = rest.find("${") {
                out.push_str(&rest[..start]);
                let Some(end) = rest[start..].find('}') else { break };
                let inner = &rest[start + 2..start + end];
                let (name, default) = match inner.split_once(":-") {
                    Some((n, d)) => (n, Some(d)),
                    None => (inner, None),
                };
                match (std::env::var(name).ok(), default) {
                    (Some(v), _) => out.push_str(&v),
                    (None, Some(d)) => out.push_str(d),
                    (None, None) => return Err(format!("environment variable {name} is not set (write ${{{name}:-}} if optional)")),
                }
                rest = &rest[start + end + 1..];
            }
            out.push_str(rest);
            *text = out;
            Ok(())
        }
        Value::Array(items) => items.iter_mut().try_for_each(expand),
        Value::Object(map) => map.values_mut().try_for_each(expand),
        _ => Ok(()),
    }
}

/// The command line of a distribution: `serve`, `providers`, `--version`.
pub fn main_with(providers: Providers) {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("providers") {
        println!("{}", providers.listing());
        return;
    }
    if args.first().map(String::as_str) == Some("probe") {
        let port = args.iter().position(|a| a == "--port").and_then(|i| args.get(i + 1)).cloned().unwrap_or_else(|| "8080".into());
        std::process::exit(if probe(&port) { 0 } else { 1 });
    }
    if args.first().map(String::as_str) != Some("serve") {
        if args.first().map(String::as_str) == Some("--version") {
            println!("entelia-engine {}", env!("CARGO_PKG_VERSION"));
            return;
        }
        usage();
    }
    let mut config: Option<String> = None;
    let mut data_dir = std::env::var("ENTELIA_DATA_DIR").unwrap_or_else(|_| ".entelia".into());
    let mut host = "127.0.0.1".to_string();
    let mut port = 8000u16;
    let mut token = std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty());
    let mut i = 1;
    while i < args.len() {
        let value = args.get(i + 1).cloned().unwrap_or_else(|| usage());
        match args[i].as_str() {
            "--config" => config = Some(value),
            "--data-dir" => data_dir = value,
            "--host" => host = value,
            "--port" => port = value.parse().unwrap_or_else(|_| usage()),
            "--token" => token = Some(value),
            _ => usage(),
        }
        i += 2;
    }
    // without a configuration: the distribution's standalone setup in the data folder
    let (mut doc, base) = match &config {
        None => {
            let _ = std::fs::create_dir_all(&data_dir);
            (serde_json::json!({}), Path::new(&data_dir).to_path_buf())
        }
        Some(config) => {
            let text = std::fs::read_to_string(config).unwrap_or_else(|e| {
                eprintln!("cannot read {config}: {e}");
                std::process::exit(2)
            });
            let doc: Value = serde_yaml::from_str(&text).unwrap_or_else(|e| {
                eprintln!("{config} is not valid YAML: {e}");
                std::process::exit(2)
            });
            // relative paths resolve against the configuration's folder, as the Python engine does
            (doc, Path::new(config).parent().map(Path::to_path_buf).unwrap_or_default())
        }
    };
    if let Err(e) = expand(&mut doc) {
        eprintln!("the configuration: {e}");
        std::process::exit(2)
    }
    let (store_kind, store_settings) = section(&doc, "store", &providers.defaults);
    let Some(open_store) = providers.stores.get(&store_kind) else {
        eprintln!("no store provider {store_kind:?} in this entelia-engine ({})", providers.listing());
        std::process::exit(2)
    };
    let store = open_store(&store_settings, &base).unwrap_or_else(|e| {
        eprintln!("cannot open the {store_kind} store: {e}");
        std::process::exit(1)
    });
    let (ws_kind, ws_settings) = section(&doc, "workspace", &providers.defaults);
    let Some(open_workspace) = providers.workspaces.get(&ws_kind) else {
        eprintln!("no workspace provider {ws_kind:?} in this entelia-engine ({})", providers.listing());
        std::process::exit(2)
    };
    let files = open_workspace(&ws_settings, &base).unwrap_or_else(|e| {
        eprintln!("cannot open the {ws_kind} workspace: {e}");
        std::process::exit(1)
    });
    let described = format!("store {}, workspace {}", store.describe(), files.describe());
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
        let engine = Engine::new(cfg, store, files, providers.effects);
        engine.restore_servers().await;
        tokio::spawn(engine.clone().executor());
        tokio::spawn(engine.clone().expire_loop());
        let app = http::App { engine, token, started: now() };
        let addr: SocketAddr = format!("{host}:{port}").parse().unwrap_or_else(|_| usage());
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap_or_else(|e| {
            eprintln!("cannot listen on {addr}: {e}");
            std::process::exit(1)
        });
        println!("entelia-engine {} serving on http://{addr} ({described})", env!("CARGO_PKG_VERSION"));
        let router = http::router(app).into_make_service_with_connect_info::<SocketAddr>();
        axum::serve(listener, router).with_graceful_shutdown(stopped()).await.expect("serve");
    });
}
