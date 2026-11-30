//! What a handler sees and returns.
//!
//! Reads never end the handler: `ctx.input`, `ctx.data`, `ctx.promises(..)`, `ctx.joinable(..)`,
//! `ctx.results(..)`, `ctx.messages`, `ctx.events`. Every change IS the end of the handler: it
//! returns exactly one transition (`go`, `emit`, `spawn`, `join`, `cancel`, `signal`, `drop`,
//! `finish`, `fail`) or `pending()`. The engine commits the transition with `ctx.data` as the next
//! context, or faults the step with the reason if it breaks the state's declaration.
//!
//! Everything here is computed from the frozen snapshot of the run; nothing reaches outside.

use crate::agent::{Child, Item, FAIL, FINISH};
use crate::conditions::{pid_order, Cond, ConditionError, IntoSelection, Op, Selection};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

/// A transition the state's declaration does not allow (reported to the engine as a fault).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TransitionError(pub String);

/// A selection a transition may carry: it names a label or at least one id (the engine refuses
/// one that names nothing).
fn named(sel: &Selection) -> Result<&Selection, TransitionError> {
    if sel.label.is_none() && sel.ids.as_ref().is_none_or(|ids| ids.is_empty()) {
        return Err(TransitionError("a selection names a label or at least one id".into()));
    }
    Ok(sel)
}

impl std::fmt::Display for TransitionError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for TransitionError {}

/// One transition (or pending): what a handler returns. `body` is its wire form.
#[derive(Debug, Clone, PartialEq)]
pub struct Transition {
    pub body: Value,
}

impl Transition {
    pub fn is_pending(&self) -> bool {
        self.body["kind"] == "pending"
    }

    /// Consume these messages (ids, or messages with an `id`) when the transition commits.
    pub fn consume<I: IntoIterator<Item = V>, V: Into<Value>>(mut self, messages: I) -> Transition {
        if self.body["kind"] == "transition" {
            let ids: Vec<Value> = messages
                .into_iter()
                .map(Into::into)
                .map(|m| if m.is_object() { m["id"].clone() } else { m })
                .collect();
            self.body["transition"]["consume"] = json!(ids);
        }
        self
    }
}

/// One promise as the run's snapshot froze it: its resolution, joined, label, origin, value.
#[derive(Debug, Clone, PartialEq)]
pub struct PromiseView {
    pub id: String,
    /// `effect`, `child` or `timer`.
    pub kind: String,
    /// `pending`, `ok`, `fail`, `unknown` or `cancelled`.
    pub status: String,
    pub label: String,
    pub value: Value,
    pub error: Value,
    /// The step that joined it.
    pub joined: Option<u64>,
    /// Its place in the order of resolutions (0 while pending).
    pub rs: u64,
    /// `{step, state, n}`: where it was created.
    pub created: Value,
    pub child: Option<String>,
    pub args: Value,
    pub effect: Option<String>,
}

impl PromiseView {
    pub fn resolved(&self) -> bool {
        self.status != "pending"
    }
    pub fn ok(&self) -> bool {
        self.status == "ok"
    }
    pub fn is_joined(&self) -> bool {
        self.joined.is_some()
    }
}

/// A view of the snapshot's promises: one label (or ids across labels), filtered (in id order).
#[derive(Debug, Clone, PartialEq)]
pub struct Promises {
    items: Vec<PromiseView>,
    pub label: Option<String>,
    pub kind: Option<String>,
    pub joined: String,
    pub narrowed: bool,
}

impl Promises {
    fn new(mut items: Vec<PromiseView>, label: Option<String>, narrowed: bool) -> Promises {
        items.sort_by_key(|p| pid_order(&p.id));
        Promises { items, label, kind: None, joined: "any".into(), narrowed }
    }

    fn with(&self, keep: impl Fn(&PromiseView) -> bool) -> Promises {
        Promises { items: self.items.iter().filter(|p| keep(p)).cloned().collect(), ..self.clone() }
    }

    fn of_kind(&self, kind: &str) -> Promises {
        Promises { kind: Some(kind.into()), ..self.with(|p| p.kind == kind) }
    }

    // ---- filters ----
    pub fn effects(&self) -> Promises {
        self.of_kind("effect")
    }
    pub fn children(&self) -> Promises {
        self.of_kind("child")
    }
    pub fn timers(&self) -> Promises {
        self.of_kind("timer")
    }
    /// The latest timer of this view.
    pub fn timer(&self) -> Option<PromiseView> {
        self.timers().items.last().cloned()
    }
    pub fn unjoined(&self) -> Promises {
        Promises { joined: "unjoined".into(), ..self.with(|p| p.joined.is_none()) }
    }
    pub fn joined(&self) -> Promises {
        Promises { joined: "joined".into(), ..self.with(|p| p.joined.is_some()) }
    }
    pub fn resolved(&self) -> Promises {
        Promises { narrowed: true, ..self.with(PromiseView::resolved) }
    }
    pub fn ok(&self) -> Promises {
        Promises { narrowed: true, ..self.with(PromiseView::ok) }
    }
    pub fn created_in(&self, state: &str) -> Promises {
        Promises { narrowed: true, ..self.with(|p| p.created["state"].as_str() == Some(state)) }
    }
    pub fn since(&self, step: u64) -> Promises {
        Promises { narrowed: true, ..self.with(|p| p.created["step"].as_u64().unwrap_or(0) >= step) }
    }

    // ---- summaries ----
    pub fn all_resolved(&self) -> bool {
        self.items.iter().all(PromiseView::resolved)
    }
    pub fn ok_count(&self) -> usize {
        self.items.iter().filter(|p| p.ok()).count()
    }
    pub fn open_count(&self) -> usize {
        self.items.iter().filter(|p| !p.resolved()).count()
    }
    pub fn ids(&self) -> Vec<String> {
        self.items.iter().map(|p| p.id.clone()).collect()
    }
    pub fn values(&self) -> Vec<Value> {
        self.items.iter().map(|p| p.value.clone()).collect()
    }
    pub fn iter(&self) -> std::slice::Iter<'_, PromiseView> {
        self.items.iter()
    }
    pub fn len(&self) -> usize {
        self.items.len()
    }
    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }
    pub fn get(&self, i: usize) -> Option<&PromiseView> {
        self.items.get(i)
    }

    /// This view as a selection: its label, or (without one) its ids across the agent's labels.
    /// Panics if it names neither (`ctx.all_promises()`); see `try_selection`.
    pub fn selection(&self) -> Selection {
        self.try_selection().unwrap_or_else(|e| panic!("{e}"))
    }

    /// This view as a selection; an error if it names neither a label nor ids.
    pub fn try_selection(&self) -> Result<Selection, ConditionError> {
        let ids = self.narrowed.then(|| self.ids());
        if self.label.is_none() && ids.is_none() {
            return Err(ConditionError(
                "a selection names a label or ids: ctx.promises(label) or ctx.promises_by_ids(ids)".into(),
            ));
        }
        Ok(Selection { label: self.label.clone(), kind: self.kind.clone(), joined: self.joined.clone(), ids })
    }
}

impl std::ops::Index<usize> for Promises {
    type Output = PromiseView;
    fn index(&self, i: usize) -> &PromiseView {
        &self.items[i]
    }
}

impl<'a> IntoIterator for &'a Promises {
    type Item = &'a PromiseView;
    type IntoIter = std::slice::Iter<'a, PromiseView>;
    fn into_iter(self) -> Self::IntoIter {
        self.items.iter()
    }
}

impl IntoSelection for &Promises {
    fn into_selection(self) -> Selection {
        self.selection()
    }
}

impl IntoSelection for Promises {
    fn into_selection(self) -> Selection {
        self.selection()
    }
}

fn inline(v: &Value) -> Value {
    v.get("inline").cloned().unwrap_or(Value::Null)
}

/// The context of one run of one state: the frozen snapshot, and the transitions it may return.
#[derive(Debug, Clone)]
pub struct Context {
    pub task: Value,
    pub run: String,
    pub agent: String,
    pub state: String,
    pub step: u64,
    pub input: Value,
    /// The agent's context: what the next transition carries (change it before returning).
    pub data: Map<String, Value>,
    pub imports: Value,
    pub workspace: Value,
    /// The state's declaration as the engine compiled it (`{to, uses}`).
    pub declaration: Value,
    pub seq: u64,
    /// The inbox as frozen: `[{id, body}]`.
    pub messages: Vec<Value>,
    /// What activated this run: the resolutions since the agent's last run, in order
    /// (`{kind: "resolved", promise, status, seq}`). None: it entered its state, a message
    /// arrived, or CONT.
    pub events: Vec<Value>,
    promises: Vec<PromiseView>,
}

impl Context {
    /// The context of a step task; `values` are the snapshot's values stored by reference, fetched
    /// before the handler runs (by promise id).
    pub fn new(task: Value, values: HashMap<String, Value>) -> Context {
        let snap = &task["snapshot"];
        let mut promises = vec![];
        if let Some(ps) = snap["promises"].as_object() {
            for (pid, p) in ps {
                let str_of = |k: &str| p[k].as_str().map(String::from);
                promises.push(PromiseView {
                    id: pid.clone(),
                    kind: str_of("kind").unwrap_or_default(),
                    status: str_of("status").unwrap_or_else(|| "pending".into()),
                    label: str_of("label").unwrap_or_default(),
                    value: values.get(pid).cloned().unwrap_or_else(|| inline(&p["value"])),
                    error: p["error"].clone(),
                    joined: p["joined"].as_u64(),
                    rs: p["rs"].as_u64().unwrap_or(0),
                    created: if p["created"].is_object() { p["created"].clone() } else { json!({}) },
                    child: str_of("child"),
                    args: p["args"].clone(),
                    effect: str_of("effect"),
                });
            }
        }
        Context {
            run: task["run"].as_str().unwrap_or("").into(),
            agent: task["agent"].as_str().unwrap_or("").into(),
            state: task["state"].as_str().unwrap_or("").into(),
            step: task["step"].as_u64().unwrap_or(0),
            input: task["input"].clone(),
            data: task["data"].as_object().cloned().unwrap_or_default(),
            imports: if task["imports"].is_object() { task["imports"].clone() } else { json!({}) },
            workspace: task["workspace"].clone(),
            declaration: if task["declaration"].is_object() { task["declaration"].clone() } else { json!({}) },
            seq: snap["seq"].as_u64().unwrap_or(0),
            messages: snap["messages"].as_array().cloned().unwrap_or_default(),
            events: snap["events"].as_array().cloned().unwrap_or_default(),
            promises,
            task,
        }
    }

    // ---- reads -------------------------------------------------------------------------------

    /// The snapshot's promises of a label.
    pub fn promises(&self, label: &str) -> Promises {
        Promises::new(self.promises.iter().filter(|p| p.label == label).cloned().collect(), Some(label.into()), false)
    }

    /// Every promise of the snapshot (no label: not a selection).
    pub fn all_promises(&self) -> Promises {
        Promises::new(self.promises.clone(), None, false)
    }

    /// The snapshot's promises with these ids, across the agent's labels (a selection without a
    /// label: the engine refuses ids that are not the agent's own promises).
    ///
    /// An id this run cannot see (unknown, another agent's, dropped) is an error, never silently
    /// left out: a selection must not shrink unseen.
    pub fn promises_by_ids<I: IntoIterator<Item = S>, S: AsRef<str>>(&self, ids: I) -> Result<Promises, TransitionError> {
        let wanted: Vec<String> = ids.into_iter().map(|s| s.as_ref().to_string()).collect();
        let unseen: Vec<&String> = wanted.iter().filter(|id| !self.promises.iter().any(|p| &p.id == *id)).collect();
        if !unseen.is_empty() {
            return Err(TransitionError(format!("no promise {} in this agent's labels", unseen.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", "))));
        }
        Ok(Promises::new(self.promises.iter().filter(|p| wanted.contains(&p.id)).cloned().collect(), None, true))
    }

    /// The joined promises of a label, in id order: each with its status, value and error
    /// (`ctx.results("search").iter().filter(|r| r.ok()).map(|r| &r.value)`).
    pub fn results(&self, label: &str) -> Vec<PromiseView> {
        self.promises(label).iter().filter(|p| p.joined.is_some()).cloned().collect()
    }

    fn members(&self, sel: &Selection) -> Vec<&PromiseView> {
        self.promises
            .iter()
            .filter(|p| sel.label.as_ref().is_none_or(|l| p.label == *l))
            .filter(|p| sel.kind.as_ref().is_none_or(|k| p.kind == *k))
            .filter(|p| match sel.joined.as_str() {
                "unjoined" => p.joined.is_none(),
                "joined" => p.joined.is_some(),
                _ => true,
            })
            .filter(|p| sel.ids.as_ref().is_none_or(|ids| ids.contains(&p.id)))
            .collect()
    }

    /// Whether a condition holds on the snapshot, and what a join would record (the engine's rules).
    pub fn evaluate(&self, cond: &Cond) -> (bool, Vec<String>) {
        fn earliest(mut ps: Vec<&PromiseView>, n: usize) -> Vec<String> {
            ps.sort_by_key(|p| {
                let (_, step, k) = pid_order(&p.id);
                (p.rs, step, k)
            });
            ps.into_iter().take(n).map(|p| p.id.clone()).collect()
        }
        let mut holds = vec![];
        let mut taken: Vec<String> = vec![];
        for r in &cond.rules {
            let ms = self.members(&r.sel);
            let res: Vec<&PromiseView> = ms.iter().copied().filter(|p| p.resolved()).collect();
            let ok: Vec<&PromiseView> = res.iter().copied().filter(|p| p.ok()).collect();
            let (h, t) = match r.op {
                Op::All => (res.len() == ms.len(), ms.iter().map(|p| p.id.clone()).collect()),
                Op::Any => (!res.is_empty(), res.iter().map(|p| p.id.clone()).collect()),
                Op::First => (!ok.is_empty(), earliest(ok, 1)),
                Op::Quorum(n) => (ok.len() >= n as usize, earliest(ok, n as usize)),
            };
            holds.push(h);
            if h {
                for x in t {
                    if !taken.contains(&x) {
                        taken.push(x);
                    }
                }
            }
        }
        let holds = match cond.comb {
            crate::conditions::Comb::And => holds.iter().all(|h| *h),
            crate::conditions::Comb::Or => holds.iter().any(|h| *h),
        };
        // the rule picks among all members; a join records only those not joined before
        let joined = |x: &String| self.promises.iter().any(|p| p.id == *x && p.joined.is_some());
        (holds, taken.into_iter().filter(|x| !joined(x)).collect())
    }

    /// Whether a join on the condition would be accepted now.
    pub fn joinable(&self, cond: &Cond) -> bool {
        self.evaluate(cond).0
    }

    // ---- transitions (each ends the handler) --------------------------------------------------

    fn check_target(&self, to: &str) -> Result<(), TransitionError> {
        if let Some(allowed) = self.declaration["to"].as_array() {
            if !allowed.iter().any(|t| t == to) {
                return Err(TransitionError(format!("state {} may not go to {to:?} (declared: {})", self.state, self.declaration["to"])));
            }
        }
        Ok(())
    }

    fn check_uses<'a>(&self, aliases: impl IntoIterator<Item = &'a str>) -> Result<(), TransitionError> {
        let uses = &self.declaration["uses"];
        let mut counts: Vec<(&str, u64)> = vec![];
        for a in aliases {
            match counts.iter_mut().find(|(x, _)| *x == a) {
                Some(c) => c.1 += 1,
                None => counts.push((a, 1)),
            }
        }
        for (a, n) in counts {
            let Some(max) = uses.get(a).and_then(Value::as_u64) else {
                return Err(TransitionError(format!("state {} does not declare uses {a:?}", self.state)));
            };
            if n > max {
                return Err(TransitionError(format!("state {} may start at most {max} of {a:?}, not {n}", self.state)));
            }
        }
        Ok(())
    }

    fn t(&self, to: &str, action: Value) -> Transition {
        Transition { body: json!({"kind": "transition", "transition": {"to": to, "action": action, "ctx": self.data, "consume": []}}) }
    }

    /// Go to a state.
    pub fn go(&self, to: &str) -> Result<Transition, TransitionError> {
        self.check_target(to)?;
        Ok(self.t(to, json!({"kind": "go"})))
    }

    /// Start effect invocations and timers under a label, and go to a state.
    pub fn emit<I: IntoIterator<Item = Item>>(&self, items: I, label: &str, to: &str) -> Result<Transition, TransitionError> {
        let items: Vec<Item> = items.into_iter().collect();
        self.check_target(to)?;
        self.check_uses(items.iter().filter_map(|it| match it {
            Item::Call { alias, .. } => Some(alias.as_str()),
            Item::Timer { .. } => None,
        }))?;
        Ok(self.t(to, json!({"kind": "emit", "label": label, "items": items.iter().map(Item::wire).collect::<Vec<_>>()})))
    }

    /// Start children under a label, and go to a state.
    pub fn spawn<I: IntoIterator<Item = Child>>(&self, children: I, label: &str, to: &str) -> Result<Transition, TransitionError> {
        let children: Vec<Child> = children.into_iter().collect();
        self.check_target(to)?;
        self.check_uses(children.iter().map(|c| c.alias.as_str()))?;
        Ok(self.t(to, json!({"kind": "spawn", "label": label, "children": children.iter().map(Child::wire).collect::<Vec<_>>()})))
    }

    /// Join what the condition takes, and go to a state (the condition must hold: check `joinable`).
    pub fn join(&self, cond: &Cond, to: &str) -> Result<Transition, TransitionError> {
        self.check_target(to)?;
        for r in &cond.rules {
            named(&r.sel)?;
        }
        if !self.joinable(cond) {
            return Err(TransitionError("the join's condition does not hold on this run's snapshot (check ctx.joinable first)".into()));
        }
        Ok(self.t(to, json!({"kind": "join", "cond": cond.wire()})))
    }

    /// Cancel the selected promises, and go to a state.
    pub fn cancel(&self, sel: impl IntoSelection, to: &str) -> Result<Transition, TransitionError> {
        self.check_target(to)?;
        Ok(self.t(to, json!({"kind": "cancel", "sel": named(&sel.into_selection())?.wire()})))
    }

    /// Signal the selected children (STOP, CONT, TERM or KILL), and go to a state.
    pub fn signal(&self, sel: impl IntoSelection, sig: &str, to: &str) -> Result<Transition, TransitionError> {
        if !["STOP", "CONT", "TERM", "KILL"].contains(&sig) {
            return Err(TransitionError("a signal is STOP, CONT, TERM or KILL".into()));
        }
        self.check_target(to)?;
        Ok(self.t(to, json!({"kind": "signal", "sel": named(&sel.into_selection())?.wire(), "sig": sig})))
    }

    /// Drop the selected promises, and go to a state.
    pub fn drop(&self, sel: impl IntoSelection, to: &str) -> Result<Transition, TransitionError> {
        self.check_target(to)?;
        Ok(self.t(to, json!({"kind": "drop", "sel": named(&sel.into_selection())?.wire()})))
    }

    /// End the agent with a result.
    pub fn finish(&self, result: Value) -> Result<Transition, TransitionError> {
        self.check_target(FINISH)?;
        Ok(self.t(FINISH, json!({"kind": "finish", "result": result})))
    }

    /// End the agent with an error.
    pub fn fail(&self, error: Value) -> Result<Transition, TransitionError> {
        self.check_target(FAIL)?;
        Ok(self.t(FAIL, json!({"kind": "fail", "error": error})))
    }

    /// Nothing to do on this snapshot: run again when it changes.
    pub fn pending(&self) -> Transition {
        Transition { body: json!({"kind": "pending"}) }
    }
}
