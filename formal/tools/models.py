"""Write models/*.cfg: every TLC run, defined in one table.

    python3 tools/models.py

Kernel runs check the kernel alone (KMC); engine runs check the engine and its properties (MC);
live runs check liveness under the fairness assumptions of Properties.tla (MC, LiveSpec)."""

from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "models"

GRAPH = """    Agents <- MCAgents
    Roots <- MCRoots
    States <- MCStates
    StartOf <- MCStartOf
    To <- MCTo
    Uses <- MCUses
    Trans <- MCTrans
    Labels <- MCLabels
    Ctxs <- MCCtxs
    Effects <- MCEffects
    PolicyOf <- MCPolicyOf
    Reconcilable <- MCReconcilable
    ChildFor <- MCChildFor"""
ENGINE_GRAPH = """    Bad <- MCBad
    MustAct <- MCMustAct"""

KERNEL_INV = ("KTypeOK ValidTransition OneAction PromiseProvenance LabelIntegrity JoinSound JoinedByLog "
              "JoinOnResolved JoinRule ChildOwnership EndedOwnsNothingOpen TimersEndWithAgent ChildResult "
              "ChildPerSpawn UniqueOkOrder MessageIntegrity")
KERNEL_ACT = "ContextAtomicity ResolutionFinality NoDuplicateJoin JoinAtomicity SeqMonotonic TerminalIsolation LabelsByCommit"
ENGINE_INV = ("TypeOK ValidTransition OneAction PromiseProvenance LabelIntegrity JoinSound JoinedByLog JoinOnResolved "
              "JoinRule ChildOwnership EndedOwnsNothingOpen TimersEndWithAgent ChildResult ChildPerSpawn UniqueOkOrder "
              "MessageIntegrity SingleAttempt LeaseFencing CommitUsesFrozenSnapshot CommitBeforeLaunch NoLostIntent "
              "ResultIntegrity ResultIdentity ArgumentStability SnapshotStability FaultKeepsSnapshot ReconcileTruth "
              "ReconcileOnlyIfSupported AtMostOnce NoAutoRerun LateResultRecorded NoForgottenInvocation UnknownSemantics "
              "ReceiptConsistency BindingStability JournalWithinPidSpace RunAfterEvent NoSpuriousRun ConsumeOnlySeen "
              "ViewIsSnapshot")
ENGINE_ACT = ("Refines ContextAtomicity ResolutionFinality NoDuplicateJoin JoinAtomicity SeqMonotonic TerminalIsolation "
              "LabelsByCommit SnapshotFixed UnknownTraceable LinkPinned HandledMonotonic HandledByRun PendingPreservesState")
LIVE = "NoLostWake IntentDispatched EffectSettles TerminationCompletes RootEnds JournalResolves"
ALL_FAULTS = '{"lease","worker","engine","effect","report","dup"}'
TWO = dict(Args='{"a1","a2"}', Vals='{"v1","v2"}')
CN = dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', MaxStep=3)

# name: (kind, what it covers, constants)
RUNS = {
    "kernel-A": ("kernel", "one agent, one effect", dict(Instance="A", MaxStep=3)),
    "kernel-E": ("kernel", "an emit of 0..2 items", dict(Instance="E", MaxStep=3)),
    "kernel-J": ("kernel", "Quorum join over three effects bounded by a timer", dict(Instance="J", JoinOp='"quorum"', MaxStep=4)),
    "kernel-L": ("kernel", "a loop that spawns twice; a child that fails; a third spawn refused", dict(Instance="L", MaxStep=5)),
    "kernel-P": ("kernel", "messages read or consumed; join Any of the unjoined", dict(Instance="P", MaxStep=3, Signals='{"USR"}', MaxSignals=2)),
    "kernel-D": ("kernel", "parent and child, every signal kind",
                 dict(Instance="D", MaxStep=3, Signals='{"STOP","CONT","TERM","KILL","USR"}', MaxSignals=2)),
    "kernel-M": ("kernel", "mutual spawn, refused third level, KILL", dict(Instance="M", MaxStep=3, Signals='{"KILL"}', MaxSignals=1)),
    "A": ("engine", "one agent, one effect; two link versions, two argument and result values; invalid transitions refused",
          dict(Instance="A", MaxStep=3, Versions='{"v1","v2"}', **TWO)),
    "B": ("engine", "fan-out, quorum with deadline, loop, background work, cancel (honest worker)", dict(Instance="B", MaxStep=3, HonestJoins="TRUE")),
    "C1": ("engine", "idempotent + non-repeatable (reconcilable), every fault, up to 2 (honest worker)",
           dict(**CN, Faults=ALL_FAULTS, MaxFaults=2, HonestJoins="TRUE")),
    "C1v": ("engine", "C1 with two argument and result values; effect and report faults",
            dict(**CN, Faults='{"effect","report"}', MaxFaults=1, **TWO)),
    "C1n": ("engine", "C1 whose provider cannot reconcile: Unknown stays until an operator decides",
            dict(**CN, ReconcileB="FALSE", Faults='{"effect","report","dup"}', MaxFaults=2)),
    "C1f": ("engine", "C1 with handler faults resumed (CONT) or aborted (TERM) by an operator",
            dict(**CN, Signals='{"CONT","TERM"}', MaxSignals=2, Faults='{"handler","worker","report"}', MaxFaults=2)),
    "C2": ("engine", "read-only + deduplicated, every fault, up to 2",
           dict(Instance="C", PolicyA='"read_only"', PolicyB='"deduplicated"', MaxStep=3, Faults=ALL_FAULTS, MaxFaults=2)),
    "C1t": ("engine", "C1 ended by TERM while invoking or while finishing; effect, report, dup faults",
            dict(**CN, Signals='{"TERM"}', MaxSignals=1, Faults='{"effect","report","dup"}', MaxFaults=2)),
    "C1o": ("engine", "C1 with Unknown observed by the agent", dict(**CN, Faults=ALL_FAULTS, MaxFaults=2, ObserveUnknown="TRUE")),
    "E": ("engine", "an emit of 0..2 items; worker and report faults", dict(Instance="E", MaxStep=3, Faults='{"worker","report"}', MaxFaults=1)),
    "J-any": ("engine", "Any over three effects, a timer, the rest joined later", dict(Instance="J", JoinOp='"any"', MaxStep=4)),
    "J-first": ("engine", "First over three effects, a timer", dict(Instance="J", JoinOp='"first"', MaxStep=4)),
    "J-quorum": ("engine", "Quorum(2) over three effects, a timer", dict(Instance="J", JoinOp='"quorum"', MaxStep=4)),
    "L": ("engine", "a loop that spawns twice; a child that fails; a third spawn refused", dict(Instance="L", MaxStep=5)),
    "P": ("engine", "pending and activation: resolutions, a timer and messages racing runs; read vs consumed",
          dict(Instance="P", MaxStep=4, Signals='{"USR"}', MaxSignals=2)),
    "Pf": ("engine", "P with a lost worker or an expired lease", dict(Instance="P", MaxStep=3, Signals='{"USR"}', MaxSignals=1,
                                                                    Faults='{"worker","lease"}', MaxFaults=1)),
    "D": ("engine", "parent and child; TERM, KILL, messages", dict(Instance="D", MaxStep=3, Signals='{"TERM","KILL","USR"}', MaxSignals=2)),
    "Ds": ("engine", "parent and child; repeated STOP/CONT, messages", dict(Instance="D", MaxStep=3, Signals='{"STOP","CONT","USR"}', MaxSignals=3)),
    "D2": ("engine", "parent and child; TERM, messages; lease, engine, effect, dup faults",
           dict(Instance="D", MaxStep=3, Signals='{"TERM","USR"}', MaxSignals=2, Faults='{"lease","engine","effect","dup"}', MaxFaults=1)),
    "M": ("engine", "mutual spawn, KILL", dict(Instance="M", MaxStep=3, Signals='{"KILL"}', MaxSignals=1)),
    "live-A": ("live", "A", dict(Instance="A", MaxStep=3, Versions='{"v1"}')),
    "live-C1": ("live", "C1, reconciled by an operator", dict(**CN, Faults=ALL_FAULTS, MaxFaults=2)),
    "live-C1n": ("live", "C1 whose provider cannot reconcile; an operator decides",
                 dict(**CN, ReconcileB="FALSE", Faults='{"effect","report","dup"}', MaxFaults=2)),
    "live-C1o": ("live-noop", "C1 observing Unknown, nobody reconciles",
                 dict(**CN, Faults=ALL_FAULTS, MaxFaults=2, ObserveUnknown="TRUE", OperatorReconciles="FALSE")),
    "live-C1t": ("live-child", "C1 ended by TERM", dict(**CN, Signals='{"TERM"}', MaxSignals=1, Faults='{"effect","report","dup"}', MaxFaults=2)),
    "live-P": ("live-wake", "pending and activation: no lost wake", dict(Instance="P", MaxStep=3, Signals='{"USR"}', MaxSignals=1)),
    "live-Dterm": ("live-term", "parent-child termination: TERM from the parent and the outside, worker faults",
                   dict(Instance="T", MaxStep=5, Signals='{"TERM"}', MaxSignals=1, Faults='{"worker","effect"}', MaxFaults=1)),
}

DEFAULTS = dict(PolicyA='"idempotent"', PolicyB='"non_repeatable"', ReconcileB="TRUE", JoinOp='"all"', Args='{"a1"}',
                Vals='{"v1"}', MaxStep=2, Signals="{}", MaxSignals=0, Faults="{}", MaxFaults=0, Versions='{"v1"}',
                ObserveUnknown="FALSE", OperatorReconciles="TRUE", HonestJoins="FALSE", LiveBody="FALSE")


def cfg(name, kind, what, consts):
    c = {**DEFAULTS, **consts}
    live = kind.startswith("live")
    if live:
        c.update(HonestJoins="TRUE", LiveBody="TRUE")
    c["Instance"] = f'"{c["Instance"]}"'
    keys = ["Instance", "PolicyA", "PolicyB", "ReconcileB", "JoinOp", "Args", "Vals", "MaxStep", "Signals", "MaxSignals"]
    if kind != "kernel":
        keys += ["Faults", "MaxFaults", "Versions", "ObserveUnknown", "OperatorReconciles", "HonestJoins", "LiveBody"]
    lines = [f"\\* module: {'KMC' if kind == 'kernel' else 'MC'}", f"\\* {name}: {what}", "CONSTANTS"]
    lines += [f"    {k} = {c[k]}" for k in keys] + [GRAPH] + ([] if kind == "kernel" else [ENGINE_GRAPH])
    if kind == "kernel":
        lines += ["SPECIFICATION KSpec", f"INVARIANTS {KERNEL_INV}", f"PROPERTIES {KERNEL_ACT}"]
    elif kind == "engine":
        lines += ["SPECIFICATION Spec", f"INVARIANTS {ENGINE_INV}", f"PROPERTIES {ENGINE_ACT}"]
    else:
        props = {"live": LIVE, "live-noop": LIVE.replace(" JournalResolves", ""),
                 "live-child": LIVE.replace(" RootEnds", ""),
                 "live-wake": "NoLostWake RootEnds",
                 "live-term": "TerminationCompletes RootEnds"}[kind]
        lines += ["SPECIFICATION LiveSpec", "INVARIANTS SeqWithinBound", f"PROPERTIES {props}"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    (HERE / "extended").mkdir(exist_ok=True)
    for old in [*HERE.glob("*.cfg"), *HERE.glob("extended/*.cfg")]:
        old.unlink()
    for name, (kind, what, consts) in RUNS.items():
        (HERE / f"{name}.cfg").write_text(cfg(name, kind, what, consts))
    print(f"wrote {len(RUNS)} models to models/")
