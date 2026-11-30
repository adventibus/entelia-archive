------------------------------ MODULE Engine ------------------------------
(***************************************************************************)
(* The engine: how the kernel's executions are kept correct with workers,  *)
(* leases, a store, an invocation journal and failures.                    *)
(*                                                                         *)
(* The state is M = (K, D, W):                                             *)
(*   K  the kernel's logical state (Kernel.tla): agent, prom, lab, inbox,  *)
(*      sigq, nsig, seq (+ history log, mail, stops).  Durable.            *)
(*   D  execution management.  Durable: snap (frozen snapshots), journal   *)
(*      (one record per effect invocation), lease epochs, link (pinned     *)
(*      versions), handled (the event number of the last run that         *)
(*      finished).  Volatile, lost in a crash: up, lease holder.           *)
(*   W  outside the engine: agent and effect worker tasks (aw, ew),        *)
(*      reports in flight (rep, erep), commit receipts sent to workers     *)
(*      (receipts), and what effects did in the world (exec).              *)
(*   H  verification history, never read by an action: commits, launched, *)
(*      reported, faults, pendings.                                        *)
(*                                                                         *)
(* Activation.  An agent runs when it has an event it has not handled:     *)
(* seq[a] > handled[a] (seq is the kernel's event sequence).  A run ends   *)
(* in a commit (the kernel's AgentTransition), pending (no change to K),   *)
(* or a fault; a commit or pending sets handled to the snapshot's number   *)
(* in the same transaction that releases the lease.  An event that arrives *)
(* while a run decides has a larger number, so the agent runs again.       *)
(*                                                                         *)
(* Store contract.  Every engine action is one serializable transaction    *)
(* over K and D (a TLA+ step is atomic and steps interleave); K and the    *)
(* durable part of D survive CrashEngine.  How SQLite or PostgreSQL        *)
(* provide this is not modelled.                                           *)
(*                                                                         *)
(* The engine changes K only through the kernel's own actions (KS!...):   *)
(*   CommitTransition    = KS!AgentTransition                              *)
(*   HandlerFault, RejectInvalid = KS!FaultAgent                           *)
(*   ReportPending       = no change to K                                  *)
(*   ReceiveEffectResult, ReconcileInvocation, DecideUnknown,             *)
(*   RecoverInvocation, FireTimer = KS!ResolvePromise (or no change to K)  *)
(*   ReceiveSignal       = KS!DeliverSignal                                *)
(*   ApplySignal         = KS!ApplySignal                                  *)
(*   FinishAgent         = KS!TerminateAgent                               *)
(* every other action leaves K unchanged.  Properties.tla checks that      *)
(* every behaviour of this machine is a behaviour of the kernel.           *)
(*                                                                         *)
(* The world.  An effect invocation may succeed, fail, run more than once  *)
(* (a retry, or a worker declared lost that still runs), be delayed, or    *)
(* report twice; a report may be lost.  A deduplicated effect's provider   *)
(* applies one key (the promise id) once and returns that result again.    *)
(* An invocation runs with the arguments committed with its intent; a      *)
(* result carries an abstract value.  Only a provider that supports it     *)
(* (Reconcilable) can be asked whether a key was applied and can fence it. *)
(* What an effect does to its target (files, APIs) is its own contract and *)
(* is not modelled.  A handler may fail (exception, undeclared outcome,    *)
(* invalid payload): that is a fault of the agent, not a lost worker.      *)
(***************************************************************************)
EXTENDS Graph, TLC

CONSTANTS
    Signals, MaxSignals,  \* as in Kernel.tla
    Faults,               \* enabled faults: subset of {"lease","worker","engine","effect","report","dup","handler"}
    MaxFaults,            \* bound on faults per behaviour (model bound)
    Versions,             \* versions the linker may pin an effect symbol to
    ObserveUnknown,       \* TRUE: a lost non-repeatable invocation settles the promise
                          \* as unknown; FALSE: the promise stays pending until reconciled
    Bad(_),               \* state -> transition shapes outside its declaration a faulty
                          \* worker may propose (the engine must refuse them)
    MustAct(_, _, _),     \* agent, state, snapshot -> TRUE when the model's body does not
                          \* return pending (a liveness assumption; FALSE in safety models)
    HonestJoins           \* TRUE: an honest worker (as the SDKs): it proposes only shapes its state
                          \* allows, joins that hold on its snapshot, and messages it saw.  FALSE: it
                          \* may also propose Bad shapes, joins that do not hold, and messages that
                          \* arrived after its snapshot, so the engine's checks are exercised

VARIABLES
    agent, prom, lab, inbox, sigq, nsig, seq, log, mail, stops,   \* K
    up, lease, snap, journal, link, handled,                \* D
    aw, rep, ew, erep, exec, receipts,                      \* W
    commits, launched, reported, faults, pendings           \* H

KS == INSTANCE Kernel

kvars == <<agent, prom, lab, inbox, sigq, nsig, seq, log, mail, stops>>
dvars == <<up, lease, snap, journal, link, handled>>
wvars == <<aw, rep, ew, erep, exec, receipts>>
hvars == <<commits, launched, reported, faults, pendings>>
vars  == <<kvars, dvars, wvars, hvars>>

NOSNAP  == [none |-> TRUE, seq |-> 0, obs |-> <<>>, msgs |-> {}]
NOARGS  == <<>>
InvSt   == {"queued", "running", "retry", "unknown", "cancel_req", "cancelled",
            "done_ok", "done_fail", "after_cancel", "absent", "decided"}
LiveInv == {"running", "retry", "unknown", "cancel_req", "cancelled", "decided"}
Results == {"ok", "fail"}

CanFault(f) == f \in Faults /\ faults < MaxFaults

(* The engine consumes a report it reads; fault dup: delivered again later. *)
Consume(set, r) ==
    \/ set' = set \ {r} /\ UNCHANGED faults
    \/ CanFault("dup") /\ UNCHANGED set /\ faults' = faults + 1

(* Applied executions of p: those that changed the world. *)
Applied(p) == {x \in exec : x.p = p /\ x.applied}

(* The journal after cancellations made in this step: an invocation not   *)
(* yet handed out never runs; a running one is asked to stop; an Unknown   *)
(* or finished record is kept.  Cancellation never erases a record.       *)
CancelInv(x) == CASE x = "queued" -> "cancelled" [] x = "running" -> "cancel_req"
                  [] x = "retry" -> "cancelled" [] OTHER -> x
JournalAfterCancel ==
    [p \in DOMAIN journal |->
       IF prom[p].obs = "pending" /\ prom'[p].obs = "cancelled"
         THEN [journal[p] EXCEPT !.st = CancelInv(@)] ELSE journal[p]]

(* A worker loses its lease when its agent leaves active. *)
LeaseAfterLife ==
    [b \in Agents |-> IF agent'[b].life # "active" THEN [lease[b] EXCEPT !.held = FALSE] ELSE lease[b]]

----------------------------------------------------------------------------
Init ==
    /\ KS!KInit
    /\ up = TRUE
    /\ lease = [a \in Agents |-> [ep |-> 0, held |-> FALSE]]
    /\ snap = [a \in Agents |-> NOSNAP]
    /\ journal = [p \in {} |-> NONE]
    /\ link \in [Effects -> Versions]
    /\ handled = [a \in Agents |-> 0]
    /\ aw = {} /\ rep = {} /\ ew = {} /\ erep = {} /\ exec = {} /\ receipts = {}
    /\ commits = {} /\ launched = {} /\ reported = {} /\ faults = 0 /\ pendings = {}

----------------------------------------------------------------------------
(* One agent step.                                                         *)

(* An agent with an unhandled event gets a run: freeze what its handler    *)
(* will see (every promise in its labels, its inbox, the event number).    *)
Labelled(a) == UNION {lab[a][l] : l \in Labels}
FreezeSnapshot(a) ==
    /\ up /\ agent[a].life = "active" /\ snap[a] = NOSNAP /\ agent[a].step < MaxStep
    /\ seq[a] > handled[a]
    /\ snap' = [snap EXCEPT ![a] = [none |-> FALSE, seq |-> seq[a],
                                    obs  |-> [p \in Labelled(a) |-> [st |-> prom[p].obs, val |-> prom[p].val,
                                                                    rs |-> prom[p].rs, joined |-> prom[p].joined]],
                                    msgs |-> inbox[a]]]
    /\ UNCHANGED <<kvars, up, lease, journal, link, handled, wvars, hvars>>

(* A new epoch for a worker; a retry reuses the frozen snapshot. *)
AcquireLease(a) ==
    /\ up /\ agent[a].life = "active" /\ snap[a] # NOSNAP /\ ~lease[a].held
    /\ lease' = [lease EXCEPT ![a] = [ep |-> @.ep + 1, held |-> TRUE]]
    /\ aw' = aw \cup {[a |-> a, ep |-> lease[a].ep + 1, k |-> agent[a].step, st |-> agent[a].st, sn |-> snap[a]]}
    /\ UNCHANGED <<kvars, up, snap, journal, link, handled, rep, ew, erep, exec, receipts, hvars>>

(* The worker runs the handler on the snapshot.  It returns a transition   *)
(* (any shape the state allows, or an invalid one: Bad(s) — the engine     *)
(* must refuse it), pending (unless the model's body must act: MustAct),   *)
(* or the handler fails (fault "handler").  Consumed messages: a subset of *)
(* the snapshot's inbox.                                                   *)
Report(kind, w, tr, c, M, N, X) ==
    [kind |-> kind, a |-> w.a, ep |-> w.ep, k |-> w.k, tr |-> tr, c |-> c, msgs |-> M, n |-> N, x |-> X, sn |-> w.sn]
NOTR == T(NONE, GoA)
Proposals(w) ==
    IF HonestJoins THEN {tr \in Trans(w.st) : tr.act.k = "join" => KS!CondHolds(w.a, tr.act.cond, KS!Norm(w.a, w.sn.seq))}
    ELSE Trans(w.st) \cup Bad(w.st)
Consumable(w) == IF HonestJoins THEN SUBSET w.sn.msgs ELSE SUBSET (w.sn.msgs \cup inbox[w.a])
ExecuteHandler(w) ==
    /\ w \in aw
    /\ aw' = aw \ {w}
    /\ \/ /\ \E tr \in Proposals(w), c \in Ctxs, M \in Consumable(w) :
              \E N \in CountChoices(tr.act) :
                \E X \in KS!ArgChoices(Items(w.a, w.k, tr.act, N)) :
                  rep' = rep \cup {Report("result", w, tr, c, M, N, X)}
          /\ UNCHANGED faults
       \/ /\ ~MustAct(w.a, w.st, w.sn)
          /\ rep' = rep \cup {Report("pending", w, NOTR, NONE, {}, <<>>, NOARGS)}
          /\ UNCHANGED faults
       \/ /\ CanFault("handler")
          /\ rep' = rep \cup {Report("fault", w, NOTR, NONE, {}, <<>>, NOARGS)}
          /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, dvars, ew, erep, exec, receipts, commits, launched, reported, pendings>>

Current(r) == r.k = agent[r.a].step /\ agent[r.a].life = "active" /\ lease[r.a].held /\ r.ep = lease[r.a].ep
Stale(r)   == ~Current(r)

(* What the engine checks before it commits: the shape is one its state    *)
(* allows (target, one action, imports, maxima), a join's condition holds  *)
(* on the snapshot the handler saw, and the consumed messages were in it.  *)
Valid(r) ==
    /\ r.tr \in Trans(agent[r.a].st)
    /\ r.tr.act.k = "join" => KS!CondHolds(r.a, r.tr.act.cond, KS!Norm(r.a, r.sn.seq))
    /\ r.msgs \subseteq r.sn.msgs

(* Accepted only for the agent's current step and lease epoch while it is *)
(* active: the kernel transition, the journal records of its effects, the *)
(* receipt and the handled event number, in one transaction.  Nothing is  *)
(* launched here.                                                         *)
CommitTransition(r) ==
    LET a == r.a k == agent[a].step IN
    /\ up /\ r \in rep /\ r.kind = "result" /\ Current(r) /\ Valid(r)
    /\ Consume(rep, r)
    /\ KS!AgentTransition(a, r.tr, r.c, r.msgs, r.n, r.x, KS!Norm(a, r.sn.seq))
    /\ LET new == {p \in DOMAIN prom' \ DOMAIN prom : prom'[p].kind = "effect"} IN
       journal' = [p \in DOMAIN journal \cup new |->
                     IF p \in new THEN [st |-> "queued", ep |-> 0, r |-> NONE, val |-> NONE, src |-> NONE, dec |-> NONE]
                     ELSE JournalAfterCancel[p]]
    /\ snap'    = [snap EXCEPT ![a] = NOSNAP]
    /\ lease'   = [lease EXCEPT ![a].held = FALSE]
    /\ handled' = [handled EXCEPT ![a] = r.sn.seq]
    /\ receipts' = receipts \cup {[a |-> a, k |-> k, ep |-> r.ep, st |-> "committed"]}
    /\ commits'  = commits \cup {[a |-> a, k |-> k, ep |-> r.ep, lep |-> lease[a].ep,
                                  held |-> lease[a].held, sn |-> r.sn, snap |-> snap[a], msgs |-> r.msgs,
                                  hb |-> handled[a]]}
    /\ UNCHANGED <<up, link, aw, ew, erep, exec, launched, reported, pendings>>

(* The run returned pending: nothing in K changes; the run's event number *)
(* is handled and the lease released, in one transaction.                 *)
ReportPending(r) ==
    LET a == r.a IN
    /\ up /\ r \in rep /\ r.kind = "pending" /\ Current(r)
    /\ Consume(rep, r)
    /\ snap'    = [snap EXCEPT ![a] = NOSNAP]
    /\ lease'   = [lease EXCEPT ![a].held = FALSE]
    /\ handled' = [handled EXCEPT ![a] = r.sn.seq]
    /\ receipts' = receipts \cup {[a |-> a, k |-> r.k, ep |-> r.ep, st |-> "pending"]}
    /\ pendings' = pendings \cup {[a |-> a, k |-> r.k, ep |-> r.ep, sq |-> r.sn.seq, hb |-> handled[a]]}
    /\ UNCHANGED <<kvars, up, journal, link, aw, ew, erep, exec, commits, launched, reported>>

(* A handler fault, or a transition the engine refuses (RejectInvalid):    *)
(* the kernel's FaultAgent; the lease is released and the snapshot kept,   *)
(* so a resumed agent runs the step again on the same snapshot.            *)
FaultRun(r, why) ==
    LET a == r.a IN
    /\ up /\ r \in rep /\ Current(r)
    /\ Consume(rep, r)
    /\ KS!FaultAgent(a)
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ receipts' = receipts \cup {[a |-> a, k |-> r.k, ep |-> r.ep, st |-> why]}
    /\ UNCHANGED <<up, snap, journal, link, handled, aw, ew, erep, exec, commits, launched, reported, pendings>>
HandlerFault(r)  == r.kind = "fault" /\ FaultRun(r, "faulted")
RejectInvalid(r) == r.kind = "result" /\ ~Valid(r) /\ FaultRun(r, "invalid")

(* A report not for the current step and epoch is answered and dropped.   *)
(* A report sent again (its first answer may have been lost) gets the     *)
(* answer the first one got; anything else "rejected".                    *)
RejectReport(r) ==
    /\ up /\ r \in rep /\ Stale(r)
    /\ rep' = rep \ {r}
    /\ receipts' = receipts \cup
         {[a |-> r.a, k |-> r.k, ep |-> r.ep,
           st |-> IF \E c \in commits : c.a = r.a /\ c.k = r.k /\ c.ep = r.ep THEN "committed"
                  ELSE IF \E y \in receipts : y.a = r.a /\ y.k = r.k /\ y.ep = r.ep /\ y.st \in {"faulted", "invalid", "pending"}
                       THEN (CHOOSE y \in receipts : y.a = r.a /\ y.k = r.k /\ y.ep = r.ep /\ y.st \in {"faulted", "invalid", "pending"}).st
                  ELSE "rejected"]}
    /\ UNCHANGED <<kvars, dvars, aw, ew, erep, exec, hvars>>

----------------------------------------------------------------------------
(* Effects.  Commit before launch: only a committed invocation launches.   *)

DispatchEffect(p) ==
    /\ up /\ journal[p].st = "queued" /\ prom[p].obs = "pending"
    /\ agent[prom[p].owner].life \notin KS!Terminal
    /\ journal' = [journal EXCEPT ![p].st = "running", ![p].ep = @ + 1]
    /\ ew' = ew \cup {[p |-> p, ep |-> journal[p].ep + 1, ver |-> link[prom[p].e], args |-> prom[p].args]}
    /\ launched' = launched \cup {[p |-> p, ep |-> journal[p].ep + 1, e |-> prom[p].e, ver |-> link[prom[p].e]]}
    /\ UNCHANGED <<kvars, up, lease, snap, link, handled, aw, rep, erep, exec, receipts, commits, reported, faults, pendings>>

(* The world runs an invocation and reports.  A deduplicated provider that *)
(* already applied the key returns that result without applying again.    *)
RunEffect(w) ==
    LET p == w.p
        memo == {x \in Applied(p) : PolicyOf(prom[p].e) = "deduplicated"}
    IN
    /\ w \in ew
    /\ ew' = ew \ {w}
    /\ IF memo # {}
         THEN LET x == CHOOSE y \in memo : TRUE IN
              /\ exec' = exec \cup {[p |-> p, ep |-> w.ep, args |-> w.args, r |-> x.r, val |-> x.val, applied |-> FALSE]}
              /\ erep' = erep \cup {[p |-> p, ep |-> w.ep, r |-> x.r, val |-> x.val]}
         ELSE \E v \in Results : \E y \in (IF v = "ok" THEN Vals ELSE {NONE}) :
              /\ exec' = exec \cup {[p |-> p, ep |-> w.ep, args |-> w.args, r |-> v, val |-> y, applied |-> TRUE]}
              /\ erep' = erep \cup {[p |-> p, ep |-> w.ep, r |-> v, val |-> y]}
    /\ UNCHANGED <<kvars, dvars, aw, rep, receipts, hvars>>

(* A report of the current invocation epoch is always journaled, also     *)
(* after the promise was cancelled or its agent ended; it settles the      *)
(* promise only while the agent still waits on it.  Others are dropped.   *)
ReceiveEffectResult(r) ==
    LET p == r.p
        cur == r.ep = journal[p].ep /\ journal[p].st \in LiveInv
        pend == prom[p].obs = "pending"
    IN
    /\ up /\ r \in erep
    /\ journal' = IF cur THEN [journal EXCEPT ![p] = [st |-> IF @.st \in {"cancel_req", "cancelled"}
                                                              THEN "after_cancel" ELSE "done_" \o r.r,
                                                       ep |-> @.ep, r |-> r.r, val |-> r.val,
                                                       src |-> "report", dec |-> @.dec]]
                  ELSE journal
    /\ IF cur /\ pend THEN KS!ResolvePromise(p, r.r, r.val) ELSE UNCHANGED kvars
    /\ reported' = IF r.ep = journal[p].ep THEN reported \cup {[p |-> p, ep |-> r.ep]} ELSE reported
    /\ Consume(erep, r)
    /\ UNCHANGED <<up, lease, snap, link, handled, aw, rep, ew, exec, receipts, commits, launched, pendings>>

(* Giving up on the current invocation.  Non-repeatable: Unknown (with     *)
(* ObserveUnknown the agent observes unknown now).  Repeatable: retry, or  *)
(* cancelled if cancellation was requested.  zombie: its worker may still  *)
(* run.                                                                    *)
GiveUp(p, zombie) ==
    LET nr == PolicyOf(prom[p].e) = "non_repeatable"
        nx == IF nr THEN "unknown" ELSE IF journal[p].st = "cancel_req" THEN "cancelled" ELSE "retry"
    IN  /\ journal' = [journal EXCEPT ![p].st = nx]
        /\ IF ObserveUnknown /\ nx = "unknown" /\ prom[p].obs = "pending"
             THEN KS!ResolvePromise(p, "unknown", NONE) ELSE UNCHANGED kvars
        /\ ew' = IF zombie THEN ew ELSE {w \in ew : w.p # p}

Lost(p) ==
    /\ journal[p].st \in {"running", "cancel_req"}
    /\ ~\E w \in ew : w.p = p /\ w.ep = journal[p].ep
    /\ ~\E r \in erep : r.p = p /\ r.ep = journal[p].ep

(* Recovery: the invocation's lease times out after its work is gone. *)
RecoverInvocation(p) ==
    /\ up /\ Lost(p) /\ GiveUp(p, TRUE)
    /\ UNCHANGED <<up, lease, snap, link, handled, aw, rep, erep, exec, receipts, hvars>>

(* Fault: the engine declares a crashed or still-running worker lost. *)
LoseEffectWorker(p) ==
    /\ up /\ CanFault("effect") /\ journal[p].st \in {"running", "cancel_req"}
    /\ \E zombie \in BOOLEAN : GiveUp(p, zombie)
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, lease, snap, link, handled, aw, rep, erep, exec, receipts, commits, launched, reported, pendings>>

(* Only repeatable invocations are retried, and only while awaited. *)
RetryInvocation(p) ==
    /\ up /\ journal[p].st = "retry" /\ prom[p].obs = "pending"
    /\ journal' = [journal EXCEPT ![p].st = "running", ![p].ep = @ + 1]
    /\ ew' = ew \cup {[p |-> p, ep |-> journal[p].ep + 1, ver |-> link[prom[p].e], args |-> prom[p].args]}
    /\ launched' = launched \cup {[p |-> p, ep |-> journal[p].ep + 1, e |-> prom[p].e, ver |-> link[prom[p].e]]}
    /\ UNCHANGED <<kvars, up, lease, snap, link, handled, aw, rep, erep, exec, receipts, commits, reported, faults, pendings>>

(* Reconcile: if the provider supports it (Reconcilable), ask what became *)
(* of an Unknown invocation.  If it was applied, the journal records that  *)
(* execution's result and value (which may be fail: having run is not      *)
(* having succeeded).  If not, the journal records absent and the key is   *)
(* fenced, so a still-running worker can no longer apply it.  The promise  *)
(* takes the answer only if still pending.                                 *)
ReconcileInvocation(p) ==
    /\ up /\ journal[p].st = "unknown" /\ Reconcilable(prom[p].e)
    /\ IF Applied(p) # {}
         THEN LET x == CHOOSE y \in Applied(p) : TRUE IN
              /\ journal' = [journal EXCEPT ![p] = [@ EXCEPT !.st = "done_" \o x.r, !.r = x.r, !.val = x.val,
                                                             !.src = "reconcile"]]
              /\ IF prom[p].obs = "pending" THEN KS!ResolvePromise(p, x.r, x.val) ELSE UNCHANGED kvars
              /\ UNCHANGED ew
         ELSE /\ journal' = [journal EXCEPT ![p] = [@ EXCEPT !.st = "absent", !.r = NONE, !.val = NONE,
                                                             !.src = "reconcile"]]
              /\ IF prom[p].obs = "pending" THEN KS!ResolvePromise(p, "fail", NONE) ELSE UNCHANGED kvars
              /\ ew' = {w \in ew : w.p # p}
    /\ UNCHANGED <<up, lease, snap, link, handled, aw, rep, erep, exec, receipts, hvars>>

(* Without provider support an Unknown stays Unknown until an operator     *)
(* decides.  The decision is recorded as a decision (dec), never as a fact *)
(* about the world; a result that arrives later is still journaled.        *)
DecideUnknown(p) ==
    /\ up /\ journal[p].st = "unknown" /\ ~Reconcilable(prom[p].e)
    /\ \E v \in Results : \E y \in (IF v = "ok" THEN Vals ELSE {NONE}) :
         /\ journal' = [journal EXCEPT ![p] = [@ EXCEPT !.st = "decided", !.dec = v]]
         /\ IF prom[p].obs = "pending" THEN KS!ResolvePromise(p, v, y) ELSE UNCHANGED kvars
    /\ UNCHANGED <<up, lease, snap, link, handled, wvars, hvars>>

FireTimer(p) ==
    /\ up /\ prom[p].kind = "timer" /\ KS!ResolvePromise(p, "ok", NONE)
    /\ UNCHANGED <<dvars, wvars, hvars>>

----------------------------------------------------------------------------
(* Signals and termination. *)

ReceiveSignal(a, g) ==
    /\ up /\ KS!DeliverSignal(a, g)
    /\ UNCHANGED <<dvars, wvars, hvars>>

ApplySignal(a) ==
    /\ up /\ KS!ApplySignal(a)
    /\ journal' = JournalAfterCancel
    /\ lease' = LeaseAfterLife
    /\ snap' = [b \in Agents |-> IF agent'[b].life \in {"terminating"} \cup KS!Terminal THEN NOSNAP ELSE snap[b]]
    /\ UNCHANGED <<up, link, handled, wvars, hvars>>

FinishAgent(a) ==
    /\ up /\ KS!TerminateAgent(a)
    /\ UNCHANGED <<dvars, wvars, hvars>>

----------------------------------------------------------------------------
(* Agent attempts: loss, recovery, engine crash. *)

(* Recovery: the lease times out after the attempt is really gone. *)
TimeoutLease(a) ==
    /\ up /\ lease[a].held
    /\ ~\E w \in aw : w.a = a /\ w.ep = lease[a].ep
    /\ ~\E r \in rep : r.a = a /\ r.ep = lease[a].ep /\ r.k = agent[a].step
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ UNCHANGED <<kvars, up, snap, journal, link, handled, wvars, hvars>>

(* Fault: the lease expires while the worker is still alive. *)
ExpireLease(a) ==
    /\ up /\ CanFault("lease") /\ lease[a].held
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, up, snap, journal, link, handled, wvars, commits, launched, reported, pendings>>

(* Fault: an agent worker crashes before reporting. *)
LoseAgentWorker(w) ==
    /\ CanFault("worker") /\ w \in aw
    /\ aw' = aw \ {w}
    /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, dvars, rep, ew, erep, exec, receipts, commits, launched, reported, pendings>>

(* Fault: a message is lost: a handler result, an effect report, or a     *)
(* receipt (the commit response).                                          *)
DropReport(r) ==
    /\ CanFault("report") /\ r \in rep
    /\ rep' = rep \ {r} /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, dvars, aw, ew, erep, exec, receipts, commits, launched, reported, pendings>>

DropEffectReport(r) ==
    /\ CanFault("report") /\ r \in erep
    /\ erep' = erep \ {r} /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, dvars, aw, rep, ew, exec, receipts, commits, launched, reported, pendings>>

(* Fault: the engine crashes.  K and the durable part of D survive; lease  *)
(* holders are lost.                                                       *)
CrashEngine ==
    /\ up /\ CanFault("engine")
    /\ up' = FALSE
    /\ lease' = [a \in Agents |-> [lease[a] EXCEPT !.held = FALSE]]
    /\ faults' = faults + 1
    /\ UNCHANGED <<kvars, snap, journal, link, handled, wvars, commits, launched, reported, pendings>>

RecoverEngine ==
    /\ ~up /\ up' = TRUE
    /\ UNCHANGED <<kvars, lease, snap, journal, link, handled, wvars, hvars>>

(* Quiet: nothing will happen to a without the environment.  It has ended, *)
(* is absent, stopped or faulted, is at the step bound, or is active with  *)
(* every event handled and nothing open but children that are quiet, or   *)
(* is terminating on such children.                                       *)
RECURSIVE Quiet(_, _)
Quiet(a, n) ==
    \/ agent[a].life \in KS!Terminal \cup {"absent", "stopped", "faulted"}
    \/ agent[a].life = "active" /\ agent[a].step = MaxStep
    \/ /\ n > 0 /\ snap[a] = NOSNAP /\ ~lease[a].held
       /\ agent[a].life = "terminating" \/ (agent[a].life = "active" /\ seq[a] = handled[a])
       /\ \A p \in KS!Open(a) : prom[p].kind = "child" /\ prom[p].child # NONE /\ Quiet(prom[p].child, n - 1)
Rest == /\ up /\ nsig = MaxSignals
        /\ \A a \in Agents : Quiet(a, Cardinality(Agents)) /\ sigq[a] = <<>>
        /\ UNCHANGED vars

Next ==
    \/ \E a \in Agents :
         \/ FreezeSnapshot(a) \/ AcquireLease(a) \/ TimeoutLease(a) \/ ExpireLease(a)
         \/ ApplySignal(a) \/ FinishAgent(a)
         \/ \E g \in Signals : ReceiveSignal(a, g)
    \/ \E w \in aw : ExecuteHandler(w) \/ LoseAgentWorker(w)
    \/ \E r \in rep : CommitTransition(r) \/ ReportPending(r) \/ HandlerFault(r) \/ RejectInvalid(r)
                     \/ RejectReport(r) \/ DropReport(r)
    \/ \E p \in DOMAIN journal :
         DispatchEffect(p) \/ RecoverInvocation(p) \/ LoseEffectWorker(p) \/ RetryInvocation(p)
         \/ ReconcileInvocation(p) \/ DecideUnknown(p)
    \/ \E p \in DOMAIN prom : FireTimer(p)
    \/ \E w \in ew : RunEffect(w)
    \/ \E r \in erep : ReceiveEffectResult(r) \/ DropEffectReport(r)
    \/ CrashEngine \/ RecoverEngine \/ Rest

(* Safety is checked without fairness. *)
Spec == Init /\ [][Next]_vars

=============================================================================
