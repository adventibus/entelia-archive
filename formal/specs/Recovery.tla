----------------------------- MODULE Recovery -----------------------------
(***************************************************************************)
(* Liveness of the execution machine: after failures stop, work moves on.  *)
(*                                                                         *)
(* Spec is Execution's Spec plus fairness (weak fairness, WF: a step that  *)
(* stays enabled is eventually taken).  Faults stay bounded by MaxFaults,  *)
(* so every behaviour has a last fault.  The fairness assumptions:         *)
(*   - the engine eventually freezes, leases, commits, rejects stale       *)
(*     reports, dispatches, times out lost work, cancels, finishes agents, *)
(*     applies signals and comes back after a crash;                       *)
(*   - a live agent or effect worker eventually runs its current task;     *)
(*   - timers eventually fire;                                             *)
(*   - if OperatorReconciles: an Unknown invocation is eventually          *)
(*     reconciled (an operator or a provider query).  Without it, an agent *)
(*     that blocks on Unknown (ObserveUnknown = FALSE) waits forever, by   *)
(*     design; one that observes Unknown proceeds.                         *)
(* Zombie tasks (old epochs) get no fairness: they may never run.  The     *)
(* environment (signals) gets none either.                                 *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Phase, MaxStep, Signals, Faults, MaxFaults, Versions, ObserveUnknown, OperatorReconciles

VARIABLES up, ag, lease, snap, aw, rep, prom, bound, ew, erep, inbox, sigq, link,
          sent, commits, launched, consumed, runs, faults, reported

E == INSTANCE Execution

vars == E!vars

LiveTask(w)   == w.ep = lease[w.a].ep /\ lease[w.a].held
LiveEffect(w) == w.p \in DOMAIN prom /\ w.ep = prom[w.p].ep /\ prom[w.p].inv \in {"running", "cancel_req"}

Fairness ==
    /\ \A a \in E!Agents :
         /\ WF_vars(E!FreezeSnapshot(a))
         /\ WF_vars(E!AcquireLease(a))
         /\ WF_vars(E!TimeoutLease(a))
         /\ WF_vars(E!CancelOwned(a))
         /\ WF_vars(E!FinishAgent(a))
         /\ WF_vars(E!ApplySignal(a))
    /\ WF_vars(\E w \in aw : LiveTask(w) /\ E!ExecuteHandler(w))
    /\ WF_vars(\E r \in rep : E!Commit(r))
    /\ WF_vars(\E r \in rep : E!RejectReport(r))
    /\ WF_vars(\E p \in DOMAIN prom : E!Dispatch(p))
    /\ WF_vars(\E p \in DOMAIN prom : E!RecoverEffect(p))
    /\ WF_vars(\E p \in DOMAIN prom : E!RetryEffect(p))
    /\ OperatorReconciles => WF_vars(\E p \in DOMAIN prom : E!ReconcileEffect(p))
    /\ WF_vars(\E p \in DOMAIN prom : E!TimerFire(p))
    /\ WF_vars(\E w \in ew : LiveEffect(w) /\ E!RunEffect(w))
    /\ WF_vars(\E r \in erep : E!ReceiveEReport(r))
    /\ WF_vars(E!RecoverEngine)

Spec == E!Spec /\ Fairness

----------------------------------------------------------------------------
(* Liveness properties (P ~> Q: whenever P holds, Q holds then or later). *)

PidSpace == E!Agents \X (0..MaxStep) \X (1..3) \X (1..2)

(* A runnable agent eventually commits its step, unless a signal stops or *)
(* ends it first.                                                          *)
RunnableRuns ==
    \A a \in E!Agents, k \in 0..(MaxStep - 1) :
        (ag[a].life = "active" /\ ag[a].step = k /\ E!JoinReady(a))
            ~> (ag[a].step > k \/ ag[a].life # "active")

(* A committed intent is eventually dispatched (or cancelled, or refused). *)
IntentDispatched ==
    \A p \in PidSpace :
        (p \in DOMAIN prom /\ prom[p].kind = "effect" /\ prom[p].st = "pending")
            ~> (p \in DOMAIN prom /\ prom[p].st # "pending")

(* A launched effect the agent waits on eventually settles for the agent: *)
(* lost work is retried, reconciled, or observed as unknown.               *)
EffectSettles ==
    \A p \in PidSpace :
        (p \in DOMAIN prom /\ prom[p].kind = "effect" /\ prom[p].inv = "running"
           /\ prom[p].st = "pending")
            ~> (p \in DOMAIN prom /\ prom[p].st \in E!Settled)

(* The journal eventually knows what became of every launched invocation, *)
(* also after the promise was cancelled or the agent ended.                *)
JournalResolves ==
    \A p \in PidSpace :
        (p \in DOMAIN prom /\ prom[p].kind = "effect" /\ prom[p].inv \in E!LiveInv \ {"cancelled"})
            ~> (p \in DOMAIN prom /\ prom[p].inv \in E!FinalInv)

(* A terminating agent eventually terminates. *)
TerminationCompletes ==
    \A a \in E!Agents : ag[a].life = "terminating" ~> ag[a].life \in E!Terminal

(* The root eventually ends (for graphs that always reach FIN). *)
RootEnds == <>(ag["r"].life \in E!Terminal)

=============================================================================
