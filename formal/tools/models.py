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
    Outcomes <- MCOutcomes
    Target <- MCTarget
    Acts <- MCActs
    JoinOf <- MCJoinOf
    Binds <- MCBinds
    Ctxs <- MCCtxs
    Effects <- MCEffects
    PolicyOf <- MCPolicyOf
    Reconcilable <- MCReconcilable
    ChildFor <- MCChildFor"""

KERNEL_INV = "KTypeOK ValidTransition PromiseProvenance ChildOwnership EndedOwnsNothingOpen MessageIntegrity"
KERNEL_ACT = "ContextOnlyByTransition ObservationFinal TerminalIsolation"
ENGINE_INV = ("TypeOK ValidTransition PromiseProvenance ChildOwnership EndedOwnsNothingOpen MessageIntegrity "
              "SingleAttempt LeaseFencing CommitUsesFrozenSnapshot CommitBeforeLaunch NoLostIntent "
              "ResultIntegrity ResultIdentity ArgumentStability SnapshotStability FaultKeepsSnapshot "
              "ReconcileTruth ReconcileOnlyIfSupported AtMostOnce NoAutoRerun LateResultRecorded "
              "NoForgottenInvocation UnknownSemantics ReceiptConsistency BindingStability JournalWithinPidSpace")
ENGINE_ACT = ("Refines ContextOnlyByTransition ObservationFinal TerminalIsolation JoinStability "
              "UnknownTraceable LinkPinned")
LIVE = "RunnableRuns IntentDispatched EffectSettles TerminationCompletes RootEnds JournalResolves"
ALL_FAULTS = '{"lease","worker","engine","effect","report","dup"}'
TWO = dict(Args='{"a1","a2"}', Vals='{"v1","v2"}')

# name: (kind, what it covers, constants)
RUNS = {
    "kernel-A": ("kernel", "one agent, one effect", dict(Instance="A", MaxStep=2, Signals="{}", MaxSignals=0)),
    "kernel-B": ("kernel", "fan-out, quorum with deadline, loop, cancel", dict(Instance="B", MaxStep=3, Signals="{}", MaxSignals=0)),
    "kernel-D": ("kernel", "parent and child, every signal kind, messages",
                 dict(Instance="D", MaxStep=3, Signals='{"STOP","CONT","TERM","KILL","USR"}', MaxSignals=3)),
    "kernel-M": ("kernel", "mutual spawn, KILL", dict(Instance="M", MaxStep=2, Signals='{"KILL"}', MaxSignals=1)),
    "A": ("engine", "one agent, one effect; two link versions, two argument and result values",
          dict(Instance="A", MaxStep=2, Signals="{}", MaxSignals=0, Faults="{}", MaxFaults=0, Versions='{"v1","v2"}', **TWO)),
    "B": ("engine", "fan-out, quorum with deadline, loop, background work, cancel",
          dict(Instance="B", MaxStep=3, Signals="{}", MaxSignals=0, Faults="{}", MaxFaults=0)),
    "C1": ("engine", "idempotent + non-repeatable (reconcilable), every fault, up to 2; two argument and result values",
           dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Faults=ALL_FAULTS, MaxFaults=2, **TWO)),
    "C1n": ("engine", "C1 whose provider cannot reconcile: Unknown stays until an operator decides",
            dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', ReconcileB="FALSE",
                 Faults='{"effect","report","dup"}', MaxFaults=2)),
    "C1f": ("engine", "C1 with handler faults resumed (CONT) or aborted (TERM) by an operator",
            dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Signals='{"CONT","TERM"}',
                 MaxSignals=2, Faults='{"handler","worker","report"}', MaxFaults=2)),
    "C2": ("engine", "read-only + deduplicated, every fault, up to 2",
           dict(Instance="C", PolicyA='"read_only"', PolicyB='"deduplicated"', Faults=ALL_FAULTS, MaxFaults=2)),
    "C1t": ("engine", "C1 ended by TERM while invoking or while finishing; effect, report, dup faults",
            dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Signals='{"TERM"}',
                 MaxSignals=1, Faults='{"effect","report","dup"}', MaxFaults=2)),
    "C1o": ("engine", "C1 with Unknown observed by the agent",
            dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Faults=ALL_FAULTS,
                 MaxFaults=2, ObserveUnknown="TRUE")),
    "D": ("engine", "parent and child; TERM, KILL, messages",
          dict(Instance="D", MaxStep=3, Signals='{"TERM","KILL","USR"}', MaxSignals=2)),
    "Ds": ("engine", "parent and child; repeated STOP/CONT, messages",
           dict(Instance="D", MaxStep=3, Signals='{"STOP","CONT","USR"}', MaxSignals=4)),
    "D2": ("engine", "parent and child; TERM, messages; lease, engine, effect, dup faults",
           dict(Instance="D", MaxStep=3, Signals='{"TERM","USR"}', MaxSignals=2,
                Faults='{"lease","engine","effect","dup"}', MaxFaults=1)),
    "M": ("engine", "mutual spawn, KILL", dict(Instance="M", MaxStep=2, Signals='{"KILL"}', MaxSignals=1)),
    "live-A": ("live", "A", dict(Instance="A", MaxStep=2, Versions='{"v1"}')),
    "live-C1": ("live", "C1, reconciled by an operator",
                dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Faults=ALL_FAULTS, MaxFaults=2)),
    "live-C1n": ("live", "C1 whose provider cannot reconcile; an operator decides",
                 dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', ReconcileB="FALSE",
                      Faults='{"effect","report","dup"}', MaxFaults=2)),
    "live-C1o": ("live-noop", "C1 observing Unknown, nobody reconciles",
                 dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Faults=ALL_FAULTS,
                      MaxFaults=2, ObserveUnknown="TRUE", OperatorReconciles="FALSE")),
    "live-C1t": ("live-child", "C1 ended by TERM",
                 dict(Instance="C", PolicyA='"idempotent"', PolicyB='"non_repeatable"', Signals='{"TERM"}',
                      MaxSignals=1, Faults='{"effect","report","dup"}', MaxFaults=2)),
    "live-D": ("live-child", "D with TERM, messages, one lease or effect fault",
               dict(Instance="D", MaxStep=3, Signals='{"TERM","USR"}', MaxSignals=2, Faults='{"lease","effect"}',
                    MaxFaults=1)),
}

DEFAULTS = dict(PolicyA='"idempotent"', PolicyB='"non_repeatable"', ReconcileB="TRUE", Args='{"a1"}', Vals='{"v1"}',
                MaxStep=2, Signals="{}", MaxSignals=0,
                Faults="{}", MaxFaults=0, Versions='{"v1"}', ObserveUnknown="FALSE", OperatorReconciles="TRUE")


def cfg(name, kind, what, consts):
    c = {**DEFAULTS, **consts}
    c["Instance"] = f'"{c["Instance"]}"'
    keys = ["Instance", "PolicyA", "PolicyB", "ReconcileB", "Args", "Vals", "MaxStep", "Signals", "MaxSignals"]
    if kind != "kernel":
        keys += ["Faults", "MaxFaults", "Versions", "ObserveUnknown", "OperatorReconciles"]
    lines = [f"\\* module: {'KMC' if kind == 'kernel' else 'MC'}", f"\\* {name}: {what}", "CONSTANTS"]
    lines += [f"    {k} = {c[k]}" for k in keys] + [GRAPH]
    if kind == "kernel":
        lines += ["SPECIFICATION KSpec", f"INVARIANTS {KERNEL_INV}", f"PROPERTIES {KERNEL_ACT}"]
    elif kind == "engine":
        lines += ["SPECIFICATION Spec", f"INVARIANTS {ENGINE_INV}", f"PROPERTIES {ENGINE_ACT}"]
    else:
        props = LIVE if kind == "live" else (LIVE.replace(" JournalResolves", "") if kind == "live-noop"
                                             else LIVE.replace(" RootEnds", ""))
        lines += ["SPECIFICATION LiveSpec", f"PROPERTIES {props}"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    for old in HERE.glob("*.cfg"):
        old.unlink()
    for name, (kind, what, consts) in RUNS.items():
        (HERE / f"{name}.cfg").write_text(cfg(name, kind, what, consts))
    print(f"wrote {len(RUNS)} models to models/")
