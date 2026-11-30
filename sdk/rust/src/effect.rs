//! Effects: the outside world, reached only through the engine.
//!
//! ```
//! use entelia_sdk::EffectDef;
//! use serde_json::json;
//!
//! let add = EffectDef::new("math:add", "1.0.0", "read_only")
//!     .description("Add two numbers.")
//!     .input_schema(json!({"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]}))
//!     .handler(|_ctx, args| async move { Ok(json!(args["a"].as_f64().unwrap_or(0.0) + args["b"].as_f64().unwrap_or(0.0))) });
//! assert!(add.digest().starts_with("sha256:"));
//! ```
//!
//! An agent never calls an effect: its transition emits an invocation, which the engine hands to a
//! worker serving the effect after the transition commits. The policy says what a repeat means
//! (there is no default, because a wrong one breaks recovery):
//!
//! - `read_only`: no side effect, run again freely
//! - `idempotent`: running twice is the same as once
//! - `deduplicated`: the effect takes the invocation key (`ctx.key`) and applies each key once
//! - `non_repeatable`: run at most once; a lost run is Unknown, never re-run by the engine
//!
//! The result is written to the object the engine grants (never sent inline) and reported by
//! reference.

use crate::protocol::{canonical, sha256, Workspace};
use serde_json::{json, Value};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

pub const POLICIES: [&str; 4] = ["read_only", "idempotent", "deduplicated", "non_repeatable"];
const WORKSPACE_NEEDS: [&str; 3] = ["none", "read", "write"];

type BoxFuture<T> = Pin<Box<dyn Future<Output = T> + Send>>;

/// An effect failed. `class` classifies it (`failed`, `invalid`, `unavailable`, `refused`,
/// `blocked`, `indeterminate`); the agent sees `{class, message, details}` as the promise's error.
#[derive(Debug, Clone, PartialEq)]
pub struct EffectError {
    pub class: String,
    pub message: String,
    pub details: Value,
}

impl EffectError {
    pub fn new(class: &str, message: impl Into<String>) -> EffectError {
        EffectError { class: class.into(), message: message.into(), details: Value::Null }
    }

    /// A failure of class `failed`.
    pub fn failed(message: impl Into<String>) -> EffectError {
        EffectError::new("failed", message)
    }

    pub fn details(mut self, details: Value) -> EffectError {
        self.details = details;
        self
    }

    pub fn to_json(&self) -> Value {
        json!({"class": self.class, "message": self.message, "details": self.details})
    }
}

impl std::fmt::Display for EffectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ({})", self.message, self.class)
    }
}

impl std::error::Error for EffectError {}

/// What an effect sees of its invocation.
#[derive(Clone)]
pub struct EffectContext {
    pub invocation: String,
    pub effect: String,
    pub version: String,
    /// The invocation key (a deduplicated effect applies each key once).
    pub key: String,
    pub run: String,
    pub attempt: u64,
    pub args: Value,
    pub workspace: Option<Workspace>,
    pub(crate) cancelled: Arc<AtomicBool>,
    pub(crate) progress: Arc<dyn Fn(String, Option<f64>) + Send + Sync>,
}

impl std::fmt::Debug for EffectContext {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("EffectContext").field("invocation", &self.invocation).field("effect", &self.effect).field("key", &self.key).finish()
    }
}

impl EffectContext {
    /// A context for calling an effect's handler outside a worker (tests).
    pub fn detached(invocation: &str, effect: &str, version: &str, args: Value) -> EffectContext {
        EffectContext {
            invocation: invocation.into(),
            effect: effect.into(),
            version: version.into(),
            key: invocation.into(),
            run: String::new(),
            attempt: 1,
            args,
            workspace: None,
            cancelled: Arc::new(AtomicBool::new(false)),
            progress: Arc::new(|_, _| {}),
        }
    }

    /// The agent that invoked it.
    pub fn agent(&self) -> &str {
        self.invocation.rsplit_once('/').map(|(a, _)| a).unwrap_or("")
    }

    /// The agent cancelled this invocation (a request: stop if you can).
    pub fn cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }

    /// Report progress (also renews the invocation's lease).
    pub fn progress(&self, message: &str, fraction: Option<f64>) {
        (self.progress)(message.into(), fraction)
    }
}

/// A reconcile hook's answer: what became of the invocation key at the provider.
#[derive(Debug, Clone, PartialEq)]
pub enum Reconciled {
    /// The key was applied; this is that execution's result.
    Applied(Value),
    /// The key was applied, and that execution failed.
    AppliedFailed,
    /// The key was never applied, and the provider now refuses it.
    Absent,
}

pub(crate) type EffectHandler = Arc<dyn Fn(EffectContext, Value) -> BoxFuture<Result<Value, EffectError>> + Send + Sync>;
pub(crate) type ReconcileHandler = Arc<dyn Fn(EffectContext) -> BoxFuture<Result<Reconciled, EffectError>> + Send + Sync>;

/// An effect: its declaration and the function that carries it out.
#[derive(Clone)]
pub struct EffectDef {
    pub name: String,
    pub version: String,
    pub policy: String,
    timeout: f64,
    workspace: String,
    description: String,
    input_schema: Value,
    output_schema: Option<Value>,
    pub(crate) handler: Option<EffectHandler>,
    pub(crate) reconcile: Option<ReconcileHandler>,
}

impl std::fmt::Debug for EffectDef {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("EffectDef").field("name", &self.name).field("version", &self.version).field("policy", &self.policy).finish()
    }
}

impl EffectDef {
    /// `name` is `<namespace>:<operation>`; `policy` is read_only, idempotent, deduplicated or
    /// non_repeatable (what a repeat of the call means).
    pub fn new(name: &str, version: &str, policy: &str) -> EffectDef {
        EffectDef {
            name: name.into(),
            version: version.into(),
            policy: policy.into(),
            timeout: 60.0,
            workspace: "none".into(),
            description: String::new(),
            input_schema: json!({"type": "object", "properties": {}}),
            output_schema: None,
            handler: None,
            reconcile: None,
        }
    }

    pub fn description(mut self, text: &str) -> Self {
        self.description = text.trim().into();
        self
    }

    /// The JSON schema of its arguments (default: any object).
    pub fn input_schema(mut self, schema: Value) -> Self {
        self.input_schema = schema;
        self
    }

    /// The JSON schema of its result (default: none declared).
    pub fn output_schema(mut self, schema: Value) -> Self {
        self.output_schema = Some(schema);
        self
    }

    /// The run's workspace this effect needs: none (the default), read or write.
    pub fn workspace(mut self, need: &str) -> Self {
        self.workspace = need.into();
        self
    }

    pub fn timeout(mut self, seconds: f64) -> Self {
        self.timeout = seconds;
        self
    }

    /// What carries it out: given the context and the arguments, the result or an error.
    pub fn handler<F, Fut>(mut self, run: F) -> Self
    where
        F: Fn(EffectContext, Value) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<Value, EffectError>> + Send + 'static,
    {
        self.handler = Some(Arc::new(move |ctx, args| Box::pin(run(ctx, args))));
        self
    }

    /// A reconcile hook (declares `reconcile: true`): asked what became of a key whose outcome is
    /// unknown.
    pub fn reconcile<F, Fut>(mut self, check: F) -> Self
    where
        F: Fn(EffectContext) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<Reconciled, EffectError>> + Send + 'static,
    {
        self.reconcile = Some(Arc::new(move |ctx| Box::pin(check(ctx))));
        self
    }

    /// `name@version`.
    pub fn id(&self) -> String {
        format!("{}@{}", self.name, self.version)
    }

    /// Local checks (the engine checks the definition again).
    pub fn check(&self) -> Result<(), crate::DefinitionError> {
        let fail = |m: String| Err(crate::DefinitionError(m));
        if !self.name.contains(':') {
            return fail(format!("an effect is named <namespace>:<operation>, not {:?}", self.name));
        }
        if !POLICIES.contains(&self.policy.as_str()) {
            return fail(format!("{}: policy is one of {POLICIES:?} (what a repeat of the call means)", self.name));
        }
        if !WORKSPACE_NEEDS.contains(&self.workspace.as_str()) {
            return fail(format!("{}: workspace is one of {WORKSPACE_NEEDS:?}", self.name));
        }
        Ok(())
    }

    /// The canonical definition this effect publishes.
    pub fn definition(&self) -> Value {
        json!({
            "kind": "effect",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "policy": self.policy,
            "reconcile": self.reconcile.is_some(),
            "timeout": crate::agent::number(self.timeout),
            "workspace": self.workspace,
        })
    }

    pub fn canonical(&self) -> String {
        canonical(&self.definition())
    }

    /// `sha256:<hex>` of the canonical definition.
    pub fn digest(&self) -> String {
        format!("sha256:{}", sha256(self.canonical().as_bytes()))
    }
}
