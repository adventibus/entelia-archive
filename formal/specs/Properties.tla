---------------------------- MODULE Properties ----------------------------
(***************************************************************************)
(* What the engine guarantees, and the assumptions under which it does.    *)
(*                                                                         *)
(*   1. Refinement: every engine behaviour is a kernel behaviour.          *)
(*   2. Kernel guarantees (defined in Kernel.tla), checked on the engine.  *)
(*   3. Engine safety: commits, launches, results, the journal, receipts.  *)
(*   4. Liveness, under the fairness assumptions stated below.             *)
(*                                                                         *)
(* Safety holds with no fairness assumption.  Assumptions are named as     *)
(* such; everything else here is checked by TLC (models/).                 *)
(***************************************************************************)
EXTENDS Engine

CONSTANT OperatorReconciles  \* liveness assumption: Unknown invocations are eventually reconciled

----------------------------------------------------------------------------
(* 1. Refinement.  The engine changes K only through kernel actions, so    *)
(* every engine step is a kernel step or leaves K unchanged.               *)
Refines == KS!KSpec

(* 2. Kernel guarantees. *)
ValidTransition       == KS!ValidTransition
OneAction             == KS!OneAction
PromiseProvenance     == KS!PromiseProvenance
LabelIntegrity        == KS!LabelIntegrity
LabelsByCommit        == KS!LabelsByCommit
JoinSound             == KS!JoinSound
JoinedByLog           == KS!JoinedByLog
JoinOnResolved        == KS!JoinOnResolved
JoinRule              == KS!JoinRule
ChildOwnership        == KS!ChildOwnership
EndedOwnsNothingOpen  == KS!EndedOwnsNothingOpen
TimersEndWithAgent    == KS!TimersEndWithAgent
ChildResult           == KS!ChildResult
ChildPerSpawn         == KS!ChildPerSpawn
UniqueOkOrder         == KS!UniqueOkOrder
MessageIntegrity      == KS!MessageIntegrity
ContextAtomicity      == KS!ContextAtomicity
ResolutionFinality    == KS!ResolutionFinality
NoDuplicateJoin       == KS!NoDuplicateJoin
JoinAtomicity         == KS!JoinAtomicity
SeqMonotonic          == KS!SeqMonotonic
TerminalIsolation     == KS!TerminalIsolation

----------------------------------------------------------------------------
(* 3. Engine safety. *)

TypeOK ==
    /\ KS!KTypeOK
    /\ \A p \in DOMAIN journal : journal[p].st \in InvSt /\ prom[p].kind = "effect"
    /\ faults \in 0..MaxFaults
    /\ \A a \in Agents : handled[a] \in 0..seq[a]

(* Activation.  A run is frozen only for an unhandled event, and the run's *)
(* number is above the one handled before: no run without a new event.    *)
RunAfterEvent == \A a \in Agents : snap[a] # NOSNAP => snap[a].seq > handled[a]
NoSpuriousRun ==
    /\ \A x \in pendings : x.sq > x.hb
    /\ \A c \in commits : c.sn.seq > c.hb
HandledMonotonic == [][\A a \in Agents : handled'[a] >= handled[a]]_vars
(* handled moves only when a run ends in a commit or pending. *)
HandledByRun == [][handled' # handled => commits' # commits \/ pendings' # pendings]_vars
(* A pending run changes nothing in the kernel. *)
PendingPreservesState == [][pendings' # pendings => UNCHANGED kvars]_vars
(* A commit consumes only messages its run saw. *)
ConsumeOnlySeen == \A c \in commits : c.msgs \subseteq c.sn.msgs
(* A committed join was evaluated on the snapshot's view, not a later one. *)
ViewIsSnapshot ==
    \A x \in log : x.act.k = "join" =>
        \E c \in commits : c.a = x.a /\ c.k = x.k /\ x.m <= c.sn.seq
                          /\ \A p \in KS!Owned(x.a) : KS!IsSet(p) /\ prom[p].rs <= c.sn.seq => prom[p].rs <= x.m

(* At most one attempt per agent can still commit: a live task of the      *)
(* current lease, or a report the engine would accept.                     *)
SingleAttempt ==
    \A a \in Agents :
        Cardinality({w \in aw : w.a = a /\ w.ep = lease[a].ep /\ lease[a].held})
          + Cardinality({r \in rep : r.a = a /\ ~Stale(r)}) <= 1

(* Only the current lease holder's attempt commits. *)
LeaseFencing == \A c \in commits : c.held /\ c.ep = c.lep

(* The handler saw the snapshot frozen for its run. *)
CommitUsesFrozenSnapshot == \A c \in commits : c.sn = c.snap

(* A frozen snapshot is not recomputed within its run. *)
SnapshotFixed ==
    [][\A a \in Agents : snap[a] # NOSNAP /\ snap'[a] # NOSNAP => snap'[a] = snap[a]]_vars

(* Commit before launch, with provenance: every launched invocation is an *)
(* effect intent created by a transition already committed (in the log).  *)
CommitBeforeLaunch ==
    \A x \in launched : \E y \in log : x.p \in y.ids /\ prom[x.p].kind = "effect" /\ prom[x.p].e = x.e

(* Every committed transition's intents are in the store, effects with a *)
(* journal record.                                                         *)
NoLostIntent ==
    \A y \in log : \A p \in y.ids : p \in DOMAIN prom /\ (prom[p].kind = "effect" => p \in DOMAIN journal)

(* Results.  A journaled result is the result of a real execution of     *)
(* that very invocation: of the reported epoch for a report, of the        *)
(* applied execution for a reconcile, with the same value.  What the agent *)
(* observed of an effect agrees with the journal, or with an operator's    *)
(* recorded decision.                                                      *)
ResultIntegrity ==
    \A p \in DOMAIN journal :
        /\ journal[p].st \in {"done_ok", "done_fail", "after_cancel"} =>
             IF journal[p].src = "report"
               THEN \E x \in exec : x.p = p /\ x.ep = journal[p].ep /\ x.r = journal[p].r /\ x.val = journal[p].val
               ELSE \E x \in Applied(p) : x.r = journal[p].r /\ x.val = journal[p].val
        /\ prom[p].obs \in {"ok", "fail"} =>
             \/ journal[p].st = "done_" \o prom[p].obs /\ journal[p].val = prom[p].val
             \/ journal[p].st = "absent" /\ prom[p].obs = "fail"
             \/ journal[p].dec = prom[p].obs

(* The value the agent observed for an ok effect came from an execution of *)
(* that invocation, never from another one (unless an operator decided).   *)
ResultIdentity ==
    \A p \in DOMAIN journal :
        prom[p].obs = "ok" /\ journal[p].dec = NONE =>
            \E x \in exec : x.p = p /\ x.r = "ok" /\ x.val = prom[p].val

(* Every execution, and every task handed to a worker, uses the arguments  *)
(* committed with the intent, whatever the retries.                       *)
ArgumentStability ==
    /\ \A x \in exec : x.args = prom[x.p].args
    /\ \A w \in ew : w.args = prom[w.p].args

(* A frozen snapshot holds, for every settled promise it read, exactly the *)
(* final observation and value: a retry sees the same results.            *)
SnapshotStability ==
    \A a \in Agents : snap[a] # NOSNAP =>
        \A p \in DOMAIN snap[a].obs :
            /\ snap[a].obs[p].st \in KS!Settled =>
                 snap[a].obs[p] = [st |-> prom[p].obs, val |-> prom[p].val, rs |-> prom[p].rs, joined |-> prom[p].joined]
            /\ snap[a].obs[p].joined = prom[p].joined

(* A faulted agent keeps its snapshot: resuming retries the same step on   *)
(* the same view.                                                          *)
FaultKeepsSnapshot == \A a \in Agents : agent[a].life = "faulted" => snap[a] # NOSNAP

(* Only a provider that supports it is asked to reconcile. *)
ReconcileOnlyIfSupported ==
    \A p \in DOMAIN journal : journal[p].src = "reconcile" => Reconcilable(prom[p].e)

(* Reconciling "did not run" is true when concluded and stays true. *)
ReconcileTruth == \A p \in DOMAIN journal : journal[p].st = "absent" => Applied(p) = {}

(* A deduplicated or non-repeatable effect changes the world at most once. *)
AtMostOnce ==
    \A p \in DOMAIN journal :
        PolicyOf(prom[p].e) \in {"deduplicated", "non_repeatable"} => Cardinality(Applied(p)) <= 1

(* A non-repeatable effect is invoked once at most. *)
NoAutoRerun ==
    \A p \in DOMAIN journal : PolicyOf(prom[p].e) = "non_repeatable" => journal[p].ep <= 1

(* Every report of the current invocation the engine received is          *)
(* journaled, also after cancellation and after the agent ended.          *)
LateResultRecorded ==
    \A x \in reported : journal[x.p].st \in {"done_ok", "done_fail", "after_cancel"}

(* Cancellation is not rollback: it never erases a launched non-repeatable *)
(* invocation from the journal.                                           *)
NoForgottenInvocation ==
    \A p \in DOMAIN journal :
        PolicyOf(prom[p].e) = "non_repeatable" /\ journal[p].ep >= 1 => journal[p].st # "cancelled"

(* An Unknown record changes only by learning the outcome (a report or a  *)
(* reconcile) or by an operator's recorded decision.  Nothing the agent does (cancel, end) changes it.           *)
UnknownTraceable ==
    [][\A p \in DOMAIN journal :
         journal[p].st = "unknown" => journal'[p].st \in {"unknown", "done_ok", "done_fail", "absent", "decided"}]_vars

(* With ObserveUnknown no agent waits on an Unknown invocation; without it *)
(* no agent observes unknown.                                              *)
UnknownSemantics ==
    \A p \in DOMAIN journal :
        IF ObserveUnknown THEN journal[p].st = "unknown" => prom[p].obs # "pending"
        ELSE prom[p].obs # "unknown"

(* A worker never gets conflicting answers for one attempt (a lost commit *)
(* response followed by a retry is answered "committed" again).           *)
ReceiptConsistency ==
    \A x, y \in receipts : x.a = y.a /\ x.k = y.k /\ x.ep = y.ep => x.st = y.st

(* Every launch uses the version pinned at run start, which never changes. *)
BindingStability == \A x \in launched : x.ver = link[x.e]
LinkPinned == [][link' = link]_vars

----------------------------------------------------------------------------
(* 4. Liveness.                                                            *)
(* Assumptions (weak fairness: a step that stays enabled is eventually     *)
(* taken): the engine eventually takes each of its enabled steps and comes *)
(* back after a crash; a live worker eventually runs its current task;     *)
(* timers fire; if OperatorReconciles, Unknown invocations are eventually  *)
(* reconciled by the provider or decided by an operator.  Zombie tasks and the environment (signals) get none.       *)
(* Faults are bounded, so every behaviour has a last fault.                *)
LiveTask(w)   == w.ep = lease[w.a].ep /\ lease[w.a].held
LiveEffect(w) == w.ep = journal[w.p].ep /\ journal[w.p].st \in {"running", "cancel_req"}

Fairness ==
    /\ \A a \in Agents :
         /\ WF_vars(FreezeSnapshot(a)) /\ WF_vars(AcquireLease(a)) /\ WF_vars(TimeoutLease(a))
         /\ WF_vars(ApplySignal(a)) /\ WF_vars(FinishAgent(a))
    /\ WF_vars(\E w \in aw : LiveTask(w) /\ ExecuteHandler(w))
    /\ WF_vars(\E r \in rep : CommitTransition(r) \/ ReportPending(r) \/ HandlerFault(r) \/ RejectInvalid(r))
    /\ WF_vars(\E r \in rep : RejectReport(r))
    /\ WF_vars(\E p \in DOMAIN journal : DispatchEffect(p))
    /\ WF_vars(\E p \in DOMAIN journal : RecoverInvocation(p))
    /\ WF_vars(\E p \in DOMAIN journal : RetryInvocation(p))
    /\ OperatorReconciles => WF_vars(\E p \in DOMAIN journal : ReconcileInvocation(p) \/ DecideUnknown(p))
    /\ WF_vars(\E p \in DOMAIN prom : FireTimer(p))
    /\ WF_vars(\E w \in ew : LiveEffect(w) /\ RunEffect(w))
    /\ WF_vars(\E r \in erep : ReceiveEffectResult(r))
    /\ WF_vars(RecoverEngine)

LiveSpec == Spec /\ Fairness

(* The effect promise ids the graph can create: for each agent, the states *)
(* reachable from its entry in exactly k transitions (k < MaxStep), and    *)
(* the effect items of their outgoing transitions.  JournalWithinPidSpace  *)
(* checks that every invocation actually created is in this set, so the   *)
(* liveness properties below quantify over every real invocation and over  *)
(* no impossible one.                                                      *)
ItemBound == LET H == {SumTo([i \in 1..Len(Entries(tr.act)) |-> Entries(tr.act)[i].hi], Len(Entries(tr.act))) :
                         tr \in UNION {Trans(s) : s \in States}} \cup {0}
             IN  CHOOSE h \in H : \A x \in H : x <= h
PidSpace == {<<a, k, n>> : a \in Agents, k \in 0..(MaxStep - 1), n \in 1..ItemBound}

(* Every invocation the engine records is one the graph can create (the   *)
(* liveness properties rely on it).                                        *)
JournalWithinPidSpace == DOMAIN journal \subseteq PidSpace

(* No lost wake: an active agent with an unhandled event below the step    *)
(* bound eventually runs past it (handles it, commits, or stops being       *)
(* active).                                                                 *)
SeqBound == 2 * MaxStep + 2 * ItemBound + MaxSignals + 2
(* Liveness models check that NoLostWake's bound is never exceeded. *)
SeqWithinBound == \A a \in Agents : seq[a] <= SeqBound
NoLostWake ==
    \A a \in Agents, n \in 1..SeqBound :
        (agent[a].life = "active" /\ agent[a].step < MaxStep /\ seq[a] = n /\ handled[a] < n)
            ~> (handled[a] >= n \/ agent[a].life # "active" \/ agent[a].step = MaxStep)

(* A committed invocation is eventually launched or no longer wanted. *)
IntentDispatched ==
    \A p \in PidSpace : (p \in DOMAIN journal /\ journal[p].st = "queued")
                         ~> (p \in DOMAIN journal /\ journal[p].st # "queued")

(* An awaited, launched effect eventually settles for the agent. *)
EffectSettles ==
    \A p \in PidSpace :
        (p \in DOMAIN journal /\ journal[p].st = "running" /\ prom[p].obs = "pending")
            ~> (p \in DOMAIN prom /\ prom[p].obs # "pending")

(* A terminating agent eventually ends. *)
TerminationCompletes == \A a \in Agents : agent[a].life = "terminating" ~> agent[a].life \in KS!Terminal

(* The root eventually ends (for graphs that always reach FIN). *)
RootEnds == \A a \in Roots : <>(agent[a].life \in KS!Terminal)

(* The journal eventually knows what became of every launched invocation. *)
FinalInv == {"done_ok", "done_fail", "after_cancel", "absent", "cancelled", "decided"}
JournalResolves ==
    \A p \in PidSpace :
        (p \in DOMAIN journal /\ journal[p].st \in LiveInv \ {"cancelled"})
            ~> (p \in DOMAIN journal /\ journal[p].st \in FinalInv)

=============================================================================
