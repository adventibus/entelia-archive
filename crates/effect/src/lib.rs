//! The effect provider port: a provider discovers its tools and invokes one when the engine's
//! policy allows it. The engine names no provider: a distribution registers factories
//! (`mcp`, ...) and `POST /v1/mcp` (or a configuration) picks one by name. Calls are blocking;
//! the engine runs them off its async threads.

use serde_json::{Map, Value};

/// A tool as its provider describes it; the engine names it `<server>.<operation>`.
#[derive(Clone, Debug)]
pub struct Discovered {
    pub operation: String,
    pub description: String,
    pub input_schema: Value,
    pub output_schema: Option<Value>,
    /// The policy the provider proposes (`{"kind": ...}`); the operator's word overrides it.
    pub policy: Value,
    /// The provider says it applies an idempotency key once (deduplicated may be set).
    pub deduplicates: bool,
}

/// What one execution did: the journal records it as it is.
#[derive(Clone, Debug)]
pub enum Outcome {
    Completed(Value),
    /// A classified failure (`transient`, `timeout`, `unavailable` may be repeated by policy).
    Failed { class: String, message: String },
    /// It may or may not have happened: the step blocks until a person settles it.
    Unknown(String),
}

pub trait EffectProvider: Send + Sync {
    /// The provider's version (the tools' version in bindings) and its tools.
    fn discover(&self) -> Result<(String, Vec<Discovered>), String>;
    /// Run `operation` once; `key` is the call's idempotency key (the same on every attempt),
    /// `workspace` the run's workspace id.
    fn invoke(&self, operation: &str, arguments: &Value, key: Option<&str>, workspace: Option<&str>) -> Outcome;
}

/// A provider kind's factory: the registration's name and its settings (without `provider`).
pub type EffectFactory = fn(&str, &Map<String, Value>) -> Result<Box<dyn EffectProvider>, String>;
