----------------------------- MODULE Execution -----------------------------
(***************************************************************************)
(* The entelia execution machine: kernel commits, the engine's single      *)
(* scheduler, agent workers, effect workers, signals and the failure       *)
(* model.  Graph.tla supplies the graph; this module is the checked spec   *)
(* (Execution.matrix) and holds every safety property.  Recovery.tla adds  *)
(* fairness and liveness; Refinement.tla is the abstract kernel this       *)
(* machine must implement.                                                 *)
(*                                                                         *)
(* Follows docs/plans/execution-model.md: section 3 (runtime state),       *)
(* sections 5 and 5.1 (commit before launch, recovery table), section 6    *)
(* (JoinSnapshot), section 7 (signals), section 8 (spawn, workspaces),     *)
(* section 9 (safety invariants).  It describes the planned protocol-3     *)
(* kernel, not today's code, so it cites no source lines.                  *)
(*                                                                         *)
(* State.  Durable (the store, survives CrashEngine): ag, snap, prom,      *)
(* bound, inbox, sigq, link.  Volatile: up, lease.held.  Outside the       *)
(* engine (workers and the network; survive engine crashes): aw, rep, ew,  *)
(* erep, including stale, duplicate and delayed reports.  History (read    *)
(* by properties only, never by an action guard): sent, commits, launched, *)
(* consumed, runs, faults.                                                 *)
(*                                                                         *)
(* Reports: the engine consumes each report it reads (CommitTransition,   *)
(* ReceiveEReport) or rejects it as stale (RejectReport); the "dup" fault  *)
(* redelivers one.                                                          *)
(*                                                                         *)
(* Effects keep two records.  st is what the agent observes (pending, ok, *)
(* fail, cancelled, and unknown when ObserveUnknown); inv is the journal's *)
(* record of the real invocation, which outlives cancellation and the      *)
(* agent's end.                                                            *)
(*                                                                         *)
(* Assumptions.  A handler returns any declared outcome and any context    *)
(* (non-determinism stands for every handler).  A worker may run after its *)
(* lease or invocation was given up (zombie).  Reports may be duplicated,  *)
(* delayed, reordered and lost.  Faults are bounded by MaxFaults; the      *)
(* recovery steps (TimeoutLease, RecoverEffect) are not faults.  A         *)
(* deduplicated effect's provider applies one key once.  A reconcile that  *)
(* concludes "did not run" fences the key at the provider.  Messages are   *)
(* the USR signal, one per agent.  Agents are pre-allocated slots.         *)
(***************************************************************************)
EXTENDS Graph, TLC

CONSTANTS
    MaxStep,    \* bound on committed steps per agent
    Signals,    \* signals the environment may send
    Faults,     \* enabled faults: subset of {"lease","worker","engine","effect","report","dup"}
    MaxFaults,  \* bound on injected faults per behaviour
    Versions,   \* versions the linker may pin an effect symbol to
    ObserveUnknown  \* TRUE: a lost non-repeatable invocation settles the promise as
                    \* unknown (the agent proceeds); FALSE: the promise stays open
                    \* until the invocation is reconciled

VARIABLES
    up,        \* the engine is running
    ag,        \* agent records
    lease,     \* per agent: current lease epoch and whether a worker holds it
    snap,      \* per agent: the frozen JoinSnapshot of the current step (NOSNAP: none)
    aw,        \* agent worker tasks handed out (live, slow or zombie)
    rep,       \* handler results in flight to the engine
    prom,      \* promises: pid -> record
    bound,     \* per agent: binding name -> pids of the transition that last bound it
    ew,        \* effect worker tasks handed out (live, slow or zombie)
    erep,      \* effect reports in flight to the engine
    inbox,     \* per agent: delivered, unconsumed messages
    sigq,      \* per agent: durable queue of signals not yet applied
    link,      \* the binding table: effect -> pinned version (eager linking)
    sent,      \* history: <<agent, signal>> sent by the environment
    commits,   \* history: committed transitions
    launched,  \* history: <<pid, effect, version>> handed to an effect worker
    consumed,  \* history: message -> times consumed by a commit
    runs,      \* history: pid -> times the outside world executed the effect
    faults,    \* history: faults injected so far
    reported   \* history: <<pid, epoch>> of effect reports the engine received

world == <<aw, rep, ew, erep>>
hist  == <<sent, commits, launched, consumed, runs, faults, reported>>
vars  == <<up, ag, lease, snap, prom, bound, inbox, sigq, link, world, hist>>

Settled  == {"ok", "fail", "cancelled", "unknown"}
Pending  == {"pending"}
(* Journal statuses of an effect invocation. *)
InvSt    == {"none", "queued", "running", "retry", "unknown", "cancel_req", "cancelled",
             "done_ok", "done_fail", "after_cancel", "absent", "denied"}
LiveInv  == {"running", "retry", "unknown", "cancel_req", "cancelled"}
FinalInv == {"done_ok", "done_fail", "after_cancel", "absent", "cancelled", "denied"}
Terminal == {"done", "killed"}
Lives    == {"absent", "active", "stopped", "terminating"} \cup Terminal
SigOrder == <<"STOP", "CONT", "TERM", "KILL", "USR">>
Msgs     == {<<a, "USR">> : a \in Agents}
CtxInit  == CHOOSE c \in Ctxs : TRUE
NOSNAP   == [none |-> TRUE, st |-> <<>>, msgs |-> {}]
NOPID    == <<>>

Enq(q, S) == q \o SelectSeq(SigOrder, LAMBDA x : x \in S)
St(p)     == IF p \in DOMAIN prom THEN prom[p].st ELSE "pending"
IsSet(p)  == St(p) \in Settled
Runs(p)   == IF p \in DOMAIN runs THEN runs[p] ELSE 0
CanFault(f) == f \in Faults /\ faults < MaxFaults

(* The engine consumes a report it reads; fault "dup": the network         *)
(* delivers it again later.                                                 *)
Consume(set, r) ==
    \/ set' = set \ {r} /\ UNCHANGED faults
    \/ CanFault("dup") /\ UNCHANGED set /\ faults' = faults + 1

----------------------------------------------------------------------------
(* Readiness.  A join reads promises; it never consumes or cancels them.   *)
(* First and Quorum also become ready once they can no longer succeed, so  *)
(* failures never strand a state.                                          *)
TPids(a, s)   == UNION {bound[a][b] : b \in JoinOf(s).targets}
DLPids(a, s)  == IF JoinOf(s).dl = NONE THEN {} ELSE bound[a][JoinOf(s).dl]
DLFired(a, s) == \E p \in DLPids(a, s) : St(p) = "ok"

BaseReady(a, s) ==
    LET J  == JoinOf(s)
        T  == TPids(a, s)
        OK == {p \in T : St(p) = "ok"}
        Op == {p \in T : ~IsSet(p)}
    IN  CASE J.kind = "Ready"   -> TRUE
          [] J.kind = "All"     -> Op = {}
          [] J.kind = "Any"     -> Op # T
          [] J.kind = "First"   -> OK # {} \/ Op = {}
          [] J.kind = "Quorum"  -> Cardinality(OK) >= J.q \/ Cardinality(OK) + Cardinality(Op) < J.q
          [] J.kind = "Message" -> inbox[a] # {}

JoinReady(a) == BaseReady(a, ag[a].st) \/ DLFired(a, ag[a].st)

MkSnap(a) ==
    LET s == ag[a].st IN
    [none |-> FALSE,
     st   |-> [p \in TPids(a, s) \cup DLPids(a, s) |-> St(p)],
     msgs |-> IF JoinOf(s).kind = "Message" THEN inbox[a] ELSE {}]

(* Cancelling a promise: the agent observes cancelled; the journal keeps   *)
(* tracking the invocation.  A queued one never launches; a running one is *)
(* asked to stop; an Unknown stays Unknown; a finished record stays.      *)
CancelInv(x) == CASE x = "queued"  -> "cancelled"
                  [] x = "running" -> "cancel_req"
                  [] x = "retry"   -> "cancelled"
                  [] OTHER         -> x
CancelRec(r, how) == [r EXCEPT !.st = "cancelled", !.how = how, !.inv = CancelInv(r.inv)]

(* Ownership tree. *)
Parent(c) == IF ag[c].pp = NOPID THEN NONE ELSE ag[c].pp[1]
RECURSIVE Anc(_, _)
Anc(c, n) == IF n = 0 \/ Parent(c) = NONE THEN {} ELSE {Parent(c)} \cup Anc(Parent(c), n - 1)
Desc(a)   == {c \in Agents : a \in Anc(c, Cardinality(Agents))}
OwnedOpen(a) == {p \in DOMAIN prom : prom[p].owner = a /\ prom[p].st \notin Settled}

----------------------------------------------------------------------------
Init ==
    /\ up = TRUE
    /\ ag = [a \in Agents |-> [life |-> IF a \in Roots THEN "active" ELSE "absent",
                               st |-> StartOf(a), step |-> 0, ctx |-> CtxInit,
                               pp |-> NOPID, how |-> "none"]]
    /\ lease = [a \in Agents |-> [ep |-> 0, held |-> FALSE]]
    /\ snap = [a \in Agents |-> NOSNAP]
    /\ aw = {} /\ rep = {} /\ ew = {} /\ erep = {}
    /\ prom = [p \in {} |-> NONE]
    /\ bound = [a \in Agents |-> [b \in Binds |-> {}]]
    /\ inbox = [a \in Agents |-> {}]
    /\ sigq = [a \in Agents |-> <<>>]
    /\ link \in [Effects -> Versions]
    /\ sent = {} /\ commits = {} /\ launched = {}
    /\ consumed = [m \in Msgs |-> 0]
    /\ runs = [p \in {} |-> 0]
    /\ faults = 0
    /\ reported = {}

----------------------------------------------------------------------------
(* One step of an agent: EvaluateJoin and FreezeSnapshot, AcquireLease,    *)
(* ExecuteHandler, CommitTransition.                                       *)

(* The first time the join is ready in this step, the engine freezes what  *)
(* the handler will see.  Messages stay in the inbox until the commit.     *)
FreezeSnapshot(a) ==
    /\ up /\ ag[a].life = "active" /\ snap[a] = NOSNAP
    /\ ag[a].step < MaxStep
    /\ JoinReady(a)
    /\ snap' = [snap EXCEPT ![a] = MkSnap(a)]
    /\ UNCHANGED <<up, ag, lease, prom, bound, inbox, sigq, link, world, hist>>

(* A retry reuses the frozen snapshot. *)
AcquireLease(a) ==
    /\ up /\ ag[a].life = "active" /\ snap[a] # NOSNAP /\ ~lease[a].held
    /\ LET ep == lease[a].ep + 1 IN
       /\ lease' = [lease EXCEPT ![a] = [ep |-> ep, held |-> TRUE]]
       /\ aw' = aw \cup {[a |-> a, ep |-> ep, k |-> ag[a].step, st |-> ag[a].st, sn |-> snap[a]]}
    /\ UNCHANGED <<up, ag, snap, prom, bound, inbox, sigq, link, rep, ew, erep, hist>>

(* The agent worker runs the handler: pure computation over the snapshot. *)
ExecuteHandler(w) ==
    /\ w \in aw
    /\ aw' = aw \ {w}
    /\ \E o \in Outcomes(w.st), c \in Ctxs :
         rep' = rep \cup {[a |-> w.a, ep |-> w.ep, k |-> w.k, o |-> o, c |-> c, sn |-> w.sn]}
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, ew, erep, hist>>

(* CommitTransition: the only context commit boundary.  One transaction    *)
(* checks the report against the current step and lease epoch, moves the   *)
(* agent, stores its context, creates every promise and intent of the      *)
(* transition, binds names, activates children, enqueues signals, requests *)
(* cancellations and consumes the snapshot's messages.  Nothing launches   *)
(* here: launching is Dispatch, which reads only committed promises.       *)
Commit(r) ==
    LET a   == r.a
        k   == ag[a].step
        s   == ag[a].st
        o   == r.o
        t   == Target(s, o)
        A   == Acts(s, o)
        its == Items(a, k, s, o)
        ids == {it.p : it \in its}
        ActOf(p) == (CHOOSE it \in its : it.p = p).act
        Kid(p)   == ChildFor(a, ActOf(p).bind)
        Spawned  == {p \in ids : ActOf(p).k = "spawn" /\ Kid(p) # NONE
                                 /\ ag[Kid(p)].life = "absent"}
        Refused  == {p \in ids : ActOf(p).k = "spawn"} \ Spawned
        kids     == {Kid(p) : p \in Spawned}
        NewRec(p) ==
            [kind |-> PromKind(ActOf(p)), owner |-> a, bind |-> ActOf(p).bind,
             e |-> ActOf(p).e, child |-> IF p \in Spawned THEN Kid(p) ELSE NONE,
             st |-> IF p \in Refused THEN "fail" ELSE "pending",
             ep |-> 0, ver |-> NONE, how |-> IF p \in Refused THEN "refused" ELSE "none",
             inv |-> IF ActOf(p).k = "effect" THEN "queued" ELSE "none"]
        cIdx    == {i \in 1..Len(A) : A[i].k = "cancel"}
        sIdx    == {i \in 1..Len(A) : A[i].k = "signal"}
        cancelP == {p \in UNION {bound[a][A[i].bind] : i \in cIdx} :
                      p \in DOMAIN prom /\ prom[p].st \notin Settled}
        termKid == {prom[p].child : p \in {q \in cancelP : prom[q].kind = "child"}}
        SigsTo(c) == {A[i].sig : i \in {j \in sIdx :
                        c \in {prom[p].child : p \in bound[a][A[j].to] \cap DOMAIN prom}}}
        Upd == [p \in DOMAIN prom |->
                  IF p \in cancelP /\ prom[p].kind # "child"
                    THEN CancelRec(prom[p], "cancel")
                  ELSE IF p \in cancelP THEN [prom[p] EXCEPT !.how = "cancel_req"]
                  ELSE prom[p]]
    IN
    /\ up /\ r \in rep
    /\ r.k = k
    /\ ag[a].life = "active"
    /\ lease[a].held /\ r.ep = lease[a].ep
    /\ k < MaxStep
    /\ Consume(rep, r)
    /\ prom' = [p \in DOMAIN prom \cup ids |-> IF p \in ids THEN NewRec(p) ELSE Upd[p]]
    /\ ag' = [c \in Agents |->
                IF c = a THEN [ag[a] EXCEPT !.life = IF t = FIN THEN "terminating" ELSE "active",
                                            !.st   = IF t = FIN THEN s ELSE t,
                                            !.step = k + 1, !.ctx = r.c]
                ELSE IF c \in kids THEN [ag[c] EXCEPT !.life = "active",
                                                      !.pp = CHOOSE p \in Spawned : Kid(p) = c]
                ELSE ag[c]]
    /\ bound' = [bound EXCEPT ![a] = [b \in Binds |->
                   IF b \in BindsOf(s, o) THEN {it.p : it \in {x \in its : x.act.bind = b}}
                   ELSE bound[a][b]]]
    /\ sigq' = [c \in Agents |->
                  Enq(sigq[c], (IF c \in termKid THEN {"TERM"} ELSE {}) \cup SigsTo(c))]
    /\ inbox'    = [inbox EXCEPT ![a] = @ \ r.sn.msgs]
    /\ consumed' = [m \in Msgs |-> IF m \in r.sn.msgs THEN consumed[m] + 1 ELSE consumed[m]]
    /\ snap'  = [snap EXCEPT ![a] = NOSNAP]
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ commits' = commits \cup {[a |-> a, k |-> k, s |-> s, o |-> o, ep |-> r.ep,
                                 lep |-> lease[a].ep, held |-> lease[a].held,
                                 sn |-> r.sn, snap |-> snap[a]]}
    /\ UNCHANGED <<up, link, aw, ew, erep, sent, launched, runs, reported>>

(* The engine rejects a handler result that is not for the current step   *)
(* and lease epoch (stale, duplicate, or from a zombie).                  *)
StaleReport(r) ==
    \/ r.k # ag[r.a].step
    \/ r.ep # lease[r.a].ep
    \/ ~lease[r.a].held
    \/ ag[r.a].life # "active"

RejectReport(r) ==
    /\ up /\ r \in rep /\ StaleReport(r)
    /\ rep' = rep \ {r}
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, aw, ew, erep, hist>>

(* Termination: a terminating agent requests cancellation of what it still *)
(* owns (effects and timers settle Cancelled at once; children get TERM)   *)
(* and is done once everything it owns is settled.  No detached orphans.   *)
CancelOwned(a) ==
    /\ up /\ ag[a].life = "terminating"
    /\ \E p \in OwnedOpen(a) : prom[p].how # "cancel_req"
    /\ LET kidsP == {p \in OwnedOpen(a) : prom[p].kind = "child" /\ prom[p].how # "cancel_req"}
           kids  == {prom[p].child : p \in kidsP}
       IN  /\ prom' = [p \in DOMAIN prom |->
                         IF p \in OwnedOpen(a) /\ prom[p].kind # "child"
                           THEN CancelRec(prom[p], "cancel")
                         ELSE IF p \in kidsP THEN [prom[p] EXCEPT !.how = "cancel_req"]
                         ELSE prom[p]]
           /\ sigq' = [c \in Agents |-> IF c \in kids THEN Enq(sigq[c], {"TERM"}) ELSE sigq[c]]
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, link, world, hist>>

(* CompleteChild: the agent finishes and its spawn promise in the parent   *)
(* settles in the same transaction.                                        *)
FinishAgent(a) ==
    /\ up /\ ag[a].life = "terminating" /\ OwnedOpen(a) = {}
    /\ ag' = [ag EXCEPT ![a].life = "done"]
    /\ LET pp == ag[a].pp IN
       prom' = IF pp # NOPID /\ prom[pp].st \notin Settled
                 THEN [prom EXCEPT ![pp].st = IF ag[a].how = "signal" THEN "cancelled" ELSE "ok",
                                   ![pp].how = "child"]
                 ELSE prom
    /\ UNCHANGED <<up, lease, snap, bound, inbox, sigq, link, world, hist>>

----------------------------------------------------------------------------
(* Signals: queued durably, applied one at a time, serialised with commits. *)
ReceiveSignal(a, sg) ==
    /\ sg \in Signals /\ <<a, sg>> \notin sent /\ ag[a].life # "absent"
    /\ sent' = sent \cup {<<a, sg>>}
    /\ sigq' = [sigq EXCEPT ![a] = Append(@, sg)]
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, link, world,
                   commits, launched, consumed, runs, faults, reported>>

(* KILL ends the agent and its whole subtree in one transaction. *)
Kill(a) ==
    LET D   == {c \in {a} \cup Desc(a) : ag[c].life \notin Terminal \cup {"absent"}}
        own == {p \in DOMAIN prom : prom[p].owner \in D /\ prom[p].st \notin Settled}
        par == {ag[c].pp : c \in {d \in D : ag[d].pp # NOPID /\ Parent(d) \notin D}}
        cut == own \cup {p \in par : prom[p].st \notin Settled}
    IN  /\ ag' = [c \in Agents |-> IF c \in D THEN [ag[c] EXCEPT !.life = "killed", !.how = "signal"]
                                   ELSE ag[c]]
        /\ prom' = [p \in DOMAIN prom |-> IF p \in cut
                      THEN CancelRec(prom[p], "kill") ELSE prom[p]]
        /\ lease' = [c \in Agents |-> IF c \in D THEN [lease[c] EXCEPT !.held = FALSE] ELSE lease[c]]
        /\ UNCHANGED <<inbox, snap>>

ApplySignal(a) ==
    /\ up /\ sigq[a] # <<>>
    /\ LET sg == Head(sigq[a]) L == ag[a].life IN
       /\ sigq' = [sigq EXCEPT ![a] = Tail(@)]
       /\ CASE sg = "STOP" /\ L = "active" ->
                 /\ ag' = [ag EXCEPT ![a].life = "stopped"]
                 /\ lease' = [lease EXCEPT ![a].held = FALSE]
                 /\ UNCHANGED <<prom, inbox, snap>>
            [] sg = "CONT" /\ L = "stopped" ->
                 /\ ag' = [ag EXCEPT ![a].life = "active"]
                 /\ UNCHANGED <<lease, prom, inbox, snap>>
            [] sg = "TERM" /\ L \in {"active", "stopped"} ->
                 /\ ag' = [ag EXCEPT ![a].life = "terminating", ![a].how = "signal"]
                 /\ lease' = [lease EXCEPT ![a].held = FALSE]
                 /\ snap' = [snap EXCEPT ![a] = NOSNAP]
                 /\ UNCHANGED <<prom, inbox>>
            [] sg = "KILL" /\ L \notin Terminal ->
                 Kill(a)
            [] sg = "USR" ->
                 /\ inbox' = [inbox EXCEPT ![a] = @ \cup {<<a, "USR">>}]
                 /\ UNCHANGED <<ag, lease, prom, snap>>
            [] OTHER -> UNCHANGED <<ag, lease, prom, inbox, snap>>
    /\ UNCHANGED <<up, bound, link, world, hist>>

----------------------------------------------------------------------------
(* Effects.  Commit before launch: Dispatch reads only committed promises. *)
Dispatch(p) ==
    /\ up /\ prom[p].kind = "effect" /\ prom[p].inv = "queued" /\ prom[p].st = "pending"
    /\ ag[prom[p].owner].life \notin Terminal
    /\ LET e == prom[p].e IN
       IF Need(e) <= Allow(prom[p].owner)
         THEN /\ prom' = [prom EXCEPT ![p].inv = "running", ![p].ep = @ + 1, ![p].ver = link[e]]
              /\ ew' = ew \cup {[p |-> p, ep |-> prom[p].ep + 1]}
              /\ launched' = launched \cup {<<p, e, link[e]>>}
         ELSE /\ prom' = [prom EXCEPT ![p].st = "fail", ![p].how = "denied", ![p].inv = "denied"]
              /\ UNCHANGED <<ew, launched>>
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, erep,
                   sent, commits, consumed, runs, faults, reported>>

(* The outside world executes the effect.  A deduplicated effect carries   *)
(* the pid as its idempotency key, so the provider applies it once.        *)
RunEffect(w) ==
    LET p == w.p IN
    /\ w \in ew
    /\ ew' = ew \ {w}
    /\ runs' = p :> (IF PolicyOf(prom[p].e) = "deduplicated" /\ Runs(p) > 0
                       THEN Runs(p) ELSE Runs(p) + 1) @@ runs
    /\ \E res \in {"ok", "fail"} : erep' = erep \cup {[p |-> p, ep |-> w.ep, r |-> res]}
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, aw, rep,
                   sent, commits, launched, consumed, faults, reported>>

(* The engine receives an effect report.  One of the current invocation    *)
(* epoch is always recorded in the journal, even after the promise was     *)
(* cancelled or the agent ended (after_cancel); it settles the promise     *)
(* only while the agent still waits on it.  Other reports are dropped.     *)
ReceiveEReport(r) ==
    LET p    == r.p
        cur  == r.ep = prom[p].ep /\ prom[p].inv \in LiveInv
        pend == prom[p].st = "pending"
    IN
    /\ up /\ r \in erep
    /\ prom' = IF cur
                 THEN [prom EXCEPT ![p].inv = IF prom[p].inv \in {"cancel_req", "cancelled"}
                                               THEN "after_cancel" ELSE "done_" \o r.r,
                                   ![p].st  = IF pend THEN r.r ELSE @,
                                   ![p].how = IF pend THEN "report" ELSE @]
                 ELSE prom
    /\ reported' = IF r.ep = prom[p].ep THEN reported \cup {<<p, r.ep>>} ELSE reported
    /\ Consume(erep, r)
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, ew,
                   sent, commits, launched, consumed, runs>>

(* The engine gives up on the current invocation.  Non-repeatable: Unknown *)
(* (observed by the agent as unknown when ObserveUnknown).  Repeatable:    *)
(* retry, or cancelled if cancellation was requested.  zombie: the worker  *)
(* may still run it later.                                                 *)
GiveUp(p, zombie) ==
    LET nr  == PolicyOf(prom[p].e) = "non_repeatable"
        nx  == IF nr THEN "unknown" ELSE IF prom[p].inv = "cancel_req" THEN "cancelled" ELSE "retry"
        obs == ObserveUnknown /\ nx = "unknown" /\ prom[p].st = "pending"
    IN  /\ prom' = [prom EXCEPT ![p].inv = nx,
                                ![p].st  = IF obs THEN "unknown" ELSE @,
                                ![p].how = IF obs THEN "unknown" ELSE @]
        /\ ew' = IF zombie THEN ew ELSE {w \in ew : w.p # p}

LostInvocation(p) ==
    /\ prom[p].inv \in {"running", "cancel_req"}
    /\ ~\E w \in ew : w.p = p /\ w.ep = prom[p].ep
    /\ ~\E r \in erep : r.p = p /\ r.ep = prom[p].ep

(* Recovery: the invocation lease times out after the work is gone. *)
RecoverEffect(p) ==
    /\ up /\ LostInvocation(p)
    /\ GiveUp(p, TRUE)
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, erep, hist>>

(* Fault: the engine declares a live or crashed effect worker lost. *)
LoseEffectWorker(p) ==
    /\ up /\ CanFault("effect") /\ prom[p].inv \in {"running", "cancel_req"}
    /\ \E zombie \in BOOLEAN : GiveUp(p, zombie)
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, erep,
                   sent, commits, launched, consumed, runs, reported>>

(* Only repeatable effects are retried automatically, and only while the   *)
(* agent still waits on them.                                              *)
RetryEffect(p) ==
    /\ up /\ ag[prom[p].owner].life \notin Terminal
    /\ prom[p].inv = "retry" /\ prom[p].st = "pending"
    /\ prom' = [prom EXCEPT ![p].inv = "running", ![p].ep = @ + 1]
    /\ ew' = ew \cup {[p |-> p, ep |-> prom[p].ep + 1]}
    /\ launched' = launched \cup {<<p, prom[p].e, prom[p].ver>>}
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, erep,
                   sent, commits, consumed, runs, faults, reported>>

(* Resolve an Unknown by asking the provider whether it ran.  The journal  *)
(* always learns the answer; the promise takes it only if still pending.   *)
(* Concluding "did not run" fences the key, so a zombie can no longer      *)
(* apply it.                                                               *)
ReconcileEffect(p) ==
    /\ up /\ prom[p].inv = "unknown"
    /\ LET pend == prom[p].st = "pending" IN
       IF Runs(p) > 0
         THEN /\ prom' = [prom EXCEPT ![p].inv = "done_ok",
                                      ![p].st  = IF pend THEN "ok" ELSE @,
                                      ![p].how = IF pend THEN "reconciled" ELSE @]
              /\ UNCHANGED ew
         ELSE /\ prom' = [prom EXCEPT ![p].inv = "absent",
                                      ![p].st  = IF pend THEN "fail" ELSE @,
                                      ![p].how = IF pend THEN "absent" ELSE @]
              /\ ew' = {w \in ew : w.p # p}
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, aw, rep, erep, hist>>

TimerFire(p) ==
    /\ up /\ prom[p].kind = "timer" /\ prom[p].st = "pending"
    /\ prom' = [prom EXCEPT ![p].st = "ok", ![p].how = "fired"]
    /\ UNCHANGED <<up, ag, lease, snap, bound, inbox, sigq, link, world, hist>>

----------------------------------------------------------------------------
(* Agent attempt loss and recovery, engine crash.                          *)

(* Recovery: the lease times out after the attempt is really gone. *)
TimeoutLease(a) ==
    /\ up /\ lease[a].held
    /\ ~\E w \in aw : w.a = a /\ w.ep = lease[a].ep
    /\ ~\E r \in rep : r.a = a /\ r.ep = lease[a].ep /\ r.k = ag[a].step
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ UNCHANGED <<up, ag, snap, prom, bound, inbox, sigq, link, world, hist>>

(* Fault: the lease expires while the worker is still alive (slow worker). *)
ExpireLease(a) ==
    /\ up /\ CanFault("lease") /\ lease[a].held
    /\ lease' = [lease EXCEPT ![a].held = FALSE]
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, ag, snap, prom, bound, inbox, sigq, link, world,
                   sent, commits, launched, consumed, runs, reported>>

(* Fault: an agent worker crashes before reporting. *)
LoseAgentWorker(w) ==
    /\ CanFault("worker") /\ w \in aw
    /\ aw' = aw \ {w}
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, rep, ew, erep,
                   sent, commits, launched, consumed, runs, reported>>

(* Fault: a handler result or an effect report is lost on the way. *)
DropReport(r) ==
    /\ CanFault("report") /\ r \in rep
    /\ rep' = rep \ {r}
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, aw, ew, erep,
                   sent, commits, launched, consumed, runs, reported>>

DropEReport(r) ==
    /\ CanFault("report") /\ r \in erep
    /\ erep' = erep \ {r}
    /\ faults' = faults + 1
    /\ UNCHANGED <<up, ag, lease, snap, prom, bound, inbox, sigq, link, aw, rep, ew,
                   sent, commits, launched, consumed, runs, reported>>

(* Fault: the engine crashes; the store survives, leases are lost. *)
CrashEngine ==
    /\ up /\ CanFault("engine")
    /\ up' = FALSE
    /\ lease' = [a \in Agents |-> [lease[a] EXCEPT !.held = FALSE]]
    /\ faults' = faults + 1
    /\ UNCHANGED <<ag, snap, prom, bound, inbox, sigq, link, world,
                   sent, commits, launched, consumed, runs, reported>>

RecoverEngine ==
    /\ ~up /\ up' = TRUE
    /\ UNCHANGED <<ag, lease, snap, prom, bound, inbox, sigq, link, world, hist>>

----------------------------------------------------------------------------
(* At rest: every agent has ended, reached the step bound, is stopped, or  *)
(* waits for a message nobody has sent.  Any other state with no enabled   *)
(* step is a deadlock, which TLC reports.                                  *)
(* An agent joined on a child that is itself at rest waits by design: STOP *)
(* is not propagated, so a parent of a stopped child waits for CONT.       *)
RECURSIVE Idle(_, _)
Idle(a, n) ==
    \/ ag[a].life \in Terminal \cup {"absent", "stopped"}
    \/ ag[a].step = MaxStep
    \/ ag[a].life = "active" /\ JoinOf(ag[a].st).kind = "Message" /\ inbox[a] = {}
    \/ /\ n > 0 /\ ag[a].life = "active" /\ ~JoinReady(a)
       /\ \E p \in TPids(a, ag[a].st) :
            p \in DOMAIN prom /\ prom[p].kind = "child" /\ ~IsSet(p) /\ Idle(prom[p].child, n - 1)

AtRest(a) == Idle(a, Cardinality(Agents))

Rest ==
    /\ up /\ \A a \in Agents : AtRest(a) /\ sigq[a] = <<>>
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Agents :
         \/ FreezeSnapshot(a) \/ AcquireLease(a) \/ TimeoutLease(a) \/ ExpireLease(a)
         \/ CancelOwned(a) \/ FinishAgent(a) \/ ApplySignal(a)
         \/ \E sg \in Signals : ReceiveSignal(a, sg)
    \/ \E w \in aw : ExecuteHandler(w) \/ LoseAgentWorker(w)
    \/ \E r \in rep : Commit(r) \/ RejectReport(r) \/ DropReport(r)
    \/ \E p \in DOMAIN prom :
         \/ Dispatch(p) \/ RecoverEffect(p) \/ LoseEffectWorker(p) \/ RetryEffect(p)
         \/ ReconcileEffect(p) \/ TimerFire(p)
    \/ \E w \in ew : RunEffect(w)
    \/ \E r \in erep : ReceiveEReport(r) \/ DropEReport(r)
    \/ CrashEngine \/ RecoverEngine \/ Rest

(* Safety is checked without fairness. *)
Spec == Init /\ [][Next]_vars

----------------------------------------------------------------------------
(* Safety properties (invariants: true in every reachable state).          *)

TypeOK ==
    /\ up \in BOOLEAN
    /\ \A a \in Agents : /\ ag[a].life \in Lives /\ ag[a].st \in States
                         /\ ag[a].step \in 0..MaxStep /\ ag[a].ctx \in Ctxs
    /\ \A p \in DOMAIN prom : /\ prom[p].st \in Pending \cup Settled /\ prom[p].inv \in InvSt
                              /\ prom[p].kind \in {"effect", "child", "timer"}
                              /\ prom[p].owner = p[1]
    /\ faults \in 0..MaxFaults

(* One position per agent and at most one attempt that can still commit   *)
(* it: a live task of the current lease, or a report the engine would      *)
(* accept.                                                                  *)
SingleState ==
    \A a \in Agents :
        Cardinality({w \in aw : w.a = a /\ w.ep = lease[a].ep /\ lease[a].held})
          + Cardinality({r \in rep : r.a = a /\ ~StaleReport(r)}) <= 1

CommitsOf(a) == {c \in commits : c.a = a}

(* Every commit takes a declared outcome and follows the graph's edges. *)
ValidTransition ==
    \A c \in commits :
        /\ c.o \in Outcomes(c.s)
        /\ c.k = 0 => c.s = StartOf(c.a)
        /\ c.k > 0 => \E d \in CommitsOf(c.a) : d.k = c.k - 1 /\ Target(d.s, d.o) = c.s

(* One commit per (agent, step); steps are dense. *)
UniqueCommit ==
    /\ \A c, d \in commits : c.a = d.a /\ c.k = d.k => c = d
    /\ \A a \in Agents : {c.k : c \in CommitsOf(a)} = 0..(ag[a].step - 1)

(* Only the current lease holder's attempt commits. *)
LeaseFencing == \A c \in commits : c.held /\ c.ep = c.lep

(* Commit before launch: everything launched is a committed intent. *)
NoPhantomEffect == \A x \in launched : x[1] \in DOMAIN prom /\ prom[x[1]].e = x[2]

(* Every committed transition's intents are in the store. *)
NoLostIntent == \A c \in commits : \A it \in Items(c.a, c.k, c.s, c.o) : it.p \in DOMAIN prom

(* A sent message is queued, in the inbox, or consumed by a commit. *)
NoLostMessage ==
    \A a \in Agents : <<a, "USR">> \in sent =>
        \/ \E i \in 1..Len(sigq[a]) : sigq[a][i] = "USR"
        \/ <<a, "USR">> \in inbox[a]
        \/ consumed[<<a, "USR">>] > 0

NoDuplicateConsumption == \A m \in Msgs : consumed[m] <= 1

(* The handler saw the snapshot frozen for its step. *)
CommitUsesFrozenSnapshot == \A c \in commits : c.sn = c.snap

(* A live child has a live owner, and its spawn promise is open. *)
ChildOwnership ==
    \A c \in Agents :
        ag[c].life \in {"active", "stopped", "terminating"} /\ ag[c].pp # NOPID =>
            /\ ag[Parent(c)].life \notin Terminal
            /\ prom[ag[c].pp].st \notin Settled
            /\ prom[ag[c].pp].child = c

(* The linker's pinned version is the version every launch uses. *)
BindingStability == \A x \in launched : x[3] = link[x[2]]

(* An effect runs only with authority its owner and every ancestor hold. *)
ResourceAuthority ==
    \A x \in launched :
        LET o == prom[x[1]].owner IN
        /\ Need(x[2]) <= Allow(o)
        /\ \A b \in Anc(o, Cardinality(Agents)) : Allow(o) <= Allow(b)

(* An effect result (reported or reconciled, observed or journaled) comes *)
(* from an execution.                                                      *)
ResultIntegrity ==
    \A p \in DOMAIN prom :
        /\ prom[p].kind = "effect" /\ prom[p].how \in {"report", "reconciled"} => Runs(p) >= 1
        /\ prom[p].inv \in {"done_ok", "done_fail", "after_cancel"} => Runs(p) >= 1

(* The outside world applies a deduplicated or non-repeatable effect at   *)
(* most once, whatever crashes, retries and duplicates happen.            *)
AtMostOnce ==
    \A p \in DOMAIN prom :
        prom[p].kind = "effect" /\ PolicyOf(prom[p].e) \in {"deduplicated", "non_repeatable"}
            => Runs(p) <= 1

(* A non-repeatable effect is invoked once (one epoch) at most. *)
NoAutoRerun ==
    \A p \in DOMAIN prom :
        prom[p].kind = "effect" /\ PolicyOf(prom[p].e) = "non_repeatable" => prom[p].ep <= 1

(* Reconciling an Unknown as "did not run" is true and stays true. *)
ReconcileTruth == \A p \in DOMAIN prom : prom[p].inv = "absent" => Runs(p) = 0

(* Every report of the current invocation the engine received is in the    *)
(* journal, also after cancellation and after the agent ended.             *)
LateResultRecorded ==
    \A x \in reported : prom[x[1]].inv \in {"done_ok", "done_fail", "after_cancel"}

(* Cancellation never erases a launched non-repeatable invocation: it stays *)
(* asked-to-stop, Unknown or finished, never "cancelled".                   *)
NoForgottenInvocation ==
    \A p \in DOMAIN prom :
        prom[p].kind = "effect" /\ PolicyOf(prom[p].e) = "non_repeatable" /\ prom[p].ep >= 1
            => prom[p].inv # "cancelled"

(* Observing Unknown: with ObserveUnknown an agent never waits on an       *)
(* Unknown invocation; without it, an agent never sees "unknown".          *)
UnknownSemantics ==
    \A p \in DOMAIN prom :
        IF ObserveUnknown THEN prom[p].inv = "unknown" => prom[p].st # "pending"
        ELSE prom[p].st # "unknown"

----------------------------------------------------------------------------
(* Action properties ([][A]_vars: every step satisfies A).                 *)

(* The step, the context and the transition's intents change together. *)
ContextAtomicity ==
    [][\A a \in Agents : ag'[a].step # ag[a].step =>
         /\ ag'[a].step = ag[a].step + 1
         /\ \E c \in commits' \ commits :
              /\ c.a = a /\ c.k = ag[a].step
              /\ \A it \in Items(a, c.k, c.s, c.o) : it.p \in DOMAIN prom']_vars

(* A settled promise never changes. *)
PromiseIntegrity ==
    [][\A p \in DOMAIN prom : prom[p].st \in Settled =>
         p \in DOMAIN prom' /\ prom'[p].st = prom[p].st /\ prom'[p].how = prom[p].how]_vars

(* A frozen snapshot is not recomputed within its step. *)
JoinStability ==
    [][\A a \in Agents : snap[a] # NOSNAP /\ snap'[a] # NOSNAP => snap'[a] = snap[a]]_vars

(* A terminated agent never moves, and nothing new is created for it. *)
TerminalIsolation ==
    [][\A a \in Agents : ag[a].life \in Terminal =>
         /\ ag'[a] = ag[a]
         /\ \A p \in DOMAIN prom' \ DOMAIN prom : prom'[p].owner # a]_vars

LinkPinned == [][link' = link]_vars

----------------------------------------------------------------------------
(* Refinement: this machine implements the abstract kernel of              *)
(* Refinement.tla under the mapping below (pending, running, retry and     *)
(* unknown are all "open" to the kernel).                                  *)
AbsSt(x) == IF x \in Settled THEN x ELSE "open"
K == INSTANCE Refinement WITH
        kAg    <- [a \in Agents |-> [life |-> ag[a].life, st |-> ag[a].st,
                                     step |-> ag[a].step, ctx |-> ag[a].ctx]],
        kProm  <- [p \in DOMAIN prom |-> [owner |-> prom[p].owner, kind |-> prom[p].kind,
                                          child |-> prom[p].child, st |-> AbsSt(prom[p].st)]],
        kBound <- bound,
        kInbox <- inbox
Refines == K!Spec

=============================================================================
