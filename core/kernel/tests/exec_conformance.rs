//! Conformance of the Rust kernel (`exec`) with the TLA+ kernel (`formal/specs/Kernel.tla`).
//!
//! For each instance graph of `formal/models/Instances.tla`, explore every state the Rust kernel can
//! reach, enumerating the same events as the specification's `KNext` (every allowed transition shape
//! with every count, argument, context, consumed-message set and view; every resolution; every signal
//! within the budget). In every state the kernel guarantees must hold, and on every step the action
//! properties; the number of distinct states must equal TLC's for the matching `kernel-*` model.
//! Equal counts with every property holding is evidence (not proof) that the code and the
//! specification admit the same behaviours at these sizes.

use entelia_kernel::exec::*;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashSet};

#[path = "support/instances.rs"]
mod instances;
use instances::Instance;

struct Model {
    inst: Instance,
    args: Vec<Value>,
    vals: Vec<Value>,
    signals: Vec<Sig>,
    max_signals: u32,
    max_step: u32,
}

/// The kernel state plus the specification's history (log, mail, stops) and the signal count.
#[derive(Clone, Debug, PartialEq)]
struct S {
    m: Mem,
    log: BTreeMap<(String, u32), Committed>,
    mail: BTreeSet<MsgId>,
    stops: BTreeMap<String, u32>,
    nsig: u32,
}

fn events(md: &Model, s: &S) -> Vec<Event> {
    let mut out = vec![];
    for (a, ag) in &s.m.agents {
        if ag.life == Life::Active && ag.step < md.max_step {
            let inbox: Vec<MsgId> = s.m.inbox(a).into_keys().collect();
            let views = instances::views(&s.m, a);
            for sh in &md.inst.shapes[&ag.st] {
                for t in instances::transitions(sh, &md.inst.ctxs, &md.args) {
                    for consume in instances::subsets(&inbox) {
                        for m in &views {
                            let mut t = t.clone();
                            t.consume = consume.clone();
                            out.push(Event::Transition { agent: a.clone(), transition: t, view: *m });
                        }
                    }
                }
            }
            out.push(Event::Fault { agent: a.clone() });
        }
        out.push(Event::ApplySignal { agent: a.clone() });
        out.push(Event::Terminate { agent: a.clone() });
        if s.nsig < md.max_signals && ag.life != Life::Absent {
            for g in &md.signals {
                let msg = (*g == Sig::Usr).then(|| MsgId { agent: a.clone(), n: s.nsig as u64 });
                out.push(Event::Deliver { agent: a.clone(), sig: *g, msg, body: None });
            }
        }
    }
    for (p, r) in &s.m.proms {
        if r.obs != Obs::Pending {
            continue;
        }
        match r.kind {
            Kind::Effect => {
                for v in &md.vals {
                    out.push(Event::Resolve { pid: p.clone(), obs: Obs::Ok, val: Some(v.clone()) });
                }
                out.push(Event::Resolve { pid: p.clone(), obs: Obs::Fail, val: None });
                out.push(Event::Resolve { pid: p.clone(), obs: Obs::Unknown, val: None });
            }
            Kind::Timer => out.push(Event::Resolve { pid: p.clone(), obs: Obs::Ok, val: None }),
            Kind::Child => {}
        }
    }
    out
}

fn step(md: &Model, s: &S, e: &Event) -> Option<S> {
    let d = reduce(&md.inst.defs, &md.inst, &s.m, e).ok()?;
    let mut n = s.clone();
    n.m.apply(&d);
    if let Some(c) = d.committed {
        n.log.insert((c.agent.clone(), c.step), c);
    }
    match e {
        Event::Deliver { msg, .. } => {
            n.nsig += 1;
            if let Some(m) = msg {
                n.mail.insert(m.clone());
            }
        }
        Event::ApplySignal { agent } => {
            if s.m.agents[agent].life == Life::Active && n.m.agents[agent].life == Life::Stopped {
                *n.stops.entry(agent.clone()).or_default() += 1;
            }
        }
        _ => {}
    }
    Some(n)
}

/// With ENTELIA_DUMP=<file>, write one canonical projection per state (to diff against TLC's dump).
fn dump(s: &S) {
    let Ok(path) = std::env::var("ENTELIA_DUMP") else { return };
    use std::io::Write;
    let agents: BTreeMap<&String, Value> = s.m.agents.iter().map(|(a, x)| (a, json!([format!("{:?}", x.life).to_lowercase(), x.st, x.step, format!("{:?}", x.how).to_lowercase(), x.seq]))).collect();
    let proms: BTreeMap<String, Value> = s.m.proms.iter().map(|(p, r)| (format!("{}/{}/{}", p.agent, p.step, p.n), json!([format!("{:?}", r.kind).to_lowercase(), format!("{:?}", r.obs).to_lowercase(), r.rs, r.joined, r.child]))).collect();
    let sigq: BTreeMap<&String, Vec<String>> = s.m.sigq.iter().filter(|(_, q)| !q.is_empty()).map(|(a, q)| (a, q.iter().map(|x| format!("{:?}", x.sig).to_uppercase()).collect())).collect();
    let inbox: BTreeMap<&String, Vec<u64>> = s.m.inbox.iter().filter(|(_, i)| !i.is_empty()).map(|(a, i)| (a, i.keys().map(|m| m.n).collect())).collect();
    let log: Vec<Value> = s.log.values().map(|c| json!([c.agent, c.step, c.from, c.action.kind(), c.view, c.joined.iter().map(|p| format!("{}/{}/{}", p.agent, p.step, p.n)).collect::<Vec<_>>(), c.consumed.iter().map(|m| m.n).collect::<Vec<_>>()])).collect();
    let line = json!({"agents": agents, "proms": proms, "sigq": sigq, "inbox": inbox, "log": log, "nsig": s.nsig}).to_string();
    let mut f = std::fs::OpenOptions::new().create(true).append(true).open(path).unwrap();
    writeln!(f, "{line}").unwrap();
}

fn explore(md: &Model) -> usize {
    let init = S {
        m: Mem::start(&md.inst.defs, "r", &md.inst.root_def, md.inst.ctxs[0].clone()).unwrap(),
        log: BTreeMap::new(),
        mail: BTreeSet::new(),
        stops: BTreeMap::new(),
        nsig: 0,
    };
    instances::check_kernel(&md.inst, &init.m, &init.log, &init.mail).unwrap();
    dump(&init);
    let mut seen: HashSet<u128> = HashSet::from([instances::fingerprint(&init)]);
    let evs = events(md, &init);
    let mut stack: Vec<(S, Vec<Event>)> = vec![(init, evs)];
    while let Some((x, evs)) = stack.last_mut() {
        let Some(e) = evs.pop() else {
            stack.pop();
            continue;
        };
        if let Some(y) = step(md, x, &e) {
            instances::check_kernel_step(&x.m, &x.log, &y.m, &y.log);
            if seen.insert(instances::fingerprint(&y)) {
                instances::check_kernel(&md.inst, &y.m, &y.log, &y.mail).unwrap_or_else(|err| panic!("{err} after {e:?} in {y:?}"));
                dump(&y);
                let next = events(md, &y);
                stack.push((y, next));
            }
        }
    }
    seen.len()
}

fn model(name: &str, op: RuleOp, max_step: u32, signals: Vec<Sig>, max_signals: u32) -> Model {
    Model { inst: instances::instance(name, op), args: vec![json!("a1")], vals: vec![json!("v1")], signals, max_signals, max_step }
}

fn conforms(file: &str, md: Model) {
    assert_eq!(explore(&md), instances::expected(file), "{file}: distinct states, Rust vs TLC");
}

#[test]
fn kernel_a() {
    conforms("kernel-A", model("A", RuleOp::All, 3, vec![], 0));
}
#[test]
fn kernel_e() {
    conforms("kernel-E", model("E", RuleOp::All, 3, vec![], 0));
}
#[test]
fn kernel_j() {
    conforms("kernel-J", model("J", RuleOp::Quorum(2), 4, vec![], 0));
}
#[test]
fn kernel_l() {
    conforms("kernel-L", model("L", RuleOp::All, 5, vec![], 0));
}
#[test]
fn kernel_p() {
    conforms("kernel-P", model("P", RuleOp::All, 3, vec![Sig::Usr], 2));
}
#[test]
fn kernel_m() {
    conforms("kernel-M", model("M", RuleOp::All, 3, vec![Sig::Kill], 1));
}
#[test]
#[ignore = "long (minutes): cargo test -p entelia-kernel --test exec_conformance -- --ignored"]
fn kernel_d() {
    conforms("kernel-D", model("D", RuleOp::All, 3, vec![Sig::Stop, Sig::Cont, Sig::Term, Sig::Kill, Sig::Usr], 2));
}
