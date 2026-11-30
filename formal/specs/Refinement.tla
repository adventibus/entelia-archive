----------------------------- MODULE Refinement -----------------------------
(***************************************************************************)
(* The abstract kernel: reduce(graph, execution, event) with no workers,   *)
(* leases, queues, crashes or effect epochs.  An agent moves only by a     *)
(* commit (KStep), which happens only when its join is ready, follows a    *)
(* declared edge, and in one step stores the context and creates every     *)
(* promise of the transition.  Everything else the world does (KEnv) can   *)
(* only settle open promises, change an agent's life along the allowed     *)
(* edges, and deliver messages.                                            *)
(*                                                                         *)
(* Execution.tla checks Refines == K!Spec: every behaviour of the full     *)
(* machine, with every fault, is a behaviour of this kernel.  Promise      *)
(* statuses pending, running, retry and unknown all map to "open".         *)
(* Follows docs/plans/execution-model.md section 11 (reduce).              *)
(***************************************************************************)
EXTENDS Graph

CONSTANT MaxStep

VARIABLES kAg, kProm, kBound, kInbox

kvars == <<kAg, kProm, kBound, kInbox>>

Settled  == {"ok", "fail", "cancelled", "unknown"}
Terminal == {"done", "killed"}

KSt(p)   == IF p \in DOMAIN kProm THEN kProm[p].st ELSE "open"
KOpen(p) == KSt(p) = "open"

KReady(a) ==
    LET s  == kAg[a].st
        J  == JoinOf(s)
        T  == UNION {kBound[a][b] : b \in J.targets}
        OK == {p \in T : KSt(p) = "ok"}
        Op == {p \in T : KOpen(p)}
        DL == IF J.dl = NONE THEN {} ELSE kBound[a][J.dl]
    IN  \/ \E p \in DL : KSt(p) = "ok"
        \/ CASE J.kind = "Ready"   -> TRUE
             [] J.kind = "All"     -> Op = {}
             [] J.kind = "Any"     -> Op # T
             [] J.kind = "First"   -> OK # {} \/ Op = {}
             [] J.kind = "Quorum"  -> Cardinality(OK) >= J.q \/ Cardinality(OK) + Cardinality(Op) < J.q
             [] J.kind = "Message" -> kInbox[a] # {}

KInit ==
    /\ kAg = [a \in Agents |-> [life |-> IF a \in Roots THEN "active" ELSE "absent",
                                st |-> StartOf(a), step |-> 0,
                                ctx |-> CHOOSE c \in Ctxs : TRUE]]
    /\ kProm = [p \in {} |-> NONE]
    /\ kBound = [a \in Agents |-> [b \in Binds |-> {}]]
    /\ kInbox = [a \in Agents |-> {}]

(* The commit: one atomic step of reduce(). *)
KStep(a, o, c, M) ==
    LET k   == kAg[a].step
        s   == kAg[a].st
        t   == Target(s, o)
        A   == Acts(s, o)
        its == Items(a, k, s, o)
        ids == {it.p : it \in its}
        ActOf(p) == (CHOOSE it \in its : it.p = p).act
        Kid(p)   == ChildFor(a, ActOf(p).bind)
        Spawned  == {p \in ids : ActOf(p).k = "spawn" /\ Kid(p) # NONE
                                 /\ kAg[Kid(p)].life = "absent"}
        Refused  == {p \in ids : ActOf(p).k = "spawn"} \ Spawned
        kids     == {Kid(p) : p \in Spawned}
        cancelP  == {p \in UNION {kBound[a][A[i].bind] : i \in {j \in 1..Len(A) : A[j].k = "cancel"}} :
                       p \in DOMAIN kProm /\ KOpen(p)}
    IN
    /\ kAg[a].life = "active" /\ k < MaxStep /\ KReady(a)
    /\ o \in Outcomes(s) /\ c \in Ctxs
    /\ IF JoinOf(s).kind = "Message" THEN M # {} /\ M \subseteq kInbox[a] ELSE M = {}
    /\ kProm' = [p \in DOMAIN kProm \cup ids |->
                   IF p \in ids
                     THEN [owner |-> a, kind |-> PromKind(ActOf(p)),
                           child |-> IF p \in Spawned THEN Kid(p) ELSE NONE,
                           st |-> IF p \in Refused THEN "fail" ELSE "open"]
                   ELSE IF p \in cancelP /\ kProm[p].kind # "child"
                     THEN [kProm[p] EXCEPT !.st = "cancelled"]
                   ELSE kProm[p]]
    /\ kAg' = [x \in Agents |->
                 IF x = a THEN [kAg[a] EXCEPT !.life = IF t = FIN THEN "terminating" ELSE "active",
                                              !.st   = IF t = FIN THEN s ELSE t,
                                              !.step = k + 1, !.ctx = c]
                 ELSE IF x \in kids THEN [kAg[x] EXCEPT !.life = "active"]
                 ELSE kAg[x]]
    /\ kBound' = [kBound EXCEPT ![a] = [b \in Binds |->
                    IF b \in BindsOf(s, o) THEN {it.p : it \in {x \in its : x.act.bind = b}}
                    ELSE kBound[a][b]]]
    /\ kInbox' = [kInbox EXCEPT ![a] = @ \ M]

(* Life edges the world may take outside a commit. *)
LifeEdge(l, m) ==
    \/ l = m
    \/ <<l, m>> \in {<<"active", "stopped">>, <<"stopped", "active">>,
                     <<"active", "terminating">>, <<"stopped", "terminating">>,
                     <<"terminating", "done">>}
    \/ l \notin Terminal \cup {"absent"} /\ m = "killed"

(* Everything that is not a commit. *)
KEnv ==
    /\ kBound' = kBound
    /\ DOMAIN kProm' = DOMAIN kProm
    /\ \A p \in DOMAIN kProm :
         \/ kProm'[p] = kProm[p]
         \/ KOpen(p) /\ \E v \in Settled : kProm'[p] = [kProm[p] EXCEPT !.st = v]
    /\ \A a \in Agents :
         /\ kAg'[a].st = kAg[a].st /\ kAg'[a].step = kAg[a].step /\ kAg'[a].ctx = kAg[a].ctx
         /\ LifeEdge(kAg[a].life, kAg'[a].life)
         /\ kInbox[a] \subseteq kInbox'[a]
         /\ kAg'[a].life = "done" /\ kAg[a].life # "done" =>
              \A p \in DOMAIN kProm' : kProm'[p].owner = a => kProm'[p].st # "open"

KNext ==
    \/ \E a \in Agents : \E M \in SUBSET kInbox[a] :
         \E o \in Outcomes(kAg[a].st), c \in Ctxs : KStep(a, o, c, M)
    \/ KEnv

Spec == KInit /\ [][KNext]_kvars

=============================================================================
