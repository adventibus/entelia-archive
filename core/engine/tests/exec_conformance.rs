//! Conformance of the Rust engine logic (`entelia_engine::exec`) with the TLA+ engine
//! (`formal/specs/Engine.tla`), the way `core/kernel/tests/exec_conformance.rs` does it for the kernel.
//!
//! The engine is the functions of `exec` over a `MemState`; the world around it (agent and effect
//! worker tasks, reports in flight, what effects did, receipts sent, the fault budget, the engine
//! being up) and the specification's history are modelled here exactly as `Engine.tla` models them.
//! From every initial state (every pinned version) every step of the specification's `Next` is tried.
//! In every state the safety properties of `Properties.tla` must hold, and on every step its action
//! properties; the number of distinct states must equal TLC's for the same engine model. Equal counts
//! with every property holding is evidence (not proof) that code and specification admit the same
//! behaviours at these sizes.

use entelia_engine::exec::*;
use entelia_kernel::exec::{self as k, Committed, KView, Kind, Life, Mem, MsgId, Obs, Pid, RuleOp, Sig, Transition};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashSet};

#[path = "../../kernel/tests/support/instances.rs"]
mod instances;
use instances::{Instance, Shape};

// ---------------------------------------------------------------------------------------------
// The models (formal/tools/models.py)

#[derive(Clone)]
struct Cfg {
    name: &'static str,
    instance: &'static str,
    join_op: RuleOp,
    policy_a: Policy,
    policy_b: Policy,
    reconcile_b: bool,
    args: Vec<Value>,
    vals: Vec<Value>,
    max_step: u32,
    signals: Vec<Sig>,
    max_signals: u32,
    faults: Vec<&'static str>,
    max_faults: u32,
    versions: Vec<&'static str>,
    observe_unknown: bool,
}

const ALL_FAULTS: [&str; 6] = ["lease", "worker", "engine", "effect", "report", "dup"];

fn cfg(name: &'static str, instance: &'static str, max_step: u32) -> Cfg {
    Cfg {
        name, instance, join_op: RuleOp::All, policy_a: Policy::Idempotent, policy_b: Policy::NonRepeatable, reconcile_b: true,
        args: vec![json!("a1")], vals: vec![json!("v1")], max_step, signals: vec![], max_signals: 0, faults: vec![], max_faults: 0,
        versions: vec!["v1"], observe_unknown: false,
    }
}

fn two(c: Cfg) -> Cfg {
    Cfg { args: vec![json!("a1"), json!("a2")], vals: vec![json!("v1"), json!("v2")], ..c }
}

impl Cfg {
    fn policy(&self, e: &str) -> Policy {
        match e {
            "ea" => self.policy_a,
            "eb" => self.policy_b,
            "e2" => Policy::NonRepeatable,
            _ => Policy::Idempotent,
        }
    }
    fn reconcilable(&self, e: &str) -> bool {
        if e == "eb" { self.reconcile_b } else { true }
    }
}

/// Shapes outside the declaration a faulty worker may propose (the specification's MCBad).
fn bad(inst: &str, st: &str) -> Vec<Shape> {
    match (inst, st) {
        ("A", "s1") => vec![Shape::Go("s3"), Shape::Emit("s2", "x", vec![instances::ItemShape::Effect("e1", 2, 2)])],
        _ => vec![],
    }
}

// ---------------------------------------------------------------------------------------------
// The world and the history

/// A set ordered and compared by `Debug` form (the values hold JSON, which has no order).
#[derive(Clone)]
struct Set<T>(BTreeMap<String, T>);

impl<T: std::fmt::Debug> Set<T> {
    fn new() -> Self {
        Set(BTreeMap::new())
    }
    fn insert(&mut self, t: T) {
        self.0.insert(format!("{t:?}"), t);
    }
    fn remove(&mut self, key: &str) {
        self.0.remove(key);
    }
    fn items(&self) -> impl Iterator<Item = (&String, &T)> {
        self.0.iter()
    }
    fn values(&self) -> impl Iterator<Item = &T> {
        self.0.values()
    }
}

impl<T> std::fmt::Debug for Set<T> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_set().entries(self.0.keys()).finish()
    }
}

#[derive(Debug, Clone)]
struct Execution {
    pid: Pid,
    ep: u32,
    args: Value,
    r: Res,
    val: Option<Value>,
    applied: bool,
}

#[derive(Debug, Clone)]
struct ETask {
    pid: Pid,
    ep: u32,
    ver: String,
    args: Value,
}

/// A worker's report with the snapshot its task carried (the specification's r.sn).
#[derive(Debug, Clone)]
struct Rep {
    r: Report,
    sn: Snapshot,
}

#[derive(Debug, Clone)]
struct CommitRec {
    a: String,
    k: u32,
    ep: u32,
    lep: u32,
    held: bool,
    sn: Snapshot,
    snap: Option<Snapshot>,
    msgs: BTreeSet<MsgId>,
    hb: u64,
}

/// The engine state plus the kernel's history: every committed transition, captured as the engine
/// applies the kernel's deltas (history stays out of the engine's own state).
#[derive(Clone, Debug)]
struct Hist {
    s: MemState,
    log: BTreeMap<(String, u32), Committed>,
}

impl k::KView for Hist {
    fn agent(&self, a: &str) -> Option<k::Agent> {
        self.s.agent(a)
    }
    fn promise(&self, p: &Pid) -> Option<k::Promise> {
        self.s.promise(p)
    }
    fn owned(&self, a: &str) -> Vec<Pid> {
        self.s.owned(a)
    }
    fn label(&self, a: &str, l: &str) -> BTreeSet<Pid> {
        self.s.label(a, l)
    }
    fn inbox(&self, a: &str) -> BTreeMap<MsgId, Option<Value>> {
        self.s.inbox(a)
    }
    fn sigq(&self, a: &str) -> std::collections::VecDeque<k::Queued> {
        self.s.sigq(a)
    }
    fn children(&self, a: &str) -> Vec<String> {
        self.s.children(a)
    }
}

impl State for Hist {
    fn config(&self) -> &RunConfig {
        self.s.config()
    }
    fn handled(&self, a: &str) -> u64 {
        self.s.handled(a)
    }
    fn lease(&self, a: &str) -> Lease {
        self.s.lease(a)
    }
    fn snap(&self, a: &str) -> Option<Snapshot> {
        self.s.snap(a)
    }
    fn inv(&self, p: &Pid) -> Option<Inv> {
        self.s.inv(p)
    }
    fn invocations(&self) -> Vec<Pid> {
        self.s.invocations()
    }
    fn receipt(&self, a: &str, k: u32, ep: u32) -> Option<Receipt> {
        self.s.receipt(a, k, ep)
    }
    fn apply_kernel(&mut self, d: &k::Delta) {
        if let Some(c) = &d.committed {
            self.log.insert((c.agent.clone(), c.step), c.clone());
        }
        self.s.apply_kernel(d);
    }
    fn set_handled(&mut self, a: &str, n: u64) {
        self.s.set_handled(a, n)
    }
    fn set_lease(&mut self, a: &str, l: Lease) {
        self.s.set_lease(a, l)
    }
    fn set_snap(&mut self, a: &str, x: Option<Snapshot>) {
        self.s.set_snap(a, x)
    }
    fn set_inv(&mut self, p: &Pid, i: Inv) {
        self.s.set_inv(p, i)
    }
    fn set_receipt(&mut self, a: &str, k: u32, ep: u32, r: Receipt) {
        self.s.set_receipt(a, k, ep, r)
    }
}

#[derive(Clone, Debug)]
struct World {
    m: Hist,
    // kernel history
    mail: BTreeSet<MsgId>,
    stops: BTreeMap<String, u32>,
    nsig: u32,
    up: bool,
    // W
    aw: Set<Task>,
    rep: Set<Rep>,
    ew: Set<ETask>,
    erep: Set<EffectReport>,
    exec: Set<Execution>,
    receipts: BTreeSet<(String, u32, u32, String)>,
    // H
    commits: Set<CommitRec>,
    launched: BTreeSet<(Pid, u32, String, String)>,
    reported: BTreeSet<(Pid, u32)>,
    faults: u32,
    pendings: BTreeSet<(String, u32, u32, u64, u64)>,
}

impl World {
    fn applied(&self, p: &Pid) -> Vec<&Execution> {
        self.exec.values().filter(|x| x.pid == *p && x.applied).collect()
    }
}

struct M {
    c: Cfg,
    inst: Instance,
}

fn results(c: &Cfg) -> Vec<(Res, Option<Value>)> {
    c.vals.iter().map(|v| (Res::Ok, Some(v.clone()))).chain([(Res::Fail, None)]).collect()
}


// ---------------------------------------------------------------------------------------------
// Next

fn next(md: &M, w: &World) -> Vec<World> {
    let c = &md.c;
    let defs = &md.inst.defs;
    let env = &md.inst;
    let mut out = vec![];
    let can = |w: &World, f: &str| c.faults.contains(&f) && w.faults < c.max_faults;
    let mut step = |f: &dyn Fn(&mut World) -> Result<(), Refused>| {
        let mut n = w.clone();
        if f(&mut n).is_ok() {
            out.push(n);
        }
    };
    let agents: Vec<String> = w.m.s.k.agents.keys().cloned().collect();

    for a in &agents {
        let ag = &w.m.s.k.agents[a];
        if w.up {
            if ag.step < c.max_step {
                step(&|n| freeze(&mut n.m, a).map(|_| ()));
            }
            step(&|n| {
                let t = acquire_lease(&mut n.m, a)?;
                n.aw.insert(t);
                Ok(())
            });
            let l = w.m.lease(a);
            if l.held && !w.aw.values().any(|t| t.agent == *a && t.ep == l.ep) && !w.rep.values().any(|r| r.r.agent == *a && r.r.ep == l.ep && r.r.step == ag.step) {
                step(&|n| timeout_lease(&mut n.m, a));
            }
            if can(w, "lease") {
                step(&|n| {
                    timeout_lease(&mut n.m, a)?;
                    n.faults += 1;
                    Ok(())
                });
            }
            step(&|n| {
                let before = n.m.s.k.agents[a].life;
                apply_signal(defs, env, &mut n.m, a)?;
                if before == Life::Active && n.m.s.k.agents[a].life == Life::Stopped {
                    *n.stops.entry(a.clone()).or_default() += 1;
                }
                Ok(())
            });
            step(&|n| finish(defs, env, &mut n.m, a));
            if w.nsig < c.max_signals && ag.life != Life::Absent {
                for g in &c.signals {
                    step(&|n| {
                        let msg = (*g == Sig::Usr).then(|| MsgId { agent: a.clone(), n: n.nsig as u64 });
                        receive_signal(defs, env, &mut n.m, a, *g, msg.clone(), None)?;
                        n.nsig += 1;
                        if let Some(m) = msg {
                            n.mail.insert(m);
                        }
                        Ok(())
                    });
                }
            }
        }
    }

    for (key, t) in w.aw.items() {
        // ExecuteHandler: a transition (any shape, or a Bad one), pending, or a handler fault
        let st = &t.state;
        let mut shapes = md.inst.shapes[st].clone();
        shapes.extend(bad(c.instance, st));
        let mut msgs: Vec<MsgId> = t.snap.msgs.keys().cloned().collect();
        for m in w.m.s.k.inbox(&t.agent).into_keys() {
            if !msgs.contains(&m) {
                msgs.push(m);
            }
        }
        for sh in &shapes {
            for tr in instances::transitions(sh, &md.inst.ctxs, &c.args) {
                for consume in instances::subsets(&msgs) {
                    let mut tr = tr.clone();
                    tr.consume = consume;
                    let r = Rep { r: Report { agent: t.agent.clone(), ep: t.ep, step: t.step, outcome: Outcome::Transition { transition: tr } }, sn: t.snap.clone() };
                    step(&|n| {
                        n.aw.remove(key);
                        n.rep.insert(r.clone());
                        Ok(())
                    });
                }
            }
        }
        step(&|n| {
            n.aw.remove(key);
            n.rep.insert(Rep { r: Report { agent: t.agent.clone(), ep: t.ep, step: t.step, outcome: Outcome::Pending }, sn: t.snap.clone() });
            Ok(())
        });
        if can(w, "handler") {
            step(&|n| {
                n.aw.remove(key);
                n.rep.insert(Rep { r: Report { agent: t.agent.clone(), ep: t.ep, step: t.step, outcome: Outcome::Fault { message: String::new() } }, sn: t.snap.clone() });
                n.faults += 1;
                Ok(())
            });
        }
        if can(w, "worker") {
            step(&|n| {
                n.aw.remove(key);
                n.faults += 1;
                Ok(())
            });
        }
    }

    for (key, r) in w.rep.items() {
        if w.up {
            let cur = current(&w.m, &r.r);
            let run = |n: &mut World| -> Result<(), Refused> {
                let a = r.r.agent.clone();
                let (lep, held, snap, hb) = (n.m.lease(&a).ep, n.m.lease(&a).held, n.m.snap(&a), n.m.handled(&a));
                let ans = report(defs, env, &mut n.m, &r.r)?;
                let name = format!("{ans:?}").to_lowercase();
                n.receipts.insert((a.clone(), r.r.step, r.r.ep, name));
                match ans {
                    Receipt::Committed if cur => {
                        let msgs = match &r.r.outcome {
                            Outcome::Transition { transition } => transition.consume.clone(),
                            _ => BTreeSet::new(),
                        };
                        n.commits.insert(CommitRec { a: a.clone(), k: r.r.step, ep: r.r.ep, lep, held, sn: r.sn.clone(), snap, msgs, hb });
                    }
                    Receipt::Pending if cur => {
                        n.pendings.insert((a.clone(), r.r.step, r.r.ep, r.sn.seq, hb));
                    }
                    _ => {}
                }
                Ok(())
            };
            step(&|n| {
                run(n)?;
                n.rep.remove(key);
                Ok(())
            });
            if cur && can(w, "dup") {
                step(&|n| {
                    run(n)?;
                    n.faults += 1;
                    Ok(())
                });
            }
        }
        if can(w, "report") {
            step(&|n| {
                n.rep.remove(key);
                n.faults += 1;
                Ok(())
            });
        }
    }

    for (p, inv) in &w.m.s.journal {
        if !w.up {
            continue;
        }
        step(&|n| {
            let t = dispatch(&mut n.m, p)?;
            n.launched.insert((p.clone(), t.ep, t.effect.clone(), t.version.clone()));
            n.ew.insert(ETask { pid: p.clone(), ep: t.ep, ver: t.version, args: t.args });
            Ok(())
        });
        let running = matches!(inv.st, InvSt::Running | InvSt::CancelReq);
        let lost = running && !w.ew.values().any(|t| t.pid == *p && t.ep == inv.ep) && !w.erep.values().any(|r| r.pid == *p && r.ep == inv.ep);
        if lost {
            step(&|n| give_up(defs, env, &mut n.m, p));
        }
        if running && can(w, "effect") {
            for zombie in [true, false] {
                step(&|n| {
                    give_up(defs, env, &mut n.m, p)?;
                    if !zombie {
                        let gone: Vec<String> = n.ew.items().filter(|(_, t)| t.pid == *p).map(|(k, _)| k.clone()).collect();
                        gone.iter().for_each(|k| n.ew.remove(k));
                    }
                    n.faults += 1;
                    Ok(())
                });
            }
        }
        step(&|n| {
            let t = retry(&mut n.m, p)?;
            n.launched.insert((p.clone(), t.ep, t.effect.clone(), t.version.clone()));
            n.ew.insert(ETask { pid: p.clone(), ep: t.ep, ver: t.version, args: t.args });
            Ok(())
        });
        if inv.st == InvSt::Unknown {
            let applied = w.applied(p);
            assert!(applied.len() <= 1, "an Unknown invocation applied more than once");
            let answer = match applied.first() {
                Some(x) => ProviderAnswer::Applied { r: x.r, val: x.val.clone() },
                None => ProviderAnswer::AbsentFenced,
            };
            step(&|n| {
                reconcile(defs, env, &mut n.m, p, &answer)?;
                if answer == ProviderAnswer::AbsentFenced {
                    let gone: Vec<String> = n.ew.items().filter(|(_, t)| t.pid == *p).map(|(k, _)| k.clone()).collect();
                    gone.iter().for_each(|k| n.ew.remove(k));
                }
                Ok(())
            });
            for (r, val) in results(c) {
                step(&|n| decide(defs, env, &mut n.m, p, r, val.clone()));
            }
        }
    }

    if w.up {
        for p in w.m.s.k.proms.keys() {
            step(&|n| fire_timer(defs, env, &mut n.m, p));
        }
    }

    for (key, t) in w.ew.items() {
        let effect = w.m.s.k.proms[&t.pid].effect.clone().expect("an effect");
        let memo: Vec<&Execution> = if c.policy(&effect) == Policy::Deduplicated { w.applied(&t.pid) } else { vec![] };
        let outcomes: Vec<(Res, Option<Value>, bool)> = match memo.first() {
            Some(x) => vec![(x.r, x.val.clone(), false)],
            None => results(c).into_iter().map(|(r, v)| (r, v, true)).collect(),
        };
        for (r, val, applied) in outcomes {
            step(&|n| {
                n.ew.remove(key);
                n.exec.insert(Execution { pid: t.pid.clone(), ep: t.ep, args: t.args.clone(), r, val: val.clone(), applied });
                n.erep.insert(EffectReport { pid: t.pid.clone(), ep: t.ep, r, val: val.clone() });
                Ok(())
            });
        }
    }

    for (key, r) in w.erep.items() {
        if w.up {
            let rec = |n: &mut World| -> Result<(), Refused> {
                if n.m.inv(&r.pid).is_some_and(|i| i.ep == r.ep) {
                    n.reported.insert((r.pid.clone(), r.ep));
                }
                effect_report(defs, env, &mut n.m, r)
            };
            step(&|n| {
                rec(n)?;
                n.erep.remove(key);
                Ok(())
            });
            if can(w, "dup") {
                step(&|n| {
                    rec(n)?;
                    n.faults += 1;
                    Ok(())
                });
            }
        }
        if can(w, "report") {
            step(&|n| {
                n.erep.remove(key);
                n.faults += 1;
                Ok(())
            });
        }
    }

    if w.up && can(w, "engine") {
        step(&|n| {
            n.up = false;
            let ags: Vec<String> = n.m.s.k.agents.keys().cloned().collect();
            recover(&mut n.m, &ags);
            n.faults += 1;
            Ok(())
        });
    }
    if !w.up {
        step(&|n| {
            n.up = true;
            Ok(())
        });
    }
    out
}


// ---------------------------------------------------------------------------------------------
// Properties.tla

fn check(md: &M, w: &World) -> Result<(), String> {
    let m = &w.m;
    instances::check_kernel(&md.inst, &m.s.k, &m.log, &w.mail)?;
    let prom = |p: &Pid| &m.s.k.proms[p];
    for (a, ag) in &m.s.k.agents {
        let l = m.lease(a);
        let tasks = w.aw.values().filter(|t| t.agent == *a && t.ep == l.ep && l.held).count();
        let reports = w.rep.values().filter(|r| r.r.agent == *a && current(m, &r.r)).count();
        if tasks + reports > 1 {
            return Err(format!("SingleAttempt: {a}"));
        }
        if ag.life == Life::Faulted && m.snap(a).is_none() {
            return Err("FaultKeepsSnapshot".into());
        }
        if m.handled(a) > ag.seq {
            return Err("TypeOK: handled".into());
        }
        if let Some(s) = m.snap(a) {
            if s.seq <= m.handled(a) {
                return Err("RunAfterEvent".into());
            }
            for (p, o) in &s.obs {
                let r = prom(p);
                if o.st.settled() && (o.st != r.obs || o.val != r.val || o.rs != r.rs || o.joined != r.joined) {
                    return Err("SnapshotStability".into());
                }
                if o.joined != r.joined {
                    return Err("SnapshotStability: joined".into());
                }
            }
        }
    }
    for c in w.commits.values() {
        if !(c.held && c.ep == c.lep) {
            return Err("LeaseFencing".into());
        }
        if c.snap.as_ref() != Some(&c.sn) {
            return Err("CommitUsesFrozenSnapshot".into());
        }
        if c.sn.seq <= c.hb {
            return Err("NoSpuriousRun: commit".into());
        }
        if !c.msgs.iter().all(|x| c.sn.msgs.contains_key(x)) {
            return Err("ConsumeOnlySeen".into());
        }
    }
    for (_, _, _, sq, hb) in &w.pendings {
        if sq <= hb {
            return Err("NoSpuriousRun: pending".into());
        }
    }
    let mut ans: BTreeMap<(String, u32, u32), &String> = BTreeMap::new();
    for (a, k, ep, st) in &w.receipts {
        if let Some(prev) = ans.insert((a.clone(), *k, *ep), st) {
            if prev != st {
                return Err("ReceiptConsistency".into());
            }
        }
    }
    for x in w.m.log.values() {
        if let k::Action::Join { .. } = &x.action {
            let c = w.commits.values().find(|c| c.a == x.agent && c.k == x.step).ok_or("ViewIsSnapshot: no commit")?;
            if x.view > c.sn.seq || m.s.k.owned(&x.agent).iter().any(|p| {
                let r = prom(p);
                r.obs.settled() && r.rs <= c.sn.seq && r.rs > x.view
            }) {
                return Err("ViewIsSnapshot".into());
            }
        }
    }
    for (p, _ep, e, ver) in &w.launched {
        let made = w.m.log.values().any(|l| l.ids.contains(p));
        if !made || prom(p).kind != Kind::Effect || prom(p).effect.as_deref() != Some(e.as_str()) {
            return Err("CommitBeforeLaunch".into());
        }
        if m.s.run.link.get(e) != Some(ver) {
            return Err("BindingStability".into());
        }
    }
    for l in w.m.log.values() {
        for p in &l.ids {
            if !m.s.k.proms.contains_key(p) || (prom(p).kind == Kind::Effect && !m.s.journal.contains_key(p)) {
                return Err("NoLostIntent".into());
            }
        }
    }
    for x in w.exec.values() {
        if Some(&x.args) != prom(&x.pid).args.as_ref() {
            return Err("ArgumentStability: execution".into());
        }
    }
    for t in w.ew.values() {
        if Some(&t.args) != prom(&t.pid).args.as_ref() {
            return Err("ArgumentStability: task".into());
        }
    }
    for (p, j) in &m.s.journal {
        let pr = prom(p);
        let applied = w.applied(p);
        if matches!(j.st, InvSt::DoneOk | InvSt::DoneFail | InvSt::AfterCancel) {
            let real = if j.src == Some(Source::Report) {
                w.exec.values().any(|x| x.pid == *p && x.ep == j.ep && Some(x.r) == j.r && x.val == j.val)
            } else {
                applied.iter().any(|x| Some(x.r) == j.r && x.val == j.val)
            };
            if !real {
                return Err("ResultIntegrity: journal".into());
            }
        }
        if matches!(pr.obs, Obs::Ok | Obs::Fail) {
            let done = if pr.obs == Obs::Ok { InvSt::DoneOk } else { InvSt::DoneFail };
            let dec = j.dec.map(|d| if d == Res::Ok { Obs::Ok } else { Obs::Fail });
            if !((j.st == done && j.val == pr.val) || (j.st == InvSt::Absent && pr.obs == Obs::Fail) || dec == Some(pr.obs)) {
                return Err("ResultIntegrity: observation".into());
            }
        }
        if pr.obs == Obs::Ok && j.dec.is_none() && !w.exec.values().any(|x| x.pid == *p && x.r == Res::Ok && x.val == pr.val) {
            return Err("ResultIdentity".into());
        }
        let e = pr.effect.as_deref().unwrap();
        if j.src == Some(Source::Reconcile) && !md.c.reconcilable(e) {
            return Err("ReconcileOnlyIfSupported".into());
        }
        if j.st == InvSt::Absent && !applied.is_empty() {
            return Err("ReconcileTruth".into());
        }
        let pol = md.c.policy(e);
        if matches!(pol, Policy::Deduplicated | Policy::NonRepeatable) && applied.len() > 1 {
            return Err("AtMostOnce".into());
        }
        if pol == Policy::NonRepeatable && j.ep > 1 {
            return Err("NoAutoRerun".into());
        }
        if pol == Policy::NonRepeatable && j.ep >= 1 && j.st == InvSt::Cancelled {
            return Err("NoForgottenInvocation".into());
        }
        let unknown_ok = if md.c.observe_unknown { j.st != InvSt::Unknown || pr.obs != Obs::Pending } else { pr.obs != Obs::Unknown };
        if !unknown_ok {
            return Err("UnknownSemantics".into());
        }
    }
    for (p, _) in &w.reported {
        if !matches!(m.s.journal[p].st, InvSt::DoneOk | InvSt::DoneFail | InvSt::AfterCancel) {
            return Err("LateResultRecorded".into());
        }
    }
    Ok(())
}

fn check_step(x: &World, y: &World) {
    instances::check_kernel_step(&x.m.s.k, &x.m.log, &y.m.s.k, &y.m.log);
    for (a, s) in &x.m.s.snap {
        if let Some(s1) = y.m.s.snap.get(a) {
            assert_eq!(s, s1, "SnapshotFixed: {a}");
        }
    }
    for (p, j) in &x.m.s.journal {
        if j.st == InvSt::Unknown {
            let next = y.m.s.journal[p].st;
            assert!(matches!(next, InvSt::Unknown | InvSt::DoneOk | InvSt::DoneFail | InvSt::Absent | InvSt::Decided), "UnknownTraceable: {p:?} -> {next:?}");
        }
    }
    assert_eq!(x.m.s.run, y.m.s.run, "LinkPinned");
    for (a, h) in &x.m.s.handled {
        assert!(y.m.handled(a) >= *h, "HandledMonotonic");
    }
    if x.m.s.handled != y.m.s.handled {
        assert!(x.commits.0.len() != y.commits.0.len() || x.pendings != y.pendings, "HandledByRun");
    }
    if x.pendings != y.pendings {
        assert_eq!(x.m.s.k, y.m.s.k, "PendingPreservesState");
    }
    let labels_changed = x.m.s.k.labels != y.m.s.k.labels;
    assert!(!labels_changed || x.m.log != y.m.log, "LabelsByCommit");
}

// ---------------------------------------------------------------------------------------------
// Exploration

fn initial(md: &M) -> Vec<World> {
    let c = &md.c;
    let mut links = vec![BTreeMap::new()];
    for e in &md.inst.effects {
        links = links
            .into_iter()
            .flat_map(|l: BTreeMap<String, String>| {
                c.versions.iter().map(move |v| {
                    let mut l = l.clone();
                    l.insert(e.to_string(), v.to_string());
                    l
                })
            })
            .collect();
    }
    let effects: BTreeMap<String, EffectInfo> =
        md.inst.effects.iter().map(|e| (e.to_string(), EffectInfo { policy: c.policy(e), reconcilable: c.reconcilable(e) })).collect();
    links
        .into_iter()
        .map(|link| World {
            m: Hist {
                s: MemState::new(
                    Mem::start(&md.inst.defs, "r", &md.inst.root_def, md.inst.ctxs[0].clone()).unwrap(),
                    RunConfig { link, effects: effects.clone(), observe_unknown: c.observe_unknown },
                ),
                log: BTreeMap::new(),
            },
            mail: BTreeSet::new(),
            stops: BTreeMap::new(),
            nsig: 0,
            up: true,
            aw: Set::new(),
            rep: Set::new(),
            ew: Set::new(),
            erep: Set::new(),
            exec: Set::new(),
            receipts: BTreeSet::new(),
            commits: Set::new(),
            launched: BTreeSet::new(),
            reported: BTreeSet::new(),
            faults: 0,
            pendings: BTreeSet::new(),
        })
        .collect()
}

fn explore(c: Cfg) -> usize {
    let md = M { inst: instances::instance(c.instance, c.join_op), c };
    let mut seen: HashSet<u128> = HashSet::new();
    let mut stack: Vec<(World, Vec<World>)> = vec![];
    for w in initial(&md) {
        if seen.insert(instances::fingerprint(&w)) {
            check(&md, &w).unwrap_or_else(|e| panic!("{}: {e} in {w:?}", md.c.name));
            let succ = next(&md, &w);
            stack.push((w, succ));
        }
        while let Some((x, succ)) = stack.last_mut() {
            let Some(y) = succ.pop() else {
                stack.pop();
                continue;
            };
            check_step(x, &y);
            if seen.insert(instances::fingerprint(&y)) {
                check(&md, &y).unwrap_or_else(|e| panic!("{}: {e} in {y:?}", md.c.name));
                let succ = next(&md, &y);
                stack.push((y, succ));
            }
        }
    }
    seen.len()
}

fn conforms(c: Cfg) {
    let name = c.name;
    assert_eq!(explore(c), instances::expected(name), "{name}: distinct states, Rust vs TLC");
}

#[allow(dead_code)]
fn _unused(_: Transition) {}

// ---------------------------------------------------------------------------------------------
// The engine models of formal/tools/models.py. The larger ones take minutes and run with --ignored.

const LONG: &str = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored";

#[test]
fn engine_a() {
    conforms(two(Cfg { versions: vec!["v1", "v2"], ..cfg("A", "A", 3) }));
}
#[test]
fn engine_e() {
    conforms(Cfg { faults: vec!["worker", "report"], max_faults: 1, ..cfg("E", "E", 3) });
}
#[test]
fn engine_l() {
    conforms(cfg("L", "L", 5));
}
#[test]
fn engine_m() {
    conforms(Cfg { signals: vec![Sig::Kill], max_signals: 1, ..cfg("M", "M", 3) });
}
#[test]
fn engine_p() {
    conforms(Cfg { signals: vec![Sig::Usr], max_signals: 2, ..cfg("P", "P", 4) });
}
#[test]
fn engine_pf() {
    conforms(Cfg { signals: vec![Sig::Usr], max_signals: 1, faults: vec!["worker", "lease"], max_faults: 1, ..cfg("Pf", "P", 3) });
}
#[test]
fn engine_c1v() {
    conforms(two(Cfg { faults: vec!["effect", "report"], max_faults: 1, ..cfg("C1v", "C", 3) }));
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_c1n() {
    let _ = LONG;
    conforms(Cfg { reconcile_b: false, faults: vec!["effect", "report", "dup"], max_faults: 2, ..cfg("C1n", "C", 3) });
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_j_any() {
    conforms(Cfg { join_op: RuleOp::Any, ..cfg("J-any", "J", 4) });
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_j_first() {
    conforms(Cfg { join_op: RuleOp::First, ..cfg("J-first", "J", 4) });
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_j_quorum() {
    conforms(Cfg { join_op: RuleOp::Quorum(2), ..cfg("J-quorum", "J", 4) });
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_b() {
    conforms(cfg("B", "B", 3));
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_c1t() {
    conforms(Cfg { signals: vec![Sig::Term], max_signals: 1, faults: vec!["effect", "report", "dup"], max_faults: 2, ..cfg("C1t", "C", 3) });
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-engine-core --test exec_conformance -- --ignored"]
fn engine_d() {
    conforms(Cfg { signals: vec![Sig::Term, Sig::Kill, Sig::Usr], max_signals: 2, ..cfg("D", "D", 3) });
}
