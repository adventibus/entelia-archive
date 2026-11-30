//! The kernel: what a correct agent execution is (`formal/specs/Kernel.tla`).
//!
//! A pure function: `reduce(defs, env, view, event)` reads the current state through [`KView`] and
//! returns the [`Delta`] the event makes, or refuses it. No store, no clock, no workers. The six
//! events are the six kernel actions of the specification:
//!
//! | Event | Kernel.tla |
//! |---|---|
//! | [`Event::Transition`] | `AgentTransition(a, tr, c, M, N, X, m)` |
//! | [`Event::Fault`] | `FaultAgent(a)` |
//! | [`Event::Resolve`] | `ResolvePromise(p, v, x)` |
//! | [`Event::Deliver`] | `DeliverSignal(a, g)` |
//! | [`Event::ApplySignal`] | `ApplySignal(a)` |
//! | [`Event::Terminate`] | `TerminateAgent(a)` |
//!
//! There is no readiness here: an active agent may commit any transition its state declares; when it
//! runs is the engine's business (activation). Every event concerning an agent takes the next number
//! of its event sequence (`Agent::seq`): entering a state, a resolution of one of its promises, a
//! message reaching its inbox. A resolution keeps its number (`Promise::rs`); "earliest" in a join
//! means the smallest number, then the smallest id.
//!
//! The state lives wherever the caller keeps it (memory for tests, store rows for the engine); the
//! kernel reads it through [`KView`] and describes changes as a [`Delta`], so the same rules run in
//! both. [`Mem`] is the in-memory state.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::fmt;

// ---------------------------------------------------------------------------------------------
// Ids

/// A promise id: the agent, the step of the committed transition, the position in its list (1-based).
/// Issued when the transition commits, never by the attempt that produced it. Serialised as
/// `<agent>/<step>.<n>`.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Pid {
    pub agent: String,
    pub step: u32,
    pub n: u32,
}

impl fmt::Display for Pid {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}/{}.{}", self.agent, self.step, self.n)
    }
}

impl Pid {
    /// Parse `<agent>/<step>.<n>` (the agent id may itself contain `/`).
    pub fn parse(s: &str) -> Option<Pid> {
        let (agent, rest) = s.rsplit_once('/')?;
        let (step, n) = rest.split_once('.')?;
        Some(Pid { agent: agent.into(), step: step.parse().ok()?, n: n.parse().ok()? })
    }
}

/// A message id: the agent and its number. Serialised as `<agent>#<n>`.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct MsgId {
    pub agent: String,
    pub n: u64,
}

impl fmt::Display for MsgId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}#{}", self.agent, self.n)
    }
}

impl MsgId {
    pub fn parse(s: &str) -> Option<MsgId> {
        let (agent, n) = s.rsplit_once('#')?;
        Some(MsgId { agent: agent.into(), n: n.parse().ok()? })
    }
}

macro_rules! as_string {
    ($t:ty, $what:expr) => {
        impl Serialize for $t {
            fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
                s.collect_str(self)
            }
        }
        impl<'de> Deserialize<'de> for $t {
            fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
                let s = String::deserialize(d)?;
                <$t>::parse(&s).ok_or_else(|| serde::de::Error::custom(format!("not a {}: {s}", $what)))
            }
        }
    };
}
as_string!(Pid, "promise id");
as_string!(MsgId, "message id");

/// Serialise a map whose keys are not strings as a list of pairs.
pub mod pairs {
    use serde::{Deserialize, Deserializer, Serialize, Serializer};
    use std::collections::BTreeMap;
    pub fn serialize<K: Serialize + Ord, V: Serialize, S: Serializer>(m: &BTreeMap<K, V>, s: S) -> Result<S::Ok, S::Error> {
        s.collect_seq(m.iter())
    }
    pub fn deserialize<'de, K: Deserialize<'de> + Ord, V: Deserialize<'de>, D: Deserializer<'de>>(d: D) -> Result<BTreeMap<K, V>, D::Error> {
        Ok(Vec::<(K, V)>::deserialize(d)?.into_iter().collect())
    }
}

// ---------------------------------------------------------------------------------------------
// Definitions (Graph.tla)

/// A transition's target. Serialised as a plain string: a state name, `finish` or `fail` (the
/// compiler reserves those two names).
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Target {
    State(String),
    Finish,
    Fail,
}

impl Serialize for Target {
    fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        s.serialize_str(match self {
            Target::State(x) => x,
            Target::Finish => "finish",
            Target::Fail => "fail",
        })
    }
}

impl<'de> Deserialize<'de> for Target {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        Ok(match String::deserialize(d)?.as_str() {
            "finish" => Target::Finish,
            "fail" => Target::Fail,
            x => Target::State(x.into()),
        })
    }
}

/// What a state declares it may do (static): the targets it may go to and the imports it may start,
/// with a maximum per transition. `uses` keys are import names (effects or agents).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StateDecl {
    pub to: BTreeSet<Target>,
    pub uses: BTreeMap<String, u32>,
}

/// One agent definition, compiled: its states, entry state, and imports (import name -> what it is).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Def {
    pub start: String,
    pub states: BTreeMap<String, StateDecl>,
    /// Import name -> kind ("effect" or "agent") and target (effect symbol or agent definition).
    pub imports: BTreeMap<String, Import>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Import {
    Effect { effect: String },
    Agent { def: String },
}

/// The definitions of a run, by id.
pub trait Defs {
    fn def(&self, id: &str) -> Option<&Def>;
}

impl Defs for BTreeMap<String, Def> {
    fn def(&self, id: &str) -> Option<&Def> {
        self.get(id)
    }
}

/// What the kernel needs from its environment that is not state: the child a spawn starts.
pub trait Env {
    /// The agent id for the child that spawn promise `p` starts, or None if a limit refuses it.
    /// The specification's `ChildFor`; in the engine, the promise id itself unless a limit refuses.
    fn child_for(&self, p: &Pid, def: &str) -> Option<String>;
}

// ---------------------------------------------------------------------------------------------
// State (Kernel.tla variables)

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Life {
    Absent,
    Active,
    Stopped,
    Faulted,
    Terminating,
    Done,
    Killed,
}

impl Life {
    pub fn ended(self) -> bool {
        matches!(self, Life::Done | Life::Killed)
    }
    pub fn live(self) -> bool {
        matches!(self, Life::Active | Life::Stopped | Life::Faulted | Life::Terminating)
    }
}

/// Why a terminating agent ends.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum How {
    None,
    Finish,
    Fail,
    Signal,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Agent {
    /// The definition this agent runs.
    pub def: String,
    pub life: Life,
    pub st: String,
    pub step: u32,
    pub ctx: Value,
    /// The spawn promise in the parent; None for a root.
    pub pp: Option<Pid>,
    pub how: How,
    /// The value of `finish` (the result) or `fail` (the error).
    pub result: Option<Value>,
    /// The event sequence.
    pub seq: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Effect,
    Child,
    Timer,
}

/// A promise's resolution.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Obs {
    Pending,
    Ok,
    Fail,
    Unknown,
    Cancelled,
}

impl Obs {
    pub fn settled(self) -> bool {
        self != Obs::Pending
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Promise {
    pub kind: Kind,
    pub owner: String,
    pub label: String,
    /// The import that created it (an effect or agent import name); None for a timer.
    pub import: Option<String>,
    /// For an effect: its symbol.
    pub effect: Option<String>,
    /// For a spawn: the child agent (None when refused).
    pub child: Option<String>,
    /// For an effect: the arguments, fixed at commit. For a spawn: the child's input. For a timer:
    /// its duration in seconds.
    pub args: Option<Value>,
    /// The state whose transition created it (its step is the id's step).
    pub origin: String,
    pub obs: Obs,
    pub val: Option<Value>,
    /// The owner's event number of the resolution (0 while pending).
    pub rs: u64,
    /// The step whose transition joined it.
    pub joined: Option<u32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Sig {
    Stop,
    Cont,
    Term,
    Kill,
    Usr,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Queued {
    pub sig: Sig,
    pub msg: Option<MsgId>,
    /// A USR message's body (data; the specification abstracts it).
    pub body: Option<Value>,
}

/// Read access to the kernel state. Implemented by [`Mem`] and by the engine's store.
pub trait KView {
    fn agent(&self, a: &str) -> Option<Agent>;
    fn promise(&self, p: &Pid) -> Option<Promise>;
    /// The promises agent `a` owns (every one, ever).
    fn owned(&self, a: &str) -> Vec<Pid>;
    fn label(&self, a: &str, l: &str) -> BTreeSet<Pid>;
    fn inbox(&self, a: &str) -> BTreeMap<MsgId, Option<Value>>;
    fn sigq(&self, a: &str) -> VecDeque<Queued>;
    /// The agents whose spawn promise belongs to `a` (its children), live or not.
    fn children(&self, a: &str) -> Vec<String>;
}

// ---------------------------------------------------------------------------------------------
// Selections and joins

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum JoinedFilter {
    #[default]
    Any,
    Unjoined,
    Joined,
}

/// A selection: a label filtered by kind and joined, optionally narrowed to ids.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct Selection {
    /// The label to select from; none selects by `ids` alone, across the agent's labels.
    #[serde(default)]
    pub label: Option<String>,
    #[serde(default)]
    pub kind: Option<Kind>,
    #[serde(default)]
    pub joined: JoinedFilter,
    #[serde(default)]
    pub ids: Option<BTreeSet<Pid>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum RuleOp {
    All,
    Any,
    First,
    Quorum(u32),
}

/// A rule over a selection. Serialised flat: `{"op": "all"|"any"|"first"|"quorum", "n": q, "sel": …}`
/// (`n` only for quorum).
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(into = "RuleWire", try_from = "RuleWire")]
pub struct Rule {
    pub op: RuleOp,
    pub sel: Selection,
}

#[derive(Serialize, Deserialize)]
struct RuleWire {
    op: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    n: Option<u32>,
    sel: Selection,
}

impl From<Rule> for RuleWire {
    fn from(r: Rule) -> RuleWire {
        let (op, n) = match r.op {
            RuleOp::All => ("all", None),
            RuleOp::Any => ("any", None),
            RuleOp::First => ("first", None),
            RuleOp::Quorum(q) => ("quorum", Some(q)),
        };
        RuleWire { op: op.into(), n, sel: r.sel }
    }
}

impl TryFrom<RuleWire> for Rule {
    type Error = String;
    fn try_from(w: RuleWire) -> Result<Rule, String> {
        let op = match (w.op.as_str(), w.n) {
            ("all", _) => RuleOp::All,
            ("any", _) => RuleOp::Any,
            ("first", _) => RuleOp::First,
            ("quorum", Some(q)) if q >= 1 => RuleOp::Quorum(q),
            (o, n) => return Err(format!("not a join rule: {o} {n:?}")),
        };
        Ok(Rule { op, sel: w.sel })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Comb {
    And,
    Or,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct Cond {
    pub comb: Comb,
    pub rules: Vec<Rule>,
}

/// The members of a selection now.
pub fn select(v: &impl KView, a: &str, s: &Selection) -> BTreeSet<Pid> {
    let candidates: BTreeSet<Pid> = match (&s.label, &s.ids) {
        (Some(l), _) => v.label(a, l),
        // by ids alone: those the agent owns and that are still in their label
        (None, Some(ids)) => ids.iter().filter(|p| visible(v, a, p)).cloned().collect(),
        (None, None) => BTreeSet::new(),
    };
    candidates
        .into_iter()
        .filter(|p| s.ids.as_ref().is_none_or(|ids| ids.contains(p)))
        .filter(|p| {
            let Some(r) = v.promise(p) else { return false };
            s.kind.is_none_or(|k| r.kind == k)
                && match s.joined {
                    JoinedFilter::Any => true,
                    JoinedFilter::Unjoined => r.joined.is_none(),
                    JoinedFilter::Joined => r.joined.is_some(),
                }
        })
        .collect()
}

/// A promise the agent can select: its own, and still a member of its label.
fn visible(v: &impl KView, a: &str, p: &Pid) -> bool {
    v.promise(p).is_some_and(|r| r.owner == a && v.label(a, &r.label).contains(p))
}

/// A selection a transition may use: it names a label or ids, and every id it names is one of
/// the agent's own promises in that label (or in its label, without one). An unknown, foreign or
/// dropped id is refused rather than ignored, so that it cannot empty a selection unseen.
pub fn check_selection(v: &impl KView, a: &str, s: &Selection) -> Result<(), Refused> {
    if s.label.is_none() && s.ids.as_ref().is_none_or(|ids| ids.is_empty()) {
        return Err(Refused("a selection names a label or at least one id".into()));
    }
    for p in s.ids.iter().flatten() {
        let ok = match &s.label {
            Some(l) => v.promise(p).is_some_and(|r| r.owner == a) && v.label(a, l).contains(p),
            None => visible(v, a, p),
        };
        if !ok {
            return Err(Refused(format!("the selection names {p}, which is not a promise of {a} in it")));
        }
    }
    Ok(())
}

fn set_at(r: &Promise, m: u64) -> bool {
    r.obs.settled() && r.rs <= m
}

/// The n earliest (by event number, then id) of a set of promises.
fn earliest(ps: Vec<(Pid, Promise)>, n: usize) -> BTreeSet<Pid> {
    let mut v = ps;
    v.sort_by(|(p, r), (q, s)| (r.rs, p.step, p.n).cmp(&(s.rs, q.step, q.n)));
    v.into_iter().take(n).map(|(p, _)| p).collect()
}

/// Whether a rule holds on the members `ms` at view `m`, and what it takes.
pub fn rule_on(op: RuleOp, ms: &[(Pid, Promise)], m: u64) -> (bool, BTreeSet<Pid>) {
    let resolved: Vec<(Pid, Promise)> = ms.iter().filter(|(_, r)| set_at(r, m)).cloned().collect();
    let ok: Vec<(Pid, Promise)> = resolved.iter().filter(|(_, r)| r.obs == Obs::Ok).cloned().collect();
    match op {
        RuleOp::All => (resolved.len() == ms.len(), ms.iter().map(|(p, _)| p.clone()).collect()),
        RuleOp::Any => (!resolved.is_empty(), resolved.into_iter().map(|(p, _)| p).collect()),
        RuleOp::First => (!ok.is_empty(), earliest(ok, 1)),
        RuleOp::Quorum(q) => (ok.len() >= q as usize, earliest(ok, q as usize)),
    }
}

/// A condition evaluated on view `m`: whether it holds, what it takes (the union of what the holding
/// rules take), and each rule's members (kept so it can be re-evaluated later).
pub fn evaluate(v: &impl KView, a: &str, c: &Cond, m: u64) -> (bool, BTreeSet<Pid>, Vec<BTreeSet<Pid>>) {
    let mut holds = Vec::new();
    let mut taken = BTreeSet::new();
    let mut members = Vec::new();
    for r in &c.rules {
        let ms: Vec<(Pid, Promise)> =
            select(v, a, &r.sel).into_iter().filter_map(|p| v.promise(&p).map(|x| (p, x))).collect();
        let (h, t) = rule_on(r.op, &ms, m);
        if h {
            taken.extend(t);
        }
        holds.push(h);
        members.push(ms.into_iter().map(|(p, _)| p).collect());
    }
    let ok = match c.comb {
        Comb::And => holds.iter().all(|h| *h),
        Comb::Or => holds.iter().any(|h| *h),
    };
    (ok, taken, members)
}

/// The view a snapshot frozen at event number `m` sees, normalised to the largest resolution number
/// of `a`'s promises not above `m` (or 0). The specification's `Norm`.
pub fn norm(v: &impl KView, a: &str, m: u64) -> u64 {
    v.owned(a).iter().filter_map(|p| v.promise(p)).filter(|r| r.obs.settled() && r.rs <= m).map(|r| r.rs).max().unwrap_or(0)
}

// ---------------------------------------------------------------------------------------------
// Transitions

/// One item of an emit list.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Item {
    /// An invocation of the effect import `import` with its arguments.
    Effect { import: String, args: Value },
    /// A timer of `seconds` (the engine stores the absolute deadline).
    Timer { seconds: Value },
}

/// One child of a spawn list.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct ChildSpec {
    pub import: String,
    pub input: Value,
}

/// The one action of a transition.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Action {
    Go,
    Emit { label: String, items: Vec<Item> },
    Spawn { label: String, children: Vec<ChildSpec> },
    Join { cond: Cond },
    Cancel { sel: Selection },
    Signal { sel: Selection, sig: Sig },
    Drop { sel: Selection },
    Finish { result: Value },
    Fail { error: Value },
}

impl Action {
    pub fn kind(&self) -> &'static str {
        match self {
            Action::Go => "go",
            Action::Emit { .. } => "emit",
            Action::Spawn { .. } => "spawn",
            Action::Join { .. } => "join",
            Action::Cancel { .. } => "cancel",
            Action::Signal { .. } => "signal",
            Action::Drop { .. } => "drop",
            Action::Finish { .. } => "finish",
            Action::Fail { .. } => "fail",
        }
    }
}

/// A handler's transition: a target, one action, the next context, the messages it consumes.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Transition {
    pub to: Target,
    pub action: Action,
    pub ctx: Value,
    #[serde(default)]
    pub consume: BTreeSet<MsgId>,
}

/// Why an event does not apply.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused(pub String);

impl fmt::Display for Refused {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

fn need(cond: bool, why: impl Into<String>) -> Result<(), Refused> {
    if cond {
        Ok(())
    } else {
        Err(Refused(why.into()))
    }
}

/// Whether a transition is within its state's declaration: target in `to`, one action whose
/// target agrees (finish/fail), imports declared in `uses` and within their maximum, imports of the
/// right kind. The engine refuses (faults) a transition that is not.
pub fn within(def: &Def, st: &str, t: &Transition) -> Result<(), Refused> {
    let decl = def.states.get(st).ok_or_else(|| Refused(format!("no state {st}")))?;
    match (&t.action, &t.to) {
        (Action::Finish { .. }, Target::Finish) | (Action::Fail { .. }, Target::Fail) => {
            need(decl.to.contains(&t.to), format!("{st} may not {}", t.action.kind()))?
        }
        (Action::Finish { .. } | Action::Fail { .. }, _) | (_, Target::Finish | Target::Fail) => {
            return Err(Refused("finish and fail are their own targets".into()))
        }
        (_, to @ Target::State(_)) => need(decl.to.contains(to), format!("{st} may not go to {to:?}"))?,
    }
    let mut counts: BTreeMap<&str, u32> = BTreeMap::new();
    match &t.action {
        Action::Emit { items, .. } => {
            for it in items {
                if let Item::Effect { import, .. } = it {
                    need(matches!(def.imports.get(import), Some(Import::Effect { .. })), format!("{import} is not an effect import"))?;
                    *counts.entry(import).or_default() += 1;
                }
            }
        }
        Action::Spawn { children, .. } => {
            for c in children {
                need(matches!(def.imports.get(&c.import), Some(Import::Agent { .. })), format!("{} is not an agent import", c.import))?;
                *counts.entry(&c.import).or_default() += 1;
            }
        }
        _ => {}
    }
    for (i, n) in counts {
        let max = decl.uses.get(i).copied().unwrap_or(0);
        need(n <= max, format!("{st} may start at most {max} of {i}, not {n}"))?;
    }
    Ok(())
}

// ---------------------------------------------------------------------------------------------
// Delta

/// What an event changes. Upserts are whole records; label and inbox changes are explicit.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Delta {
    pub agents: BTreeMap<String, Agent>,
    pub promises: BTreeMap<Pid, Promise>,
    pub label_add: BTreeSet<(String, String, Pid)>,
    pub label_remove: BTreeSet<(String, String, Pid)>,
    pub inbox_add: BTreeMap<String, BTreeMap<MsgId, Option<Value>>>,
    pub inbox_remove: BTreeSet<MsgId>,
    /// Signal queues replaced whole.
    pub sigq: BTreeMap<String, VecDeque<Queued>>,
    /// For a committed transition: what it recorded (history; the engine's timeline).
    pub committed: Option<Committed>,
}

/// A committed transition, as recorded.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Committed {
    pub agent: String,
    pub step: u32,
    pub from: String,
    pub to: Target,
    pub action: Action,
    pub ctx: Value,
    pub consumed: BTreeSet<MsgId>,
    pub ids: Vec<Pid>,
    /// For a join: the view, each rule's members, what the rules took, and what was joined.
    pub view: u64,
    pub members: Vec<BTreeSet<Pid>>,
    pub taken: BTreeSet<Pid>,
    pub joined: BTreeSet<Pid>,
}

/// A view of the state with a delta applied on top (so a reduce can read its own writes).
struct Over<'a, V: KView> {
    v: &'a V,
    d: &'a Delta,
}

impl<V: KView> KView for Over<'_, V> {
    fn agent(&self, a: &str) -> Option<Agent> {
        self.d.agents.get(a).cloned().or_else(|| self.v.agent(a))
    }
    fn promise(&self, p: &Pid) -> Option<Promise> {
        self.d.promises.get(p).cloned().or_else(|| self.v.promise(p))
    }
    fn owned(&self, a: &str) -> Vec<Pid> {
        let mut o: BTreeSet<Pid> = self.v.owned(a).into_iter().collect();
        o.extend(self.d.promises.keys().filter(|p| p.agent == a).cloned());
        o.into_iter().collect()
    }
    fn label(&self, a: &str, l: &str) -> BTreeSet<Pid> {
        let mut s = self.v.label(a, l);
        for (x, y, p) in &self.d.label_add {
            if x == a && y == l {
                s.insert(p.clone());
            }
        }
        for (x, y, p) in &self.d.label_remove {
            if x == a && y == l {
                s.remove(p);
            }
        }
        s
    }
    fn inbox(&self, a: &str) -> BTreeMap<MsgId, Option<Value>> {
        let mut s = self.v.inbox(a);
        if let Some(add) = self.d.inbox_add.get(a) {
            s.extend(add.clone());
        }
        s.retain(|m, _| !self.d.inbox_remove.contains(m));
        s
    }
    fn sigq(&self, a: &str) -> VecDeque<Queued> {
        self.d.sigq.get(a).cloned().unwrap_or_else(|| self.v.sigq(a))
    }
    fn children(&self, a: &str) -> Vec<String> {
        let mut c: BTreeSet<String> = self.v.children(a).into_iter().collect();
        for (id, ag) in &self.d.agents {
            if ag.pp.as_ref().is_some_and(|p| p.agent == a) {
                c.insert(id.clone());
            }
        }
        c.into_iter().collect()
    }
}

/// A delta under construction, with reads through it.
struct Draft<'a, V: KView> {
    v: &'a V,
    d: Delta,
}

impl<'a, V: KView> Draft<'a, V> {
    fn new(v: &'a V) -> Self {
        Draft { v, d: Delta::default() }
    }
    fn view(&self) -> Over<'_, V> {
        Over { v: self.v, d: &self.d }
    }
    fn agent(&self, a: &str) -> Result<Agent, Refused> {
        self.view().agent(a).ok_or_else(|| Refused(format!("no agent {a}")))
    }
    fn promise(&self, p: &Pid) -> Result<Promise, Refused> {
        self.view().promise(p).ok_or_else(|| Refused(format!("no promise {p}")))
    }
    fn put_agent(&mut self, a: &str, x: Agent) {
        self.d.agents.insert(a.into(), x);
    }
    fn put_promise(&mut self, p: Pid, r: Promise) {
        self.d.promises.insert(p, r);
    }
    /// Give `a` its next event number and return it.
    fn bump(&mut self, a: &str) -> Result<u64, Refused> {
        let mut x = self.agent(a)?;
        x.seq += 1;
        let n = x.seq;
        self.put_agent(a, x);
        Ok(n)
    }
    fn open(&self, a: &str) -> BTreeSet<Pid> {
        let v = self.view();
        v.owned(a).into_iter().filter(|p| v.promise(p).is_some_and(|r| !r.obs.settled())).collect()
    }
    fn enqueue(&mut self, x: &str, sigs: &BTreeSet<Sig>) {
        if sigs.is_empty() {
            return;
        }
        let mut q = self.view().sigq(x);
        for s in sigs {
            q.push_back(Queued { sig: *s, msg: None, body: None });
        }
        self.d.sigq.insert(x.into(), q);
    }
    /// Cancel open promises of one owner: an effect or timer resolves cancelled with event number n;
    /// a child promise stays pending and its child is sent TERM (returned).
    fn cancel(&mut self, ps: &BTreeSet<Pid>, n: u64) -> Result<BTreeSet<String>, Refused> {
        let mut kids = BTreeSet::new();
        for p in ps {
            let mut r = self.promise(p)?;
            if r.obs.settled() {
                continue;
            }
            if r.kind == Kind::Child {
                if let Some(c) = &r.child {
                    kids.insert(c.clone());
                }
            } else {
                r.obs = Obs::Cancelled;
                r.rs = n;
                self.put_promise(p.clone(), r);
            }
        }
        Ok(kids)
    }
}

// ---------------------------------------------------------------------------------------------
// Events and reduce

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum Event {
    /// The handler of `agent` returned `transition`; joins are evaluated on view `view` (the run's
    /// snapshot, normalised with [`norm`]).
    Transition { agent: String, transition: Transition, view: u64 },
    /// The handler failed, or its transition is not allowed: the agent waits for an operator.
    Fault { agent: String },
    /// An effect or timer promise resolves (`val`: the value of an ok effect).
    Resolve { pid: Pid, obs: Obs, val: Option<Value> },
    /// A signal is queued; USR carries a new message (its id `msg`, body `body`).
    Deliver { agent: String, sig: Sig, msg: Option<MsgId>, body: Option<Value> },
    /// The oldest queued signal of `agent` applies.
    ApplySignal { agent: String },
    /// A terminating agent with nothing open ends.
    Terminate { agent: String },
}

/// One kernel step.
pub fn reduce(defs: &impl Defs, env: &impl Env, v: &impl KView, e: &Event) -> Result<Delta, Refused> {
    let mut d = Draft::new(v);
    match e {
        Event::Transition { agent, transition, view } => transition_(defs, env, &mut d, agent, transition, *view)?,
        Event::Fault { agent } => {
            let mut x = d.agent(agent)?;
            need(x.life == Life::Active, "agent not active")?;
            x.life = Life::Faulted;
            d.put_agent(agent, x);
        }
        Event::Resolve { pid, obs, val } => {
            let mut r = d.promise(pid)?;
            need(r.obs == Obs::Pending, "promise already resolved")?;
            let ok = match r.kind {
                Kind::Effect => match obs {
                    Obs::Ok => val.is_some(),
                    Obs::Fail | Obs::Unknown => val.is_none(),
                    _ => false,
                },
                Kind::Timer => *obs == Obs::Ok && val.is_none(),
                Kind::Child => false,
            };
            need(ok, "not a resolution of this promise")?;
            let n = d.bump(&r.owner)?;
            r.obs = *obs;
            r.val = val.clone();
            r.rs = n;
            d.put_promise(pid.clone(), r);
        }
        Event::Deliver { agent, sig, msg, body } => {
            let x = d.agent(agent)?;
            need(x.life != Life::Absent, "agent does not exist")?;
            need((*sig == Sig::Usr) == msg.is_some(), "a message comes with USR")?;
            let mut q = d.view().sigq(agent);
            q.push_back(Queued { sig: *sig, msg: msg.clone(), body: body.clone() });
            d.d.sigq.insert(agent.clone(), q);
        }
        Event::ApplySignal { agent } => apply_signal(&mut d, agent)?,
        Event::Terminate { agent } => {
            let mut x = d.agent(agent)?;
            need(x.life == Life::Terminating, "agent not terminating")?;
            need(d.open(agent).is_empty(), "agent still owns open promises")?;
            x.life = Life::Done;
            let (how, result) = (x.how, x.result.clone());
            let pp = x.pp.clone();
            d.put_agent(agent, x);
            if let Some(pp) = pp {
                let mut r = d.promise(&pp)?;
                if !r.obs.settled() {
                    let n = d.bump(&r.owner)?;
                    r.obs = match how {
                        How::Finish => Obs::Ok,
                        How::Fail => Obs::Fail,
                        _ => Obs::Cancelled,
                    };
                    r.val = if matches!(how, How::Finish | How::Fail) { result } else { None };
                    r.rs = n;
                    d.put_promise(pp, r);
                }
            }
        }
    }
    Ok(d.d)
}

fn transition_<V: KView>(
    defs: &impl Defs,
    env: &impl Env,
    d: &mut Draft<'_, V>,
    a: &str,
    t: &Transition,
    m: u64,
) -> Result<(), Refused> {
    let me = d.agent(a)?;
    need(me.life == Life::Active, "agent not active")?;
    let def = defs.def(&me.def).ok_or_else(|| Refused(format!("no definition {}", me.def)))?;
    within(def, &me.st, t)?;
    let inbox = d.view().inbox(a);
    need(t.consume.iter().all(|x| inbox.contains_key(x)), "consumed messages not in the inbox")?;
    need(m <= me.seq, "a view after the agent's events")?;
    let k = me.step;
    let s = me.st.clone();
    let final_ = matches!(t.action, Action::Finish { .. } | Action::Fail { .. });

    // The join, evaluated before anything of this transition is applied.
    let (mut joined, mut taken, mut members) = (BTreeSet::new(), BTreeSet::new(), Vec::new());
    if let Action::Join { cond } = &t.action {
        let (holds, tk, ms) = evaluate(&d.view(), a, cond, m);
        need(holds, "the join's condition does not hold on the run's view")?;
        let view = d.view();
        joined = tk.iter().filter(|p| view.promise(p).is_some_and(|r| r.joined.is_none())).cloned().collect();
        need(joined.iter().all(|p| p.agent == a), "a join over promises the agent does not own")?;
        taken = tk;
        members = ms;
    }
    // Selections of cancel, signal, drop: owned promises only (labels hold only owned promises).
    let chosen = match &t.action {
        Action::Cancel { sel } | Action::Signal { sel, .. } | Action::Drop { sel } => select(&d.view(), a, sel),
        _ => BTreeSet::new(),
    };
    let n1 = me.seq + 1; // this commit's event number

    // Cancellations: the selection's open promises, or at finish/fail the agent's own open timers.
    let cnl: BTreeSet<Pid> = match &t.action {
        Action::Cancel { .. } => chosen.clone(),
        _ if final_ => d.open(a).into_iter().filter(|p| d.view().promise(p).is_some_and(|r| r.kind == Kind::Timer)).collect(),
        _ => BTreeSet::new(),
    };
    let term_kids = d.cancel(&cnl, n1)?;
    let mut sig_to: BTreeMap<String, BTreeSet<Sig>> = BTreeMap::new();
    for kid in term_kids {
        sig_to.entry(kid).or_default().insert(Sig::Term);
    }
    if let Action::Signal { sig, .. } = &t.action {
        for p in &chosen {
            if let Some(c) = d.view().promise(p).and_then(|r| r.child) {
                sig_to.entry(c).or_default().insert(*sig);
            }
        }
    }
    for p in &joined {
        let mut r = d.promise(p)?;
        r.joined = Some(k);
        d.put_promise(p.clone(), r);
    }
    if let Action::Drop { .. } = &t.action {
        for p in &chosen {
            let l = d.promise(p)?.label;
            d.d.label_remove.insert((a.into(), l, p.clone()));
        }
    }

    // New promises.
    let mut ids = Vec::new();
    let mut kids_started = Vec::new();
    match &t.action {
        Action::Emit { label, items } => {
            for (i, it) in items.iter().enumerate() {
                let p = Pid { agent: a.into(), step: k, n: i as u32 + 1 };
                let (kind, import, effect, args) = match it {
                    Item::Effect { import, args } => {
                        let eff = match def.imports.get(import) {
                            Some(Import::Effect { effect }) => effect.clone(),
                            _ => return Err(Refused(format!("{import} is not an effect import"))),
                        };
                        (Kind::Effect, Some(import.clone()), Some(eff), Some(args.clone()))
                    }
                    Item::Timer { seconds } => (Kind::Timer, None, None, Some(seconds.clone())),
                };
                d.put_promise(p.clone(), Promise {
                    kind, owner: a.into(), label: label.clone(), import, effect, child: None, args, origin: s.clone(),
                    obs: Obs::Pending, val: None, rs: 0, joined: None,
                });
                d.d.label_add.insert((a.into(), label.clone(), p.clone()));
                ids.push(p);
            }
        }
        Action::Spawn { label, children } => {
            for (i, c) in children.iter().enumerate() {
                let p = Pid { agent: a.into(), step: k, n: i as u32 + 1 };
                let cdef = match def.imports.get(&c.import) {
                    Some(Import::Agent { def }) => def.clone(),
                    _ => return Err(Refused(format!("{} is not an agent import", c.import))),
                };
                let kid = env.child_for(&p, &cdef).filter(|id| d.view().agent(id).is_none_or(|x| x.life == Life::Absent));
                let refused = kid.is_none();
                d.put_promise(p.clone(), Promise {
                    kind: Kind::Child, owner: a.into(), label: label.clone(), import: Some(c.import.clone()), effect: None,
                    child: kid.clone(), args: Some(c.input.clone()), origin: s.clone(),
                    obs: if refused { Obs::Fail } else { Obs::Pending }, val: None, rs: if refused { n1 } else { 0 }, joined: None,
                });
                d.d.label_add.insert((a.into(), label.clone(), p.clone()));
                if let Some(kid) = kid {
                    let start = defs.def(&cdef).ok_or_else(|| Refused(format!("no definition {cdef}")))?.start.clone();
                    kids_started.push((kid, cdef, start, p.clone(), c.input.clone()));
                }
                ids.push(p);
            }
        }
        _ => {}
    }

    // The agent moves; children start (an entry event each).
    let mut x = d.agent(a)?;
    x.step = k + 1;
    x.ctx = t.ctx.clone();
    x.seq += 1; // entering its next state
    match &t.action {
        Action::Finish { result } => {
            x.life = Life::Terminating;
            x.how = How::Finish;
            x.result = Some(result.clone());
        }
        Action::Fail { error } => {
            x.life = Life::Terminating;
            x.how = How::Fail;
            x.result = Some(error.clone());
        }
        _ => {
            if let Target::State(next) = &t.to {
                x.st = next.clone();
            }
        }
    }
    d.put_agent(a, x);
    for (kid, cdef, start, p, input) in kids_started {
        let prev = d.view().agent(&kid);
        let _ = input; // the child's input is its spawn promise's arguments; its context starts empty
        d.put_agent(&kid, Agent {
            def: cdef, life: Life::Active, st: start, step: 0, ctx: Value::Object(Default::default()), pp: Some(p), how: How::None, result: None,
            seq: prev.map_or(0, |x| x.seq) + 1,
        });
    }
    for (kid, sigs) in sig_to {
        d.enqueue(&kid, &sigs);
    }
    d.d.inbox_remove.extend(t.consume.iter().cloned());
    d.d.committed = Some(Committed {
        agent: a.into(), step: k, from: s, to: t.to.clone(), action: t.action.clone(), ctx: t.ctx.clone(),
        consumed: t.consume.clone(), ids, view: m, members, taken, joined,
    });
    Ok(())
}

fn apply_signal<V: KView>(d: &mut Draft<'_, V>, a: &str) -> Result<(), Refused> {
    let mut q = d.view().sigq(a);
    let h = q.pop_front().ok_or_else(|| Refused("no queued signal".into()))?;
    d.d.sigq.insert(a.into(), q);
    let mut x = d.agent(a)?;
    let life = x.life;
    match (h.sig, life) {
        (Sig::Stop, Life::Active) => {
            x.life = Life::Stopped;
            d.put_agent(a, x);
        }
        (Sig::Cont, Life::Stopped | Life::Faulted) => {
            x.life = Life::Active;
            x.seq += 1;
            d.put_agent(a, x);
        }
        (Sig::Term, Life::Active | Life::Stopped | Life::Faulted | Life::Terminating) => {
            if life != Life::Terminating {
                x.how = How::Signal;
            }
            x.life = Life::Terminating;
            let open = d.open(a);
            let any_non_child = open.iter().any(|p| d.view().promise(p).is_some_and(|r| r.kind != Kind::Child));
            let n = x.seq + 1;
            if any_non_child {
                x.seq = n;
            }
            d.put_agent(a, x);
            let kids = d.cancel(&open, n)?;
            for k in kids {
                d.enqueue(&k, &BTreeSet::from([Sig::Term]));
            }
        }
        (Sig::Kill, l) if l.live() => {
            // a and its live descendants
            let mut dset = BTreeSet::new();
            let mut stack = vec![a.to_string()];
            while let Some(c) = stack.pop() {
                if d.view().agent(&c).is_some_and(|y| y.life.live()) && dset.insert(c.clone()) {
                    stack.extend(d.view().children(&c));
                }
            }
            let mut cut: BTreeSet<Pid> = BTreeSet::new();
            for c in &dset {
                cut.extend(d.open(c));
                if let Some(pp) = d.agent(c)?.pp {
                    if !dset.contains(&pp.agent) && d.promise(&pp)?.obs == Obs::Pending {
                        cut.insert(pp);
                    }
                }
            }
            let owners: BTreeSet<String> = cut.iter().map(|p| p.agent.clone()).collect();
            let mut num: BTreeMap<String, u64> = BTreeMap::new();
            for o in owners {
                num.insert(o.clone(), d.bump(&o)?);
            }
            for c in &dset {
                let mut y = d.agent(c)?;
                y.life = Life::Killed;
                y.how = How::Signal;
                d.put_agent(c, y);
            }
            for p in cut {
                let mut r = d.promise(&p)?;
                r.obs = Obs::Cancelled;
                r.rs = num[&p.agent];
                d.put_promise(p, r);
            }
        }
        (Sig::Usr, _) => {
            let msg = h.msg.ok_or_else(|| Refused("a USR carries a message".into()))?;
            x.seq += 1;
            d.put_agent(a, x);
            d.d.inbox_add.entry(a.into()).or_default().insert(msg, h.body);
        }
        _ => {} // does not apply in this life: dropped
    }
    Ok(())
}

// ---------------------------------------------------------------------------------------------
// In-memory state

/// The kernel state in memory (tests, conformance, the reference for the store).
#[derive(Debug, Clone, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Mem {
    pub agents: BTreeMap<String, Agent>,
    pub proms: BTreeMap<Pid, Promise>,
    #[serde(with = "pairs")]
    pub labels: BTreeMap<(String, String), BTreeSet<Pid>>,
    pub inbox: BTreeMap<String, BTreeMap<MsgId, Option<Value>>>,
    pub sigq: BTreeMap<String, VecDeque<Queued>>,
}

impl Mem {
    /// A run with root `id` running definition `def` from its start state (the start is an event).
    pub fn start(defs: &impl Defs, id: &str, def: &str, input: Value) -> Result<Mem, Refused> {
        let start = defs.def(def).ok_or_else(|| Refused(format!("no definition {def}")))?.start.clone();
        let mut m = Mem::default();
        m.agents.insert(id.into(), Agent {
            def: def.into(), life: Life::Active, st: start, step: 0, ctx: input, pp: None, how: How::None, result: None, seq: 1,
        });
        Ok(m)
    }

    pub fn apply(&mut self, d: &Delta) {
        for (a, x) in &d.agents {
            self.agents.insert(a.clone(), x.clone());
        }
        for (p, r) in &d.promises {
            self.proms.insert(p.clone(), r.clone());
        }
        for (a, l, p) in &d.label_add {
            self.labels.entry((a.clone(), l.clone())).or_default().insert(p.clone());
        }
        for (a, l, p) in &d.label_remove {
            if let Some(s) = self.labels.get_mut(&(a.clone(), l.clone())) {
                s.remove(p);
            }
        }
        for (a, add) in &d.inbox_add {
            self.inbox.entry(a.clone()).or_default().extend(add.clone());
        }
        for i in self.inbox.values_mut() {
            i.retain(|m, _| !d.inbox_remove.contains(m));
        }
        for (a, q) in &d.sigq {
            self.sigq.insert(a.clone(), q.clone());
        }
        // One representation per state: no empty queues, inboxes or labels.
        self.sigq.retain(|_, q| !q.is_empty());
        self.inbox.retain(|_, i| !i.is_empty());
        self.labels.retain(|_, l| !l.is_empty());
    }
}

impl KView for Mem {
    fn agent(&self, a: &str) -> Option<Agent> {
        self.agents.get(a).cloned()
    }
    fn promise(&self, p: &Pid) -> Option<Promise> {
        self.proms.get(p).cloned()
    }
    fn owned(&self, a: &str) -> Vec<Pid> {
        self.proms.keys().filter(|p| p.agent == a).cloned().collect()
    }
    fn label(&self, a: &str, l: &str) -> BTreeSet<Pid> {
        self.labels.get(&(a.to_string(), l.to_string())).cloned().unwrap_or_default()
    }
    fn inbox(&self, a: &str) -> BTreeMap<MsgId, Option<Value>> {
        self.inbox.get(a).cloned().unwrap_or_default()
    }
    fn sigq(&self, a: &str) -> VecDeque<Queued> {
        self.sigq.get(a).cloned().unwrap_or_default()
    }
    fn children(&self, a: &str) -> Vec<String> {
        self.agents.iter().filter(|(_, x)| x.pp.as_ref().is_some_and(|p| p.agent == a)).map(|(c, _)| c.clone()).collect()
    }
}
