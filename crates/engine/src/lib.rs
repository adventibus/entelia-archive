//! entelia's engine as a library: the control plane of protocol 2 (docs/protocol.md) over the
//! store and workspace ports only. It names no provider: a distribution (the `entelia-engine`
//! crate) registers the providers it links, and the configuration chooses among them by name.
//!
//!   entelia-engine serve [--config FILE | --data-dir DIR] [--host H] [--port P] [--token T]
//!   entelia-engine token add NAME (--scope S… | --worker) [--prefix P] [--config FILE | --data-dir DIR]
//!   entelia-engine providers | probe [--port PORT] | --version

pub mod core;
pub mod http;
mod identity;
mod invoke;
mod operate;
mod registry;
mod scheduler;
mod schema;
mod versions;
mod workspaces;

pub use invoke::{sign, verify};

use entelia_store::{Store, StoreFactory};
use entelia_workspace::{Workspace, WorkspaceFactory};
use std::collections::BTreeMap;

use crate::core::{now, Config, Engine};
use serde_json::Map;
use serde_json::Value;
use std::net::SocketAddr;
use std::path::Path;

fn usage() -> ! {
    eprintln!("usage: entelia-engine serve [--config FILE | --data-dir DIR] [--host HOST] [--port PORT] [--token TOKEN]\n       entelia-engine token add NAME (--scope read|control|admin ... | --worker) [--prefix P] [--config FILE | --data-dir DIR]\n       entelia-engine providers | probe [--port PORT] | --version");
    std::process::exit(2)
}

/// The providers a distribution offers, by the name a configuration gives them.
#[derive(Default)]
pub struct Providers {
    stores: BTreeMap<String, StoreFactory>,
    workspaces: BTreeMap<String, WorkspaceFactory>,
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
    /// What a configuration without a `store` or `workspace` section gets, e.g.
    /// `{"provider": "sqlite", "path": "engine.db"}` (relative to the data folder).
    pub fn default_section(mut self, name: &str, section: Value) -> Self {
        self.defaults.insert(name.into(), section);
        self
    }
    fn listing(&self) -> String {
        format!(
            "stores: {}; workspaces: {}",
            self.stores.keys().cloned().collect::<Vec<_>>().join(", "),
            self.workspaces.keys().cloned().collect::<Vec<_>>().join(", ")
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
    if stream.write_all(b"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").is_err() {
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

struct Opened {
    doc: Value,
    store: Store,
    files: Box<dyn Workspace>,
    store_kind: String,
    workspace_kind: String,
}

fn flag(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned()
}

/// Open the store and workspace a configuration (or the standalone data folder) names.
fn open(args: &[String], providers: &Providers) -> Opened {
    let config = flag(args, "--config");
    let data_dir = flag(args, "--data-dir").or_else(|| std::env::var("ENTELIA_DATA_DIR").ok()).unwrap_or_else(|| ".entelia".into());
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
            // relative paths resolve against the configuration's folder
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
    let (workspace_kind, ws_settings) = section(&doc, "workspace", &providers.defaults);
    let Some(open_workspace) = providers.workspaces.get(&workspace_kind) else {
        eprintln!("no workspace provider {workspace_kind:?} in this entelia-engine ({})", providers.listing());
        std::process::exit(2)
    };
    let files = open_workspace(&ws_settings, &base).unwrap_or_else(|e| {
        eprintln!("cannot open the {workspace_kind} workspace: {e}");
        std::process::exit(1)
    });
    Opened { doc, store, files, store_kind, workspace_kind }
}

fn config_of(doc: &Value) -> Config {
    let rt = &doc["runtime"];
    Config {
        lease_ttl: number(rt, "lease_ttl", 30.0),
        beat: number(rt, "beat", 10.0),
        scan_every: number(rt, "scan_every", 0.5),
        heartbeat: std::env::var("ENTELIA_HEARTBEAT").ok().and_then(|v| v.parse().ok()).unwrap_or_else(|| number(rt, "heartbeat", 5.0)),
        pickup: number(rt, "pickup", 30.0),
        grace: number(rt, "invocation_grace", 30.0),
    }
}

/// The command line of a distribution: `serve`, `token`, `providers`, `probe`, `--version`.
pub fn main_with(providers: Providers) {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("providers") => {
            println!("{}", providers.listing());
            return;
        }
        Some("probe") => std::process::exit(if probe(&flag(&args, "--port").unwrap_or_else(|| "8080".into())) { 0 } else { 1 }),
        Some("--version") => {
            println!("entelia-engine {}", env!("CARGO_PKG_VERSION"));
            return;
        }
        Some("token") if args.get(1).map(String::as_str) == Some("add") => {
            let Some(name) = args.get(2).filter(|n| !n.starts_with("--")) else { usage() };
            let scopes: Vec<String> = args.windows(2).filter(|w| w[0] == "--scope").map(|w| w[1].clone()).collect();
            let opened = open(&args, &providers);
            let engine = Engine::new(config_of(&opened.doc), opened.store, opened.files, &opened.store_kind, &opened.workspace_kind);
            let body = serde_json::json!({"name": name, "scopes": scopes, "worker": args.iter().any(|a| a == "--worker"),
                                          "prefix": flag(&args, "--prefix"), "secret": flag(&args, "--secret")});
            match engine.add_token(&body) {
                Ok(made) => println!("{}", made["token"].as_str().unwrap_or("")),
                Err(e) => {
                    eprintln!("{}", e.message);
                    std::process::exit(1)
                }
            }
            return;
        }
        Some("serve") => {}
        _ => usage(),
    }
    let host = flag(&args, "--host").unwrap_or_else(|| "127.0.0.1".into());
    let port: u16 = flag(&args, "--port").map(|p| p.parse().unwrap_or_else(|_| usage())).unwrap_or(8000);
    let token = flag(&args, "--token").or_else(|| std::env::var("ENTELIA_TOKEN").ok().filter(|t| !t.is_empty()));
    let opened = open(&args, &providers);
    let described = format!("store {}, workspace {}", opened.store.describe(), opened.files.describe());
    let cfg = config_of(&opened.doc);
    let runtime = tokio::runtime::Runtime::new().expect("a tokio runtime");
    runtime.block_on(async move {
        let engine = Engine::new(cfg, opened.store, opened.files, &opened.store_kind, &opened.workspace_kind);
        tokio::spawn(engine.clone().executor());
        tokio::spawn(engine.clone().expire_loop());
        let app = http::App { engine, token, started: now() };
        let addr: SocketAddr = format!("{host}:{port}").parse().unwrap_or_else(|_| usage());
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap_or_else(|e| {
            eprintln!("cannot listen on {addr}: {e}");
            std::process::exit(1)
        });
        let bound = listener.local_addr().unwrap_or(addr);
        println!("entelia-engine {} serving on http://{bound} ({described})", env!("CARGO_PKG_VERSION"));
        use std::io::Write as _;
        let _ = std::io::stdout().flush();
        let router = http::router(app).into_make_service_with_connect_info::<SocketAddr>();
        axum::serve(listener, router).with_graceful_shutdown(stopped()).await.expect("serve");
    });
}
