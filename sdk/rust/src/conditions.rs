//! Join conditions: a rule over a selection of promises, or `&` / `|` of rules, all evaluated on
//! the run's frozen snapshot.
//!
//! | rule            | holds when                    | a join takes                        |
//! |-----------------|-------------------------------|-------------------------------------|
//! | `all(sel)`      | every promise in sel resolved | all of sel                          |
//! | `any(sel)`      | at least one resolved         | the resolved ones                   |
//! | `first(sel)`    | at least one resolved ok      | the ok one resolved earliest        |
//! | `quorum(n, sel)`| at least n resolved ok        | the n ok ones resolved earliest     |
//!
//! "Resolved" is any final resolution: ok, fail, unknown or cancelled. A selection is a label
//! (`"jobs"`), a filtered view (`&ctx.promises("jobs").unjoined()`, or ids across the agent's
//! labels: `&ctx.promises_by_ids([..])`), or a `Selection`. Conditions are flat: combine rules with
//! `&` or with `|`, not both.
//!
//! `ctx.joinable(&cond)` evaluates the rule the engine evaluates; the engine re-checks every join
//! on its own copy of the snapshot and refuses one that does not hold.

use serde_json::{json, Value};

/// A label (or, without one, ids across the agent's labels), filtered by kind and joined,
/// optionally narrowed to ids. A selection names a label or ids; the engine refuses ids that are
/// not the agent's own promises.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Selection {
    pub label: Option<String>,
    /// `effect`, `child` or `timer` (None: any kind).
    pub kind: Option<String>,
    /// `any`, `unjoined` or `joined`.
    pub joined: String,
    pub ids: Option<Vec<String>>,
}

impl Selection {
    pub fn new(label: &str) -> Selection {
        Selection { label: Some(label.into()), kind: None, joined: "any".into(), ids: None }
    }

    /// These ids, across the agent's labels (no label).
    pub fn ids<I: IntoIterator<Item = S>, S: AsRef<str>>(ids: I) -> Selection {
        Selection { label: None, kind: None, joined: "any".into(), ids: Some(ids.into_iter().map(|s| s.as_ref().to_string()).collect()) }
    }

    pub fn wire(&self) -> Value {
        let ids = self.ids.as_ref().map(|ids| {
            let mut ids = ids.clone();
            ids.sort_by_key(|p| pid_order(p));
            ids
        });
        json!({"label": self.label, "kind": self.kind, "joined": self.joined, "ids": ids})
    }
}

/// The engine's order of promise ids (`<agent>/<step>.<n>`): agent, then step and position as numbers.
pub fn pid_order(pid: &str) -> (String, u64, u64) {
    let (agent, rest) = pid.rsplit_once('/').unwrap_or(("", pid));
    let (step, n) = rest.split_once('.').unwrap_or((rest, ""));
    (agent.to_string(), step.parse().unwrap_or(0), n.parse().unwrap_or(0))
}

/// Anything a condition accepts as a selection: a label, a `Selection`, or a view of promises.
pub trait IntoSelection {
    fn into_selection(self) -> Selection;
}

impl IntoSelection for Selection {
    fn into_selection(self) -> Selection {
        self
    }
}

impl IntoSelection for &Selection {
    fn into_selection(self) -> Selection {
        self.clone()
    }
}

impl IntoSelection for &str {
    fn into_selection(self) -> Selection {
        Selection::new(self)
    }
}

impl IntoSelection for String {
    fn into_selection(self) -> Selection {
        Selection::new(&self)
    }
}

impl IntoSelection for &String {
    fn into_selection(self) -> Selection {
        Selection::new(self)
    }
}

/// A rule's operator.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Op {
    All,
    Any,
    First,
    Quorum(u32),
}

/// One rule over a selection.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rule {
    pub op: Op,
    pub sel: Selection,
}

impl Rule {
    pub fn wire(&self) -> Value {
        let op = match self.op {
            Op::All => "all",
            Op::Any => "any",
            Op::First => "first",
            Op::Quorum(_) => "quorum",
        };
        let mut out = json!({"op": op, "sel": self.sel.wire()});
        if let Op::Quorum(n) = self.op {
            out["n"] = json!(n);
        }
        out
    }
}

/// How a condition combines its rules.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Comb {
    And,
    Or,
}

/// Rules combined with one operator (a single rule is a condition too).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Cond {
    pub comb: Comb,
    pub rules: Vec<Rule>,
}

/// Conditions are flat: `&` and `|` do not mix.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConditionError(pub String);

impl std::fmt::Display for ConditionError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ConditionError {}

impl Cond {
    fn one(op: Op, sel: Selection) -> Cond {
        Cond { comb: Comb::And, rules: vec![Rule { op, sel }] }
    }

    fn combine(comb: Comb, a: Cond, b: Cond) -> Result<Cond, ConditionError> {
        for c in [&a, &b] {
            if c.rules.len() > 1 && c.comb != comb {
                return Err(ConditionError("conditions are flat: combine rules with & or with |, not both".into()));
            }
        }
        Ok(Cond { comb, rules: a.rules.into_iter().chain(b.rules).collect() })
    }

    /// Both hold (`&`); an error if either side is an `|` of several rules.
    pub fn and(self, other: Cond) -> Result<Cond, ConditionError> {
        Cond::combine(Comb::And, self, other)
    }

    /// Either holds (`|`); an error if either side is an `&` of several rules.
    pub fn or(self, other: Cond) -> Result<Cond, ConditionError> {
        Cond::combine(Comb::Or, self, other)
    }

    pub fn wire(&self) -> Value {
        json!({"comb": match self.comb { Comb::And => "and", Comb::Or => "or" }, "rules": self.rules.iter().map(Rule::wire).collect::<Vec<_>>()})
    }
}

/// `a & b`; panics if the conditions mix `&` and `|` (use `Cond::and` for an error instead).
impl std::ops::BitAnd for Cond {
    type Output = Cond;
    fn bitand(self, other: Cond) -> Cond {
        self.and(other).unwrap_or_else(|e| panic!("{e}"))
    }
}

/// `a | b`; panics if the conditions mix `&` and `|` (use `Cond::or` for an error instead).
impl std::ops::BitOr for Cond {
    type Output = Cond;
    fn bitor(self, other: Cond) -> Cond {
        self.or(other).unwrap_or_else(|e| panic!("{e}"))
    }
}

/// Every promise in the selection resolved; a join takes all of them.
pub fn all(sel: impl IntoSelection) -> Cond {
    Cond::one(Op::All, sel.into_selection())
}

/// At least one resolved; a join takes the resolved ones.
pub fn any(sel: impl IntoSelection) -> Cond {
    Cond::one(Op::Any, sel.into_selection())
}

/// At least one resolved ok; a join takes the ok one resolved earliest.
pub fn first(sel: impl IntoSelection) -> Cond {
    Cond::one(Op::First, sel.into_selection())
}

/// At least `n` resolved ok; a join takes the `n` ok ones resolved earliest. Panics if `n` is 0.
pub fn quorum(n: u32, sel: impl IntoSelection) -> Cond {
    assert!(n >= 1, "a quorum is at least 1");
    Cond::one(Op::Quorum(n), sel.into_selection())
}
