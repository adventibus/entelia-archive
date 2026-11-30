//! The engine logic (`formal/specs/Engine.tla`): how the kernel's executions stay correct with
//! workers, leases, activation, an invocation journal and failures.
//!
//! Every function here is one engine action of the specification and, in the engine, one store
//! transaction: it reads and writes a [`State`] (the kernel state K plus the engine records D) and
//! either applies entirely or refuses and changes nothing. K changes only through
//! `entelia_kernel::exec::reduce`, so every engine step is a kernel step or leaves K unchanged (the
//! refinement the specification checks).
//!
//! Activation: an agent runs when it has an event it has not handled (`seq > handled`). A run ends in
//! a commit (the kernel transition), pending (no change to K), or a fault; a commit or pending sets
//! `handled` to the run's snapshot number in the same transaction that releases the lease.
//!
//! What the specification models as the world (worker tasks, reports in flight, executions) and as
//! history (receipts sent, launches, faults) is not here: workers and providers are outside the engine.
//! Functions take what a worker or a provider sends and return what the engine hands out.
//! [`MemState`] is the in-memory state (tests and conformance); the store implements [`State`] too.

use entelia_kernel::exec::{self as k, Defs, Delta, Env, Event, KView, Kind, Life, Mem, MsgId, Obs, Pid, Sig, Transition};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

/// Invocation policies.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Policy {
    ReadOnly,
    Idempotent,
    Deduplicated,
    NonRepeatable,
}

/// What the engine knows about an effect symbol.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct EffectInfo {
    pub policy: Policy,
    /// The provider can tell whether a key was applied and fence it.
    pub reconcilable: bool,
}

/// What is fixed when a run starts and never changes after.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct RunConfig {
    /// Effect symbol -> the version pinned at run start.
    pub link: BTreeMap<String, String>,
    pub effects: BTreeMap<String, EffectInfo>,
    /// A lost non-repeatable invocation settles its promise as unknown (else it stays pending).
    pub observe_unknown: bool,
}

/// The journal status of an invocation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InvSt {
    Queued,
    Running,
    Retry,
    Unknown,
    CancelReq,
    Cancelled,
    DoneOk,
    DoneFail,
    AfterCancel,
    Absent,
    Decided,
}

impl InvSt {
    /// A report of the current epoch is journaled in these (the specification's LiveInv).
    pub fn live(self) -> bool {
        matches!(self, InvSt::Running | InvSt::Retry | InvSt::Unknown | InvSt::CancelReq | InvSt::Cancelled | InvSt::Decided)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Res {
    Ok,
    Fail,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Source {
    Report,
    Reconcile,
}

/// The journal record of one effect invocation.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Inv {
    pub st: InvSt,
    pub ep: u32,
    pub r: Option<Res>,
    pub val: Option<Value>,
    pub src: Option<Source>,
    /// An operator's decision on an Unknown the provider cannot reconcile.
    pub dec: Option<Res>,
}

/// One promise as a snapshot froze it.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct SnapObs {
    pub st: Obs,
    pub val: Option<Value>,
    pub rs: u64,
    pub joined: Option<u32>,
}

/// What a run's handler sees: the event number it was frozen at, every promise in the agent's
/// labels, the inbox. Identical on every retry of the run.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Snapshot {
    pub seq: u64,
    pub obs: BTreeMap<Pid, SnapObs>,
    pub msgs: BTreeMap<MsgId, Option<Value>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
pub struct Lease {
    pub ep: u32,
    pub held: bool,
}

/// The answer a worker gets for a run.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Receipt {
    Committed,
    Pending,
    Faulted,
    Invalid,
    Rejected,
}

/// The engine records D, with the kernel's K through [`KView`].
pub trait State: KView {
    fn config(&self) -> &RunConfig;
    fn handled(&self, a: &str) -> u64;
    fn lease(&self, a: &str) -> Lease;
    fn snap(&self, a: &str) -> Option<Snapshot>;
    fn inv(&self, p: &Pid) -> Option<Inv>;
    fn invocations(&self) -> Vec<Pid>;
    /// The stored answer for (agent, step, epoch), if that run ended.
    fn receipt(&self, a: &str, k: u32, ep: u32) -> Option<Receipt>;

    fn apply_kernel(&mut self, d: &Delta);
    fn set_handled(&mut self, a: &str, n: u64);
    fn set_lease(&mut self, a: &str, l: Lease);
    fn set_snap(&mut self, a: &str, s: Option<Snapshot>);
    fn set_inv(&mut self, p: &Pid, i: Inv);
    fn set_receipt(&mut self, a: &str, k: u32, ep: u32, r: Receipt);
}

/// A run handed to an agent worker.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Task {
    pub agent: String,
    pub ep: u32,
    pub step: u32,
    pub state: String,
    pub snap: Snapshot,
}

/// How a run ended, as its worker reports it.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Outcome {
    Transition { transition: Transition },
    Pending,
    /// The handler raised.
    Fault { message: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Report {
    pub agent: String,
    pub ep: u32,
    pub step: u32,
    pub outcome: Outcome,
}

/// An invocation handed to an effect worker.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct EffectTask {
    pub pid: Pid,
    pub ep: u32,
    pub effect: String,
    pub version: String,
    pub args: Value,
}

/// What an effect worker reports.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct EffectReport {
    pub pid: Pid,
    pub ep: u32,
    pub r: Res,
    pub val: Option<Value>,
}

/// A provider's answer to a reconcile query.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ProviderAnswer {
    /// The key was applied; this is that execution's result.
    Applied { r: Res, val: Option<Value> },
    /// The key was never applied, and the provider now refuses it (fenced).
    AbsentFenced,
}

/// Why an engine action does not apply.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused(pub String);

impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl From<k::Refused> for Refused {
    fn from(e: k::Refused) -> Self {
        Refused(e.0)
    }
}

fn need(cond: bool, why: impl Into<String>) -> Result<(), Refused> {
    if cond {
        Ok(())
    } else {
        Err(Refused(why.into()))
    }
}

fn agent(st: &impl State, a: &str) -> Result<k::Agent, Refused> {
    st.agent(a).ok_or_else(|| Refused(format!("no agent {a}")))
}

fn promise(st: &impl State, p: &Pid) -> Result<k::Promise, Refused> {
    st.promise(p).ok_or_else(|| Refused(format!("no promise {p}")))
}

fn info<'a>(st: &'a impl State, p: &Pid) -> Result<&'a EffectInfo, Refused> {
    let e = promise(st, p)?.effect.ok_or_else(|| Refused(format!("{p} is not an effect invocation")))?;
    st.config().effects.get(&e).ok_or_else(|| Refused(format!("effect {e} not linked")))
}

/// Apply a kernel delta and the journal changes it implies: new effect invocations are queued; an
/// invocation whose promise this step cancelled is withdrawn (queued, retry) or asked to stop
/// (running); an Unknown or finished record is kept (cancellation never erases a record).
fn apply(st: &mut impl State, d: &Delta) {
    let mut changes = vec![];
    for (p, r) in &d.promises {
        match st.promise(p) {
            None if r.kind == Kind::Effect => {
                changes.push((p.clone(), Inv { st: InvSt::Queued, ep: 0, r: None, val: None, src: None, dec: None }));
            }
            Some(b) if b.obs == Obs::Pending && r.obs == Obs::Cancelled => {
                if let Some(mut inv) = st.inv(p) {
                    inv.st = match inv.st {
                        InvSt::Queued | InvSt::Retry => InvSt::Cancelled,
                        InvSt::Running => InvSt::CancelReq,
                        s => s,
                    };
                    changes.push((p.clone(), inv));
                }
            }
            _ => {}
        }
    }
    st.apply_kernel(d);
    for (p, i) in changes {
        st.set_inv(&p, i);
    }
}

/// A lease is lost when its agent leaves active; a terminating or ended agent's snapshot goes.
fn after_life_change(st: &mut impl State, d: &Delta) {
    for (a, x) in &d.agents {
        if x.life != Life::Active {
            let mut l = st.lease(a);
            if l.held {
                l.held = false;
                st.set_lease(a, l);
            }
        }
        if (x.life == Life::Terminating || x.life.ended()) && st.snap(a).is_some() {
            st.set_snap(a, None);
        }
    }
}

// ---------------------------------------------------------------------------------------------
// One agent run

/// The promises a run of `a` sees: every one in its labels.
pub fn labelled(st: &impl State, a: &str) -> BTreeSet<Pid> {
    st.owned(a).into_iter().filter(|p| st.promise(p).is_some_and(|r| st.label(a, &r.label).contains(p))).collect()
}

/// Activation: an active agent with an unhandled event gets a run; freeze what its handler sees.
pub fn freeze(st: &mut impl State, a: &str) -> Result<Snapshot, Refused> {
    let x = agent(st, a)?;
    need(x.life == Life::Active && st.snap(a).is_none(), "not runnable")?;
    need(x.seq > st.handled(a), "no unhandled event")?;
    let mut obs = BTreeMap::new();
    for p in labelled(st, a) {
        let r = promise(st, &p)?;
        obs.insert(p, SnapObs { st: r.obs, val: r.val, rs: r.rs, joined: r.joined });
    }
    let s = Snapshot { seq: x.seq, obs, msgs: st.inbox(a) };
    st.set_snap(a, Some(s.clone()));
    Ok(s)
}

/// Hand the run to a worker under a new epoch; a retry reuses the frozen snapshot.
pub fn acquire_lease(st: &mut impl State, a: &str) -> Result<Task, Refused> {
    let x = agent(st, a)?;
    need(x.life == Life::Active && !st.lease(a).held, "not leasable")?;
    let snap = st.snap(a).ok_or_else(|| Refused("no frozen snapshot".into()))?;
    let l = Lease { ep: st.lease(a).ep + 1, held: true };
    st.set_lease(a, l);
    Ok(Task { agent: a.into(), ep: l.ep, step: x.step, state: x.st, snap })
}

/// Whether a report is for the agent's current run (step, epoch, held lease, active).
pub fn current(st: &impl State, r: &Report) -> bool {
    st.agent(&r.agent)
        .is_some_and(|x| r.step == x.step && x.life == Life::Active && st.lease(&r.agent).held && r.ep == st.lease(&r.agent).ep)
}

/// What the engine checks before it commits: the transition is within its state's declaration, a
/// join's condition holds on the snapshot's view, and it consumes only messages the run saw.
pub fn valid(defs: &impl Defs, st: &impl State, a: &str, t: &Transition, snap: &Snapshot) -> Result<(), Refused> {
    let x = agent(st, a)?;
    let def = defs.def(&x.def).ok_or_else(|| Refused(format!("no definition {}", x.def)))?;
    k::within(def, &x.st, t)?;
    if let k::Action::Join { cond } = &t.action {
        let (holds, _, _) = k::evaluate(st, a, cond, k::norm(st, a, snap.seq));
        need(holds, "the join's condition does not hold on the run's snapshot")?;
    }
    need(t.consume.iter().all(|m| snap.msgs.contains_key(m)), "consumes a message the run did not see")?;
    // every selection names promises the agent owns and can see; a wrong id is refused, never ignored
    let sels: Vec<&k::Selection> = match &t.action {
        k::Action::Join { cond } => cond.rules.iter().map(|r| &r.sel).collect(),
        k::Action::Cancel { sel } | k::Action::Signal { sel, .. } | k::Action::Drop { sel } => vec![sel],
        _ => vec![],
    };
    for s in sels {
        k::check_selection(st, a, s)?;
    }
    Ok(())
}

/// A worker's report. For the current run: a valid transition commits (the kernel transition with
/// the snapshot's view, the journal records, the receipt and `handled`, in one transaction); pending
/// sets `handled` and releases the lease; a fault or an invalid transition faults the agent (lease
/// released, snapshot kept). For anything else the answer is the stored receipt of that run, or
/// rejected; a stale report changes nothing.
pub fn report(defs: &impl Defs, env: &impl Env, st: &mut impl State, r: &Report) -> Result<Receipt, Refused> {
    if !current(st, r) {
        return Ok(st.receipt(&r.agent, r.step, r.ep).unwrap_or(Receipt::Rejected));
    }
    let a = r.agent.as_str();
    let snap = st.snap(a).ok_or_else(|| Refused("no frozen snapshot".into()))?;
    let receipt = match &r.outcome {
        Outcome::Transition { transition } => match valid(defs, st, a, transition, &snap) {
            Ok(()) => {
                let view = k::norm(st, a, snap.seq);
                let d = k::reduce(defs, env, st, &Event::Transition { agent: a.into(), transition: transition.clone(), view })?;
                apply(st, &d);
                st.set_snap(a, None);
                st.set_handled(a, snap.seq);
                Receipt::Committed
            }
            Err(_) => {
                let d = k::reduce(defs, env, st, &Event::Fault { agent: a.into() })?;
                apply(st, &d);
                Receipt::Invalid
            }
        },
        Outcome::Pending => {
            st.set_snap(a, None);
            st.set_handled(a, snap.seq);
            Receipt::Pending
        }
        Outcome::Fault { .. } => {
            let d = k::reduce(defs, env, st, &Event::Fault { agent: a.into() })?;
            apply(st, &d);
            Receipt::Faulted
        }
    };
    let mut l = st.lease(a);
    l.held = false;
    st.set_lease(a, l);
    st.set_receipt(a, r.step, r.ep, receipt);
    Ok(receipt)
}

/// The run's lease times out after its attempt is really gone (the scheduler decides that).
pub fn timeout_lease(st: &mut impl State, a: &str) -> Result<(), Refused> {
    let mut l = st.lease(a);
    need(l.held, "no lease held")?;
    l.held = false;
    st.set_lease(a, l);
    Ok(())
}

// ---------------------------------------------------------------------------------------------
// Effects

fn hand_out(st: &mut impl State, p: &Pid, inv: Inv) -> Result<EffectTask, Refused> {
    let r = promise(st, p)?;
    let effect = r.effect.ok_or_else(|| Refused("not an effect".into()))?;
    let version = st.config().link.get(&effect).ok_or_else(|| Refused(format!("effect {effect} not linked")))?.clone();
    let args = r.args.ok_or_else(|| Refused("no arguments".into()))?;
    let next = Inv { st: InvSt::Running, ep: inv.ep + 1, ..inv };
    st.set_inv(p, next.clone());
    Ok(EffectTask { pid: p.clone(), ep: next.ep, effect, version, args })
}

/// Hand a committed, queued invocation to an effect worker under a new epoch, at the pinned version,
/// with the committed arguments. Only committed intents launch.
pub fn dispatch(st: &mut impl State, p: &Pid) -> Result<EffectTask, Refused> {
    let inv = st.inv(p).ok_or_else(|| Refused(format!("no invocation {p}")))?;
    let r = promise(st, p)?;
    need(inv.st == InvSt::Queued && r.obs == Obs::Pending, "not queued")?;
    need(!agent(st, &r.owner)?.life.ended(), "owner ended")?;
    hand_out(st, p, inv)
}

/// An effect worker's report. One of the current epoch is always journaled, also after the promise
/// was cancelled or its agent ended; it resolves the promise only while it is pending.
pub fn effect_report(defs: &impl Defs, env: &impl Env, st: &mut impl State, r: &EffectReport) -> Result<(), Refused> {
    let inv = st.inv(&r.pid).ok_or_else(|| Refused(format!("no invocation {}", r.pid)))?;
    if !(r.ep == inv.ep && inv.st.live()) {
        return Ok(()); // stale: dropped
    }
    if promise(st, &r.pid)?.obs == Obs::Pending {
        let obs = if r.r == Res::Ok { Obs::Ok } else { Obs::Fail };
        let d = k::reduce(defs, env, st, &Event::Resolve { pid: r.pid.clone(), obs, val: r.val.clone() })?;
        apply(st, &d);
    }
    let next = match (inv.st, r.r) {
        (InvSt::CancelReq | InvSt::Cancelled, _) => InvSt::AfterCancel,
        (_, Res::Ok) => InvSt::DoneOk,
        (_, Res::Fail) => InvSt::DoneFail,
    };
    st.set_inv(&r.pid, Inv { st: next, ep: inv.ep, r: Some(r.r), val: r.val.clone(), src: Some(Source::Report), dec: inv.dec });
    Ok(())
}

/// Give up on a lost invocation (its worker and report are gone, or the worker is declared lost).
/// Non-repeatable: Unknown (observed as unknown if the run observes Unknown). Repeatable: retry, or
/// cancelled if cancellation was requested.
pub fn give_up(defs: &impl Defs, env: &impl Env, st: &mut impl State, p: &Pid) -> Result<(), Refused> {
    let mut inv = st.inv(p).ok_or_else(|| Refused(format!("no invocation {p}")))?;
    need(matches!(inv.st, InvSt::Running | InvSt::CancelReq), "not running")?;
    let policy = info(st, p)?.policy;
    let nx = if policy == Policy::NonRepeatable {
        InvSt::Unknown
    } else if inv.st == InvSt::CancelReq {
        InvSt::Cancelled
    } else {
        InvSt::Retry
    };
    if st.config().observe_unknown && nx == InvSt::Unknown && promise(st, p)?.obs == Obs::Pending {
        let d = k::reduce(defs, env, st, &Event::Resolve { pid: p.clone(), obs: Obs::Unknown, val: None })?;
        apply(st, &d);
    }
    inv.st = nx;
    st.set_inv(p, inv);
    Ok(())
}

/// Retry a repeatable invocation the agent still waits on: a new epoch, the same arguments.
pub fn retry(st: &mut impl State, p: &Pid) -> Result<EffectTask, Refused> {
    let inv = st.inv(p).ok_or_else(|| Refused(format!("no invocation {p}")))?;
    need(inv.st == InvSt::Retry && promise(st, p)?.obs == Obs::Pending, "not retryable")?;
    hand_out(st, p, inv)
}

/// Reconcile an Unknown with a provider that supports it: the applied execution's result (which may
/// be a failure), or absent with the key fenced. The promise takes the answer only if still pending.
pub fn reconcile(defs: &impl Defs, env: &impl Env, st: &mut impl State, p: &Pid, answer: &ProviderAnswer) -> Result<(), Refused> {
    need(info(st, p)?.reconcilable, "the provider cannot reconcile")?;
    let inv = st.inv(p).ok_or_else(|| Refused(format!("no invocation {p}")))?;
    need(inv.st == InvSt::Unknown, "not unknown")?;
    let (next, r, val, obs) = match answer {
        ProviderAnswer::Applied { r: Res::Ok, val } => (InvSt::DoneOk, Some(Res::Ok), val.clone(), Obs::Ok),
        ProviderAnswer::Applied { r: Res::Fail, val } => (InvSt::DoneFail, Some(Res::Fail), val.clone(), Obs::Fail),
        ProviderAnswer::AbsentFenced => (InvSt::Absent, None, None, Obs::Fail),
    };
    if promise(st, p)?.obs == Obs::Pending {
        let v = if obs == Obs::Ok { val.clone() } else { None };
        let d = k::reduce(defs, env, st, &Event::Resolve { pid: p.clone(), obs, val: v })?;
        apply(st, &d);
    }
    st.set_inv(p, Inv { st: next, ep: inv.ep, r, val, src: Some(Source::Reconcile), dec: inv.dec });
    Ok(())
}

/// An operator decides an Unknown the provider cannot reconcile: recorded as a decision, never as a
/// fact; a result that arrives later is still journaled.
pub fn decide(defs: &impl Defs, env: &impl Env, st: &mut impl State, p: &Pid, r: Res, val: Option<Value>) -> Result<(), Refused> {
    need(!info(st, p)?.reconcilable, "the provider can reconcile")?;
    let mut inv = st.inv(p).ok_or_else(|| Refused(format!("no invocation {p}")))?;
    need(inv.st == InvSt::Unknown, "not unknown")?;
    need((r == Res::Ok) == val.is_some(), "a value comes only with ok")?;
    if promise(st, p)?.obs == Obs::Pending {
        let obs = if r == Res::Ok { Obs::Ok } else { Obs::Fail };
        let d = k::reduce(defs, env, st, &Event::Resolve { pid: p.clone(), obs, val })?;
        apply(st, &d);
    }
    inv.st = InvSt::Decided;
    inv.dec = Some(r);
    st.set_inv(p, inv);
    Ok(())
}

/// A timer fires (the scheduler calls this only once its deadline passed).
pub fn fire_timer(defs: &impl Defs, env: &impl Env, st: &mut impl State, p: &Pid) -> Result<(), Refused> {
    need(promise(st, p)?.kind == Kind::Timer, "not a timer")?;
    let d = k::reduce(defs, env, st, &Event::Resolve { pid: p.clone(), obs: Obs::Ok, val: None })?;
    apply(st, &d);
    Ok(())
}

// ---------------------------------------------------------------------------------------------
// Signals and termination

pub fn receive_signal(defs: &impl Defs, env: &impl Env, st: &mut impl State, a: &str, sig: Sig, msg: Option<MsgId>, body: Option<Value>) -> Result<(), Refused> {
    let d = k::reduce(defs, env, st, &Event::Deliver { agent: a.into(), sig, msg, body })?;
    apply(st, &d);
    Ok(())
}

pub fn apply_signal(defs: &impl Defs, env: &impl Env, st: &mut impl State, a: &str) -> Result<(), Refused> {
    let d = k::reduce(defs, env, st, &Event::ApplySignal { agent: a.into() })?;
    apply(st, &d);
    after_life_change(st, &d);
    Ok(())
}

pub fn finish(defs: &impl Defs, env: &impl Env, st: &mut impl State, a: &str) -> Result<(), Refused> {
    let d = k::reduce(defs, env, st, &Event::Terminate { agent: a.into() })?;
    apply(st, &d);
    Ok(())
}

/// The specification's CrashEngine: no lease is held after it. (The service refines it: a restart
/// keeps leases for one beat period so reconnecting workers keep them; formal/README.md §9.)
pub fn recover(st: &mut impl State, agents: &[String]) {
    for a in agents {
        let mut l = st.lease(a);
        if l.held {
            l.held = false;
            st.set_lease(a, l);
        }
    }
}

// ---------------------------------------------------------------------------------------------
// In-memory state

/// K and D in memory (tests, conformance, the reference the store is compared with).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct MemState {
    pub k: Mem,
    pub run: RunConfig,
    pub handled: BTreeMap<String, u64>,
    pub lease: BTreeMap<String, Lease>,
    pub snap: BTreeMap<String, Snapshot>,
    pub journal: BTreeMap<Pid, Inv>,
    #[serde(with = "entelia_kernel::exec::pairs")]
    pub receipts: BTreeMap<(String, u32, u32), Receipt>,
}

impl MemState {
    pub fn new(k: Mem, run: RunConfig) -> MemState {
        MemState { k, run, handled: BTreeMap::new(), lease: BTreeMap::new(), snap: BTreeMap::new(), journal: BTreeMap::new(), receipts: BTreeMap::new() }
    }
}

impl KView for MemState {
    fn agent(&self, a: &str) -> Option<k::Agent> {
        self.k.agent(a)
    }
    fn promise(&self, p: &Pid) -> Option<k::Promise> {
        self.k.promise(p)
    }
    fn owned(&self, a: &str) -> Vec<Pid> {
        self.k.owned(a)
    }
    fn label(&self, a: &str, l: &str) -> BTreeSet<Pid> {
        self.k.label(a, l)
    }
    fn inbox(&self, a: &str) -> BTreeMap<MsgId, Option<Value>> {
        self.k.inbox(a)
    }
    fn sigq(&self, a: &str) -> std::collections::VecDeque<k::Queued> {
        self.k.sigq(a)
    }
    fn children(&self, a: &str) -> Vec<String> {
        self.k.children(a)
    }
}

impl State for MemState {
    fn config(&self) -> &RunConfig {
        &self.run
    }
    fn handled(&self, a: &str) -> u64 {
        self.handled.get(a).copied().unwrap_or(0)
    }
    fn lease(&self, a: &str) -> Lease {
        self.lease.get(a).copied().unwrap_or_default()
    }
    fn snap(&self, a: &str) -> Option<Snapshot> {
        self.snap.get(a).cloned()
    }
    fn inv(&self, p: &Pid) -> Option<Inv> {
        self.journal.get(p).cloned()
    }
    fn invocations(&self) -> Vec<Pid> {
        self.journal.keys().cloned().collect()
    }
    fn receipt(&self, a: &str, k: u32, ep: u32) -> Option<Receipt> {
        self.receipts.get(&(a.to_string(), k, ep)).copied()
    }
    fn apply_kernel(&mut self, d: &Delta) {
        self.k.apply(d);
    }
    fn set_handled(&mut self, a: &str, n: u64) {
        self.handled.insert(a.into(), n);
    }
    fn set_lease(&mut self, a: &str, l: Lease) {
        self.lease.insert(a.into(), l);
    }
    fn set_snap(&mut self, a: &str, s: Option<Snapshot>) {
        match s {
            Some(s) => self.snap.insert(a.into(), s),
            None => self.snap.remove(a),
        };
    }
    fn set_inv(&mut self, p: &Pid, i: Inv) {
        self.journal.insert(p.clone(), i);
    }
    fn set_receipt(&mut self, a: &str, k: u32, ep: u32, r: Receipt) {
        self.receipts.insert((a.into(), k, ep), r);
    }
}
