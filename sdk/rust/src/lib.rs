//! entelia's Rust SDK for worker protocol 3 (docs/protocol.md): agents (graphs of states whose
//! handlers return one transition each) and effects (the outside world, by policy), served by a
//! worker for an engine; and the management API. The engine owns every state and every decision.
//!
//! ```no_run
//! use entelia_sdk::{call, AgentDef, EffectDef, StateDecl, Worker, FAIL, FINISH};
//! use serde_json::json;
//!
//! # async fn run() -> entelia_sdk::Result<()> {
//! let add = EffectDef::new("math:add", "1.0.0", "read_only")
//!     .handler(|_ctx, args| async move { Ok(json!(args["a"].as_f64().unwrap_or(0.0) + args["b"].as_f64().unwrap_or(0.0))) });
//! let adder = AgentDef::new("demo:add", "1.0.0")
//!     .import_effect("plus", "math:add", "^1")
//!     .state("add", StateDecl::start().to(["done"]).uses("plus", 1), |ctx| {
//!         Ok(ctx.emit([call("plus", json!({"a": ctx.input["a"], "b": ctx.input["b"]}))], "sum", "done")?)
//!     })
//!     .state("done", StateDecl::new().to([FINISH, FAIL]), |ctx| {
//!         let s = ctx.promises("sum");
//!         if !s.all_resolved() {
//!             return Ok(ctx.pending());
//!         }
//!         Ok(if s[0].ok() { ctx.finish(s[0].value.clone())? } else { ctx.fail(s[0].error.clone())? })
//!     });
//! Worker::new("http://127.0.0.1:8080").agent(adder).effect(add).run().await
//! # }
//! ```

pub mod agent;
pub mod client;
pub mod conditions;
pub mod context;
pub mod effect;
pub mod protocol;
pub mod worker;

pub use agent::{call, child, timer, AgentDef, Child, DefinitionError, Handler, Item, StateDecl, FAIL, FINISH};
pub use client::{ApiError, Client, StartOptions, ENDED};
pub use conditions::{all, any, first, pid_order, quorum, Comb, Cond, ConditionError, IntoSelection, Op, Rule, Selection};
pub use context::{Context, PromiseView, Promises, Transition, TransitionError};
pub use effect::{EffectContext, EffectDef, EffectError, Reconciled, POLICIES};
pub use protocol::{canonical, digest, get_object, operation, put_object, sha256, Workspace};
pub use worker::{Running, Worker, PROTOCOL, SDK, SDK_VERSION};

pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;
