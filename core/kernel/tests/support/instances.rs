#![allow(dead_code)] // each test uses part of it
//! The instance graphs of `formal/models/Instances.tla`, for the conformance tests of the kernel
//! (`core/kernel/tests/exec_conformance.rs`) and of the engine (`core/engine/tests/exec_conformance.rs`).
//! Keep them identical to the TLA+ definitions: the tests compare state counts with TLC's.
//!
//! The specification has one graph and pre-allocated agent slots; here each agent runs a definition
//! (`Def`) and spawns go through an agent import (`kid`) whose definition is the child's.

use entelia_kernel::exec::*;
use serde_json::{json, Value};
use std::collections::hash_map::DefaultHasher;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::{self, Write as _};
use std::hash::Hasher;

/// An item of an emit shape: `lo..=hi` invocations of an effect, or a timer.
#[derive(Clone, Debug)]
pub enum ItemShape {
    Effect(&'static str, u32, u32),
    Timer,
}

/// A transition shape (the specification's `T(to, act)`): what the handler may return; the counts,
/// arguments and context are chosen at run time.
#[derive(Clone, Debug)]
pub enum Shape {
    Go(&'static str),
    Emit(&'static str, &'static str, Vec<ItemShape>),
    Spawn(&'static str, &'static str, u32, u32),
    Join(&'static str, Cond),
    Cancel(&'static str, Selection),
    Signal(&'static str, Selection, Sig),
    Drop(&'static str, Selection),
    Finish,
    Fail,
}

pub struct Instance {
    pub defs: BTreeMap<String, Def>,
    /// State -> shapes.
    pub shapes: BTreeMap<String, Vec<Shape>>,
    pub root_def: String,
    /// Spawn promise id -> child slot (the specification's ChildFor).
    pub child_for: BTreeMap<Pid, String>,
    pub ctxs: Vec<Value>,
    pub effects: Vec<&'static str>,
}

impl Env for Instance {
    fn child_for(&self, p: &Pid, _def: &str) -> Option<String> {
        self.child_for.get(p).cloned()
    }
}

pub fn sel(l: &str) -> Selection {
    Selection { label: Some(l.into()), kind: None, joined: JoinedFilter::Any, ids: None }
}
pub fn sel_e(l: &str) -> Selection {
    Selection { label: Some(l.into()), kind: Some(Kind::Effect), joined: JoinedFilter::Any, ids: None }
}
pub fn sel_u(l: &str) -> Selection {
    Selection { label: Some(l.into()), kind: None, joined: JoinedFilter::Unjoined, ids: None }
}
pub fn sel_eu(l: &str) -> Selection {
    Selection { label: Some(l.into()), kind: Some(Kind::Effect), joined: JoinedFilter::Unjoined, ids: None }
}
pub fn only(op: RuleOp, s: Selection) -> Cond {
    Cond { comb: Comb::And, rules: vec![Rule { op, sel: s }] }
}

fn pid(a: &str, step: u32, n: u32) -> Pid {
    Pid { agent: a.into(), step, n }
}

type Groups<'a> = Vec<(&'a str, Vec<(&'a str, Vec<Shape>)>)>;

/// Build the definitions from the shapes: `to` and `uses` derived as the specification's MCTo/MCUses.
fn build(groups: Groups<'_>, child_of: &[(&str, &str)], start: &[(&str, &str)]) -> (BTreeMap<String, Def>, BTreeMap<String, Vec<Shape>>) {
    let mut defs = BTreeMap::new();
    let mut shapes = BTreeMap::new();
    for (def, states) in groups {
        let mut decls = BTreeMap::new();
        let mut imports = BTreeMap::new();
        for (s, sh) in &states {
            let mut to = BTreeSet::new();
            let mut uses: BTreeMap<String, u32> = BTreeMap::new();
            for x in sh {
                match x {
                    Shape::Go(t) | Shape::Join(t, _) | Shape::Cancel(t, _) | Shape::Signal(t, _, _) | Shape::Drop(t, _) => {
                        to.insert(Target::State(t.to_string()));
                    }
                    Shape::Emit(t, _, items) => {
                        to.insert(Target::State(t.to_string()));
                        for it in items {
                            if let ItemShape::Effect(e, _, hi) = it {
                                let m = uses.entry(e.to_string()).or_default();
                                *m = (*m).max(*hi);
                                imports.insert(e.to_string(), Import::Effect { effect: e.to_string() });
                            }
                        }
                    }
                    Shape::Spawn(t, _, _, hi) => {
                        to.insert(Target::State(t.to_string()));
                        let m = uses.entry("kid".into()).or_default();
                        *m = (*m).max(*hi);
                    }
                    Shape::Finish => {
                        to.insert(Target::Finish);
                    }
                    Shape::Fail => {
                        to.insert(Target::Fail);
                    }
                }
            }
            decls.insert(s.to_string(), StateDecl { to, uses });
            shapes.insert(s.to_string(), sh.clone());
        }
        if let Some((_, c)) = child_of.iter().find(|(d, _)| *d == def) {
            imports.insert("kid".into(), Import::Agent { def: c.to_string() });
        }
        let st = start.iter().find(|(d, _)| *d == def).expect("start").1;
        defs.insert(def.to_string(), Def { start: st.into(), states: decls, imports });
    }
    (defs, shapes)
}

/// The instance `name` (`Instance` in the TLA+ models); `join_op` is `JoinOp` for J.
pub fn instance(name: &str, join_op: RuleOp) -> Instance {
    use ItemShape as I;
    use Shape as S;
    let e = |x: &'static str| I::Effect(x, 1, 1);
    let (groups, child_of, start, child_for): (Groups<'_>, Vec<(&str, &str)>, Vec<(&str, &str)>, Vec<(Pid, &str)>) = match name {
        "A" => (vec![("A", vec![
                ("s1", vec![S::Emit("s2", "x", vec![e("e1")])]),
                ("s2", vec![S::Join("s3", only(RuleOp::All, sel("x")))]),
                ("s3", vec![S::Finish])])],
                vec![], vec![("A", "s1")], vec![]),
        "B" => (vec![("B", vec![
                ("p", vec![S::Emit("w", "x", vec![I::Effect("e1", 2, 2), e("e2"), I::Timer])]),
                ("w", vec![S::Join("d", only(RuleOp::Quorum(2), sel_eu("x"))), S::Go("p"), S::Cancel("g", sel_eu("x"))]),
                ("d", vec![S::Finish]), ("g", vec![S::Finish])])],
                vec![], vec![("B", "p")], vec![]),
        "C" => (vec![("C", vec![
                ("q", vec![S::Emit("v", "x", vec![e("ea"), e("eb")])]),
                ("v", vec![S::Join("f", only(RuleOp::All, sel("x")))]),
                ("f", vec![S::Finish])])],
                vec![], vec![("C", "q")], vec![]),
        "E" => (vec![("E", vec![
                ("s0", vec![S::Emit("s1", "x", vec![I::Effect("e1", 0, 2)])]),
                ("s1", vec![S::Join("s2", only(RuleOp::All, sel("x")))]),
                ("s2", vec![S::Finish])])],
                vec![], vec![("E", "s0")], vec![]),
        "J" => (vec![("J", vec![
                ("p", vec![S::Emit("w", "x", vec![I::Effect("e1", 3, 3), I::Timer])]),
                ("w", vec![S::Join("late", only(join_op, sel_e("x"))), S::Go("late")]),
                ("late", vec![S::Join("f", only(RuleOp::All, sel_eu("x"))), S::Finish,
                    S::Join("f", Cond { comb: Comb::Or, rules: vec![
                        Rule { op: RuleOp::First, sel: sel_eu("x") },
                        Rule { op: RuleOp::All, sel: Selection { label: Some("x".into()), kind: Some(Kind::Timer), joined: JoinedFilter::Any, ids: None } }] })]),
                ("f", vec![S::Finish])])],
                vec![], vec![("J", "p")], vec![]),
        "L" => (vec![("LP", vec![
                ("p0", vec![S::Spawn("p1", "kid", 1, 1)]),
                ("p1", vec![S::Join("p0", only(RuleOp::All, sel_u("kid"))), S::Join("p2", only(RuleOp::All, sel_u("kid")))]),
                ("p2", vec![S::Finish])]),
                ("LC", vec![("c0", vec![S::Finish, S::Fail])])],
                vec![("LP", "LC")], vec![("LP", "p0"), ("LC", "c0")],
                vec![(pid("r", 0, 1), "k1"), (pid("r", 2, 1), "k2")]),
        "P" => (vec![("P", vec![
                ("o", vec![S::Emit("w", "x", vec![e("e1"), I::Timer])]),
                ("w", vec![S::Join("w2", only(RuleOp::Any, sel_u("x"))), S::Go("w2"), S::Finish]),
                ("w2", vec![S::Go("w"), S::Join("w", only(RuleOp::All, sel("x"))),
                    S::Drop("w", Selection { label: Some("x".into()), kind: None, joined: JoinedFilter::Joined, ids: None }), S::Finish])])],
                vec![], vec![("P", "o")], vec![]),
        "D" => (vec![("DP", vec![
                ("p0", vec![S::Spawn("p1", "kid", 1, 1)]),
                ("p1", vec![S::Signal("p2", sel("kid"), Sig::Term), S::Join("p2", only(RuleOp::All, sel("kid")))]),
                ("p2", vec![S::Finish])]),
                ("DC", vec![
                ("c0", vec![S::Emit("c1", "y", vec![e("e2"), I::Timer])]),
                ("c1", vec![S::Join("c1", only(RuleOp::Any, sel_u("y"))), S::Finish])])],
                vec![("DP", "DC")], vec![("DP", "p0"), ("DC", "c0")], vec![(pid("r", 0, 1), "k")]),
        "M" => (vec![("MA", vec![
                ("a0", vec![S::Spawn("a1", "kid", 1, 1), S::Finish]),
                ("a1", vec![S::Join("a2", only(RuleOp::All, sel("kid")))]),
                ("a2", vec![S::Finish])]),
                ("MB", vec![
                ("b0", vec![S::Spawn("b1", "kid", 1, 1), S::Finish]),
                ("b1", vec![S::Join("b2", only(RuleOp::All, sel("kid")))]),
                ("b2", vec![S::Finish])])],
                vec![("MA", "MB"), ("MB", "MA")], vec![("MA", "a0"), ("MB", "b0")],
                vec![(pid("r", 0, 1), "k1"), (pid("k1", 0, 1), "k2")]),
        "T" => (vec![("TP", vec![
                ("tp0", vec![S::Spawn("tp1", "kid", 1, 1)]),
                ("tp1", vec![S::Signal("tp2", sel("kid"), Sig::Term)]),
                ("tp2", vec![S::Join("tp3", only(RuleOp::All, sel("kid")))]),
                ("tp3", vec![S::Finish])]),
                ("TC", vec![
                ("tc0", vec![S::Emit("tc1", "y", vec![e("e1")])]),
                ("tc1", vec![S::Join("tc2", only(RuleOp::All, sel("y")))]),
                ("tc2", vec![S::Finish])])],
                vec![("TP", "TC")], vec![("TP", "tp0"), ("TC", "tc0")], vec![(pid("r", 0, 1), "k")]),
        _ => panic!("no instance {name}"),
    };
    let root_def = groups[0].0.to_string();
    let (defs, shapes) = build(groups, &child_of, &start);
    let ctxs = if matches!(name, "A" | "C") { vec![json!("c0"), json!("c1")] } else { vec![json!("c0")] };
    let effects = match name {
        "C" => vec!["ea", "eb"],
        "M" | "L" => vec![],
        "D" => vec!["e2"],
        "B" => vec!["e1", "e2"],
        _ => vec!["e1"],
    };
    Instance { defs, shapes, root_def, ctxs, effects, child_for: child_for.into_iter().map(|(p, c)| (p, c.to_string())).collect() }
}

/// A timer's duration in the models (abstract; one value).
pub fn timer_seconds() -> Value {
    json!(60)
}
/// The error a `fail` returns in the models (abstract; one value).
pub fn fail_error() -> Value {
    json!("err")
}

/// Every concrete transition shape `sh` allows: counts within bounds, arguments from `args`, each
/// context. (Consumed messages and the view are chosen by the caller.)
pub fn transitions(sh: &Shape, ctxs: &[Value], args: &[Value]) -> Vec<Transition> {
    let mut actions: Vec<(Target, Action)> = vec![];
    match sh {
        Shape::Go(t) => actions.push((Target::State(t.to_string()), Action::Go)),
        Shape::Emit(t, l, items) => {
            let mut lists: Vec<Vec<Item>> = vec![vec![]];
            for it in items {
                let mut next = vec![];
                for base in &lists {
                    match it {
                        ItemShape::Timer => {
                            let mut b = base.clone();
                            b.push(Item::Timer { seconds: timer_seconds() });
                            next.push(b);
                        }
                        ItemShape::Effect(e, lo, hi) => {
                            for n in *lo..=*hi {
                                let mut partial = vec![base.clone()];
                                for _ in 0..n {
                                    partial = partial
                                        .into_iter()
                                        .flat_map(|b| {
                                            args.iter().map(move |a| {
                                                let mut b = b.clone();
                                                b.push(Item::Effect { import: e.to_string(), args: a.clone() });
                                                b
                                            })
                                        })
                                        .collect();
                                }
                                next.extend(partial);
                            }
                        }
                    }
                }
                lists = next;
            }
            for items in lists {
                actions.push((Target::State(t.to_string()), Action::Emit { label: l.to_string(), items }));
            }
        }
        Shape::Spawn(t, l, lo, hi) => {
            for n in *lo..=*hi {
                let children = (0..n).map(|_| ChildSpec { import: "kid".into(), input: ctxs[0].clone() }).collect();
                actions.push((Target::State(t.to_string()), Action::Spawn { label: l.to_string(), children }));
            }
        }
        Shape::Join(t, c) => actions.push((Target::State(t.to_string()), Action::Join { cond: c.clone() })),
        Shape::Cancel(t, s) => actions.push((Target::State(t.to_string()), Action::Cancel { sel: s.clone() })),
        Shape::Signal(t, s, g) => actions.push((Target::State(t.to_string()), Action::Signal { sel: s.clone(), sig: *g })),
        Shape::Drop(t, s) => actions.push((Target::State(t.to_string()), Action::Drop { sel: s.clone() })),
        Shape::Finish | Shape::Fail => {}
    }
    let mut out = vec![];
    for c in ctxs {
        for (to, action) in &actions {
            out.push(Transition { to: to.clone(), action: action.clone(), ctx: c.clone(), consume: BTreeSet::new() });
        }
        // finish's result is the final context (the specification's spawn value); fail's error is fixed
        match sh {
            Shape::Finish => out.push(Transition { to: Target::Finish, action: Action::Finish { result: c.clone() }, ctx: c.clone(), consume: BTreeSet::new() }),
            Shape::Fail => out.push(Transition { to: Target::Fail, action: Action::Fail { error: fail_error() }, ctx: c.clone(), consume: BTreeSet::new() }),
            _ => {}
        }
    }
    out
}

/// Every subset of a list.
pub fn subsets<T: Clone + Ord>(xs: &[T]) -> Vec<BTreeSet<T>> {
    (0..1u32 << xs.len())
        .map(|mask| xs.iter().enumerate().filter(|(i, _)| mask >> i & 1 == 1).map(|(_, m)| m.clone()).collect())
        .collect()
}

/// The views worth distinguishing for agent `a` (the specification's RsVals): 0 and every
/// resolution number of its promises.
pub fn views(v: &impl KView, a: &str) -> Vec<u64> {
    let mut s: BTreeSet<u64> = BTreeSet::from([0]);
    for p in v.owned(a) {
        if let Some(r) = v.promise(&p) {
            if r.obs.settled() {
                s.insert(r.rs);
            }
        }
    }
    s.into_iter().collect()
}

/// TLC's count of distinct states for a model, read from `formal/results/<model>.txt`.
pub fn expected(model: &str) -> usize {
    let path = format!("{}/../../formal/results/{model}.txt", env!("CARGO_MANIFEST_DIR"));
    let text = std::fs::read_to_string(&path).unwrap_or_else(|_| panic!("{path}: run `make check` in formal/ first"));
    assert!(text.contains("No error has been found"), "{path}: TLC did not pass this model");
    let line = text.lines().filter(|l| l.contains("distinct states found")).last().expect("a TLC result");
    let n = line.split(" distinct states found").next().unwrap().rsplit(' ').next().unwrap();
    n.replace(',', "").parse().unwrap()
}

/// A 128-bit fingerprint of a value's `Debug` form (two SipHash streams, no string built).
pub fn fingerprint<T: fmt::Debug>(x: &T) -> u128 {
    struct W(DefaultHasher, DefaultHasher);
    impl fmt::Write for W {
        fn write_str(&mut self, s: &str) -> fmt::Result {
            self.0.write(s.as_bytes());
            self.1.write(s.as_bytes());
            Ok(())
        }
    }
    let mut w = W(DefaultHasher::new(), DefaultHasher::new());
    w.1.write_u64(0x9e37_79b9_7f4a_7c15);
    write!(w, "{x:?}").expect("formatting a state");
    (u128::from(w.0.finish()) << 64) | u128::from(w.1.finish())
}

/// The guarantees of Kernel.tla (KSafety) on one state.
pub fn check_kernel(inst: &Instance, m: &Mem, log: &BTreeMap<(String, u32), Committed>, mail: &BTreeSet<MsgId>) -> Result<(), String> {
    for ((a, k), c) in log {
        let def = &inst.defs[&m.agents[a].def];
        within(def, &c.from, &Transition { to: c.to.clone(), action: c.action.clone(), ctx: c.ctx.clone(), consume: BTreeSet::new() })
            .map_err(|e| format!("OneAction: {e}"))?;
        if *k == 0 && c.from != def.start {
            return Err("ValidTransition: first transition not from the entry state".into());
        }
        if *k > 0 {
            let prev = log.get(&(a.clone(), k - 1)).ok_or("ValidTransition: steps not dense")?;
            if prev.to != Target::State(c.from.clone()) {
                return Err("ValidTransition: not along a target".into());
            }
        }
        if let Action::Join { cond } = &c.action {
            // JoinRule, from history: re-evaluate each rule on its recorded members at the view.
            let mut holds = vec![];
            let mut taken = BTreeSet::new();
            for (r, ms) in cond.rules.iter().zip(&c.members) {
                let ps: Vec<(Pid, Promise)> = ms.iter().map(|p| (p.clone(), m.proms[p].clone())).collect();
                let (h, t) = rule_on(r.op, &ps, c.view);
                if h {
                    taken.extend(t);
                }
                holds.push(h);
            }
            let ok = match cond.comb {
                Comb::And => holds.iter().all(|h| *h),
                Comb::Or => holds.iter().any(|h| *h),
            };
            if !ok || taken != c.taken || !c.joined.is_subset(&c.taken) {
                return Err("JoinRule".into());
            }
            for p in c.taken.difference(&c.joined) {
                if !m.proms[p].joined.is_some_and(|j| j < *k) {
                    return Err("JoinRule: taken but not joined before".into());
                }
            }
            for p in &c.joined {
                let r = &m.proms[p];
                if r.owner != *a || r.joined != Some(*k) {
                    return Err("JoinSound".into());
                }
                if !(r.obs.settled() && r.rs <= c.view) {
                    return Err("JoinOnResolved".into());
                }
            }
        }
    }
    for (a, ag) in &m.agents {
        if (0..ag.step).any(|k| !log.contains_key(&(a.clone(), k))) || log.keys().any(|(b, k)| b == a && *k >= ag.step) {
            return Err("ValidTransition: steps not dense".into());
        }
    }
    let mut ok_rs: BTreeMap<(String, u64), u32> = BTreeMap::new();
    for (p, r) in &m.proms {
        let c = log.get(&(p.agent.clone(), p.step)).ok_or("PromiseProvenance: no transition")?;
        let label = match &c.action {
            Action::Emit { label, .. } | Action::Spawn { label, .. } => label,
            _ => return Err("PromiseProvenance: not created by emit or spawn".into()),
        };
        if !c.ids.contains(p) || r.owner != p.agent || r.origin != c.from || &r.label != label {
            return Err("PromiseProvenance".into());
        }
        if let Some(j) = r.joined {
            let x = log.get(&(r.owner.clone(), j)).ok_or("JoinedByLog")?;
            if !matches!(x.action, Action::Join { .. }) || !x.joined.contains(p) {
                return Err("JoinedByLog".into());
            }
        }
        if (r.rs == 0) != (r.obs == Obs::Pending) || r.rs > m.agents[&r.owner].seq {
            return Err("KTypeOK: rs".into());
        }
        if r.obs == Obs::Ok {
            *ok_rs.entry((r.owner.clone(), r.rs)).or_default() += 1;
        }
        if r.kind == Kind::Child {
            match &r.child {
                Some(c) => {
                    if inst.child_for.get(p) != Some(c) || m.agents[c].pp.as_ref() != Some(p) {
                        return Err("ChildPerSpawn".into());
                    }
                }
                None => {
                    if r.obs != Obs::Fail {
                        return Err("ChildPerSpawn: refused spawn not failed".into());
                    }
                }
            }
        }
    }
    if ok_rs.values().any(|n| *n > 1) {
        return Err("UniqueOkOrder".into());
    }
    for ((a, _), ps) in &m.labels {
        for p in ps {
            if p.agent != *a || !m.proms.contains_key(p) {
                return Err("LabelIntegrity".into());
            }
        }
    }
    for (c, ag) in &m.agents {
        let open: Vec<&Promise> = m.proms.iter().filter(|(p, r)| p.agent == *c && !r.obs.settled()).map(|(_, r)| r).collect();
        if ag.life.live() {
            if let Some(pp) = &ag.pp {
                if m.agents[&pp.agent].life.ended() || m.proms[pp].obs.settled() || m.proms[pp].child.as_deref() != Some(c) {
                    return Err("ChildOwnership".into());
                }
            }
        }
        if ag.life.ended() && !open.is_empty() {
            return Err("EndedOwnsNothingOpen".into());
        }
        if (ag.life == Life::Terminating || ag.life.ended()) && open.iter().any(|r| r.kind == Kind::Timer) {
            return Err("TimersEndWithAgent".into());
        }
        if ag.life == Life::Done {
            if let Some(pp) = &ag.pp {
                let want = match ag.how {
                    How::Finish => Obs::Ok,
                    How::Fail => Obs::Fail,
                    _ => Obs::Cancelled,
                };
                if m.proms[pp].obs != want {
                    return Err("ChildResult".into());
                }
            }
        }
    }
    for msg in mail {
        let queued = m.sigq(&msg.agent).iter().any(|q| q.msg.as_ref() == Some(msg));
        let consumed = log.values().filter(|l| l.consumed.contains(msg)).count();
        let inbox = m.inbox(&msg.agent).contains_key(msg);
        if !(queued || (inbox && consumed == 0) || consumed == 1) {
            return Err("MessageIntegrity".into());
        }
    }
    Ok(())
}

/// The action properties of Kernel.tla on one step.
pub fn check_kernel_step(xm: &Mem, xlog: &BTreeMap<(String, u32), Committed>, ym: &Mem, ylog: &BTreeMap<(String, u32), Committed>) {
    for (a, before) in &xm.agents {
        let after = &ym.agents[a];
        if after.ctx != before.ctx || after.st != before.st || after.step != before.step {
            let l = ylog.get(&(a.clone(), before.step)).expect("ContextAtomicity: no committed transition");
            assert!(!xlog.contains_key(&(a.clone(), before.step)), "ContextAtomicity: not a new transition");
            assert!(l.ctx == after.ctx && after.step == before.step + 1, "ContextAtomicity");
        }
        assert!(after.seq >= before.seq, "SeqMonotonic");
        if before.life.ended() {
            let (mut b, mut c) = (before.clone(), after.clone());
            b.seq = 0;
            c.seq = 0;
            assert_eq!(b, c, "TerminalIsolation: an ended agent changed");
            assert!(ym.proms.iter().all(|(p, r)| xm.proms.contains_key(p) || r.owner != *a), "TerminalIsolation: new promise");
        }
    }
    for (p, r) in &xm.proms {
        let r2 = &ym.proms[p];
        if r.obs.settled() {
            assert!(r2.obs == r.obs && r2.val == r.val && r2.rs == r.rs, "ResolutionFinality");
        }
        assert!(r2.args == r.args && r2.label == r.label && r2.origin == r.origin, "ResolutionFinality: fixed fields");
        if r.joined.is_some() {
            assert_eq!(r2.joined, r.joined, "NoDuplicateJoin");
        } else if r2.joined.is_some() {
            let new: Vec<&Committed> = ylog.iter().filter(|(k, _)| !xlog.contains_key(*k)).map(|(_, c)| c).collect();
            assert!(new.iter().any(|c| c.agent == r.owner && c.joined.contains(p)), "JoinAtomicity");
        }
    }
}

