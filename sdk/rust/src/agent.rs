//! Declaring an agent: a graph of states. A state's declaration says only what it MAY do (the
//! states it may go to, the imports it may start with a maximum per transition); its handler
//! decides, returning exactly one transition (or pending):
//!
//! ```
//! use entelia_sdk::{call, AgentDef, StateDecl, FINISH};
//! use serde_json::json;
//!
//! let research = AgentDef::new("research", "1.0.0")
//!     .import_effect("web", "search:web", "^1")
//!     .state("plan", StateDecl::start().to(["gather", FINISH]).uses("web", 8), |ctx| {
//!         let queries = ctx.input["queries"].as_array().cloned().unwrap_or_default();
//!         if queries.is_empty() {
//!             return Ok(ctx.finish(json!([]))?);
//!         }
//!         Ok(ctx.emit(queries.into_iter().map(|q| call("web", json!({"q": q}))), "search", "gather")?)
//!     })
//!     .state("gather", StateDecl::new().to([FINISH]), |ctx| Ok(ctx.finish(json!(ctx.results("search").into_iter().filter(|r| r.ok()).map(|r| r.value).collect::<Vec<_>>()))?));
//! assert!(research.digest().starts_with("sha256:"));
//! ```
//!
//! The builder compiles to a canonical definition (`definition()`) the engine compiles again and
//! checks; the SDK makes no decision the engine owns.

use crate::context::{Context, Transition};
use crate::protocol::{canonical, sha256};
use crate::Error;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::Arc;

/// The target that ends an agent with a result.
pub const FINISH: &str = "finish";
/// The target that ends an agent with an error.
pub const FAIL: &str = "fail";

const WORKSPACE_ACCESS: [&str; 3] = ["none", "read", "write"];

/// An agent definition does not follow the rules.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DefinitionError(pub String);

impl std::fmt::Display for DefinitionError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for DefinitionError {}

/// One item of `ctx.emit`: an invocation of an effect import, or a timer.
#[derive(Debug, Clone, PartialEq)]
pub enum Item {
    /// An invocation of the effect import `alias` with its arguments.
    Call { alias: String, args: Value },
    /// A timer (its promise resolves ok when it fires).
    Timer { seconds: f64 },
}

impl Item {
    pub(crate) fn wire(&self) -> Value {
        match self {
            Item::Call { alias, args } => json!({"kind": "effect", "import": alias, "args": args}),
            Item::Timer { seconds } => json!({"kind": "timer", "seconds": number(*seconds)}),
        }
    }
}

/// An integral float as an integer (`30.0` is `30` in every SDK's JSON).
pub(crate) fn number(f: f64) -> Value {
    if f.fract() == 0.0 && f.abs() < 9_007_199_254_740_992.0 {
        json!(f as i64)
    } else {
        json!(f)
    }
}

/// An invocation of the effect import `alias`, as an item of `ctx.emit`.
pub fn call(alias: &str, args: Value) -> Item {
    Item::Call { alias: alias.into(), args }
}

/// A timer of `seconds`, as an item of `ctx.emit`.
pub fn timer(seconds: f64) -> Item {
    Item::Timer { seconds }
}

/// One child of an agent import, as an item of `ctx.spawn`.
#[derive(Debug, Clone, PartialEq)]
pub struct Child {
    pub alias: String,
    pub input: Value,
}

impl Child {
    pub(crate) fn wire(&self) -> Value {
        json!({"import": self.alias, "input": self.input})
    }
}

/// A child of the agent import `alias` with its input, as an item of `ctx.spawn`.
pub fn child(alias: &str, input: Value) -> Child {
    Child { alias: alias.into(), input }
}

/// What a state may do: the states it may go to (and FINISH, FAIL), the imports it may start
/// with a maximum per transition, and whether it is the start state.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct StateDecl {
    pub to: Vec<String>,
    pub uses: Vec<(String, u32)>,
    pub start: bool,
}

impl StateDecl {
    /// The start state's declaration (add `.to(...)`).
    pub fn start() -> StateDecl {
        StateDecl { start: true, ..StateDecl::default() }
    }

    /// A state's declaration (add `.to(...)`).
    pub fn new() -> StateDecl {
        StateDecl::default()
    }

    /// The states it may go to (and FINISH, FAIL), added to those declared.
    pub fn to<I: IntoIterator<Item = S>, S: Into<String>>(mut self, targets: I) -> StateDecl {
        self.to.extend(targets.into_iter().map(Into::into));
        self
    }

    /// It may start at most `max` of the import `alias` in one transition.
    pub fn uses(mut self, alias: &str, max: u32) -> StateDecl {
        match self.uses.iter_mut().find(|(a, _)| a == alias) {
            Some(slot) => slot.1 = max,
            None => self.uses.push((alias.into(), max)),
        }
        self
    }
}

/// A state's handler: it reads the context and returns one transition (or pending). An `Err` or a
/// panic is reported to the engine as a fault.
pub type Handler = Arc<dyn Fn(&mut Context) -> Result<Transition, Error> + Send + Sync>;

#[derive(Clone)]
pub(crate) struct State {
    pub decl: StateDecl,
    pub handler: Handler,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Import {
    kind: &'static str,
    name: String,
    range: String,
}

/// An agent: a graph of states whose handlers run in a worker.
#[derive(Clone)]
pub struct AgentDef {
    pub name: String,
    pub version: String,
    description: String,
    workspace: String,
    input_schema: Option<Value>,
    imports: BTreeMap<String, Import>,
    order: Vec<String>,
    pub(crate) states: BTreeMap<String, State>,
}

impl std::fmt::Debug for AgentDef {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AgentDef").field("name", &self.name).field("version", &self.version).field("states", &self.order).finish()
    }
}

impl AgentDef {
    pub fn new(name: &str, version: &str) -> AgentDef {
        AgentDef {
            name: name.into(),
            version: version.into(),
            description: String::new(),
            workspace: "none".into(),
            input_schema: None,
            imports: BTreeMap::new(),
            order: vec![],
            states: BTreeMap::new(),
        }
    }

    pub fn description(mut self, text: &str) -> Self {
        self.description = text.into();
        self
    }

    /// The run's workspace this agent needs: none (the default), read or write.
    pub fn workspace(mut self, access: &str) -> Self {
        self.workspace = access.into();
        self
    }

    pub fn input_schema(mut self, schema: Value) -> Self {
        self.input_schema = Some(schema);
        self
    }

    /// Import an effect under `alias`, by version range (`^1`, `*`).
    pub fn import_effect(mut self, alias: &str, effect: &str, range: &str) -> Self {
        self.imports.insert(alias.into(), Import { kind: "effect", name: effect.into(), range: range.into() });
        self
    }

    /// Import an agent under `alias` (its children are spawned by alias), by version range.
    pub fn import_agent(mut self, alias: &str, agent: &str, range: &str) -> Self {
        self.imports.insert(alias.into(), Import { kind: "agent", name: agent.into(), range: range.into() });
        self
    }

    /// A state: its declaration and its handler.
    pub fn state<F>(mut self, name: &str, decl: StateDecl, handler: F) -> Self
    where
        F: Fn(&mut Context) -> Result<Transition, Error> + Send + Sync + 'static,
    {
        if !self.states.contains_key(name) {
            self.order.push(name.into());
        }
        self.states.insert(name.into(), State { decl, handler: Arc::new(handler) });
        self
    }

    /// `name@version`.
    pub fn id(&self) -> String {
        format!("{}@{}", self.name, self.version)
    }

    fn start(&self) -> Result<String, DefinitionError> {
        let starts: Vec<&String> = self.order.iter().filter(|s| self.states[*s].decl.start).collect();
        match starts.as_slice() {
            [one] => Ok((*one).clone()),
            _ => Err(DefinitionError(format!("{}: exactly one state is the start (found {starts:?})", self.name))),
        }
    }

    /// Local checks, with clear messages (the engine compiles the definition again).
    pub fn check(&self) -> Result<(), DefinitionError> {
        let fail = |m: String| Err(DefinitionError(m));
        if self.name.is_empty() {
            return fail("an agent has a name".into());
        }
        let me = &self.name;
        if !WORKSPACE_ACCESS.contains(&self.workspace.as_str()) {
            return fail(format!("{me}: workspace is one of {WORKSPACE_ACCESS:?}"));
        }
        if self.states.is_empty() {
            return fail(format!("{me} has no state"));
        }
        self.start()?;
        for s in &self.order {
            if s == FINISH || s == FAIL || s.starts_with('_') {
                return fail(format!("{me}: {s:?} is reserved, not a state name"));
            }
            let d = &self.states[s].decl;
            for t in &d.to {
                if !self.states.contains_key(t) && t != FINISH && t != FAIL {
                    return fail(format!("{me}.{s}: to {t:?} is not a state, FINISH or FAIL"));
                }
            }
            if d.to.is_empty() {
                return fail(format!("{me}.{s}: a state goes somewhere (to [...])"));
            }
            for (alias, n) in &d.uses {
                if !self.imports.contains_key(alias) {
                    return fail(format!("{me}.{s}: uses {alias:?}, which is not an import"));
                }
                if *n < 1 {
                    return fail(format!("{me}.{s}: the maximum for {alias:?} is at least 1"));
                }
            }
        }
        Ok(())
    }

    /// The canonical definition (the same bytes from every SDK), or why it is not one.
    pub fn try_definition(&self) -> Result<Value, DefinitionError> {
        self.check()?;
        let imports: Map<String, Value> = self.imports.iter().map(|(a, i)| (a.clone(), json!({i.kind: i.name, "range": i.range}))).collect();
        let states: Map<String, Value> = self
            .order
            .iter()
            .map(|s| {
                let d = &self.states[s].decl;
                let uses: Map<String, Value> = d.uses.iter().map(|(a, n)| (a.clone(), json!(n))).collect();
                (s.clone(), json!({"to": d.to, "uses": uses}))
            })
            .collect();
        Ok(json!({
            "kind": "agent",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "workspace": self.workspace,
            "input_schema": self.input_schema,
            "imports": imports,
            "start": self.start()?,
            "states": states,
        }))
    }

    /// The canonical definition. Panics if the agent does not follow the rules (see `check`).
    pub fn definition(&self) -> Value {
        self.try_definition().unwrap_or_else(|e| panic!("{e}"))
    }

    /// The canonical JSON of the definition.
    pub fn canonical(&self) -> String {
        canonical(&self.definition())
    }

    /// `sha256:<hex>` of the canonical definition.
    pub fn digest(&self) -> String {
        format!("sha256:{}", sha256(self.canonical().as_bytes()))
    }
}
