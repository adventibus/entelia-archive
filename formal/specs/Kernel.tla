------------------------------ MODULE Kernel ------------------------------
(***************************************************************************)
(* The kernel: what a correct execution is.                                *)
(*                                                                         *)
(* An ideal machine with no workers, network, store, leases or failures    *)
(* of its own.  Every step is one of six atomic actions:                   *)
(*                                                                         *)
(*   AgentTransition(a, tr, c, M, N, X, m)  agent a commits transition tr  *)
(*         (a target and ONE action) with next context c, consuming the    *)
(*         messages M, with N items per list entry and arguments X, its    *)
(*         joins evaluated on the view of resolutions numbered <= m        *)
(*   FaultAgent(a)            a's handler failed: a waits for an operator  *)
(*   ResolvePromise(p, v, x)  an effect or timer promise resolves          *)
(*   DeliverSignal(a, g)      signal g is queued for agent a               *)
(*   ApplySignal(a)           the oldest queued signal of a applies        *)
(*   TerminateAgent(a)        a terminating agent that owns nothing open   *)
(*                            ends                                         *)
(*                                                                         *)
(* There is no readiness in the kernel: an active agent may commit any     *)
(* transition its state declares.  When it runs is the engine's business   *)
(* (activation, Engine.tla); what it may do once it runs is the kernel's.  *)
(*                                                                         *)
(* Every event concerning an agent takes the next number of its event      *)
(* sequence seq[a]: entering a state (a commit, the start, CONT), a        *)
(* resolution of one of its promises, a message reaching its inbox.  A     *)
(* resolution keeps its number (rs); "earliest" in a join means the        *)
(* smallest number.                                                        *)
(***************************************************************************)
EXTENDS Graph, TLC

CONSTANTS
    Signals,     \* signal kinds the environment may send: subset of SigKinds
    MaxSignals   \* bound on signals the environment sends in one run (model bound)

(***************************************************************************)
(* State.  All of it is durable; none is derived.                          *)
(*                                                                         *)
(* agent[a]  [life, st, step, ctx, pp, how]                                *)
(*           life: absent, active, stopped, faulted, terminating, done,    *)
(*           killed.  pp: the spawn promise in the parent (NOPID for a     *)
(*           root).  how: why a terminating agent ends: "finish", "fail"   *)
(*           (its own transition) or "signal" (TERM).                      *)
(* prom[p]   [kind, owner, label, e, child, args, ost, obs, val, rs,       *)
(*           joined]: created only by AgentTransition.  ost: the state     *)
(*           whose transition created it (its step is p[2]).  obs: the     *)
(*           resolution (pending, then ok, fail, unknown or cancelled,     *)
(*           final), val its value, rs its event number (0 while pending). *)
(*           joined: {} or {k}, k the step whose transition joined it.     *)
(* lab[a][l] the promises in label l (membership; never deletes a promise) *)
(* inbox[a], sigq[a], nsig: messages, queued signals, signals sent         *)
(* seq[a]    a's event sequence                                            *)
(* log, mail, stops: verification history; never read by an action        *)
(***************************************************************************)
VARIABLES agent, prom, lab, inbox, sigq, nsig, seq, log, mail, stops

kvars == <<agent, prom, lab, inbox, sigq, nsig, seq, log, mail, stops>>

SigKinds == {"STOP", "CONT", "TERM", "KILL", "USR"}
Settled  == {"ok", "fail", "unknown", "cancelled"}
Terminal == {"done", "killed"}
Live     == {"active", "stopped", "faulted", "terminating"}
Lives    == {"absent"} \cup Live \cup Terminal
NOPID    == <<>>
NOMSG    == <<>>
CtxInit  == CHOOSE c \in Ctxs : TRUE

----------------------------------------------------------------------------
(* Promises and selections. *)
IsSet(p)  == prom[p].obs \in Settled
Owned(a)  == {p \in DOMAIN prom : prom[p].owner = a}
Open(a)   == {p \in Owned(a) : ~IsSet(p)}
Parent(c) == IF agent[c].pp = NOPID THEN NONE ELSE agent[c].pp[1]
RECURSIVE Anc(_, _)
Anc(c, n) == IF n = 0 \/ Parent(c) = NONE THEN {} ELSE {Parent(c)} \cup Anc(Parent(c), n - 1)
Desc(a)   == {c \in Agents : a \in Anc(c, Cardinality(Agents))}

Select(a, s) ==
    {p \in lab[a][s.label] :
        /\ s.kind = "any" \/ prom[p].kind = s.kind
        /\ s.joined = "any" \/ (s.joined = "unjoined") = (prom[p].joined = {})}

(* The view of a run frozen at event number m: what had resolved by then. *)
SetAt(p, m) == IsSet(p) /\ prom[p].rs <= m
OkAt(p, m)  == SetAt(p, m) /\ prom[p].obs = "ok"

(* Resolution order: by event number, then by id (several promises can     *)
(* resolve in one event, e.g. a cancellation).                             *)
Before(p, q) == \/ prom[p].rs < prom[q].rs
                \/ prom[p].rs = prom[q].rs /\ p[2] < q[2]
                \/ prom[p].rs = prom[q].rs /\ p[2] = q[2] /\ p[3] < q[3]
Earliest(P, n) == {p \in P : Cardinality({q \in P : Before(q, p)}) < n}

(* The join rules (docs/plans/0.0.5.md §1.1), on the view at m. *)
RuleHolds(a, r, m) ==
    LET S == Select(a, r.sel) IN
    CASE r.op = "all"    -> \A p \in S : SetAt(p, m)
      [] r.op = "any"    -> \E p \in S : SetAt(p, m)
      [] r.op = "first"  -> \E p \in S : OkAt(p, m)
      [] r.op = "quorum" -> Cardinality({p \in S : OkAt(p, m)}) >= r.q
RuleTakes(a, r, m) ==
    LET S == Select(a, r.sel) IN
    CASE r.op = "all"    -> S
      [] r.op = "any"    -> {p \in S : SetAt(p, m)}
      [] r.op = "first"  -> Earliest({p \in S : OkAt(p, m)}, 1)
      [] r.op = "quorum" -> Earliest({p \in S : OkAt(p, m)}, r.q)
CondHolds(a, c, m) ==
    IF c.comb = "and" THEN \A r \in c.rules : RuleHolds(a, r, m) ELSE \E r \in c.rules : RuleHolds(a, r, m)
CondTakes(a, c, m) == UNION {RuleTakes(a, r, m) : r \in {x \in c.rules : RuleHolds(a, x, m)}}

(* The views worth distinguishing: before any resolution, and at each     *)
(* resolution.  Norm(a, m) is the view a snapshot frozen at m sees.        *)
RsVals(a)  == {0} \cup {prom[p].rs : p \in {q \in Owned(a) : IsSet(q)}}
Views(a)   == RsVals(a)
Norm(a, m) == CHOOSE v \in RsVals(a) : v <= m /\ \A w \in RsVals(a) : w <= m => w <= v

(* What a join records: what its rule takes on the view, minus what the    *)
(* agent joined before (an empty record is allowed: All over nothing       *)
(* holds).  Members(a, c): each rule's selection, kept in the log so the   *)
(* rule can be re-evaluated later, after drops.                            *)
Members(a, c) == [r \in c.rules |-> Select(a, r.sel)]

(* Signals a step enqueues, in a fixed order. *)
SigOrder(g) == CASE g = "STOP" -> 1 [] g = "CONT" -> 2 [] g = "TERM" -> 3 [] g = "KILL" -> 4 [] OTHER -> 5
EnqKinds(q, ks) == q \o [i \in 1..Cardinality(ks) |->
                           [k |-> CHOOSE x \in ks : Cardinality({y \in ks : SigOrder(y) < SigOrder(x)}) = i - 1,
                            m |-> NOMSG]]

(* Cancelling: an effect or timer resolves cancelled at once; a child      *)
(* promise stays pending and the child is sent TERM.                       *)
Cancelled(r, n) == IF r.kind = "child" THEN r ELSE [r EXCEPT !.obs = "cancelled", !.rs = n]
TermTargets(P)  == {prom[p].child : p \in {q \in P : prom[q].kind = "child" /\ prom[q].child # NONE}}

(* Bump the event sequence of the agents in A. *)
Bump(A) == [x \in Agents |-> IF x \in A THEN seq[x] + 1 ELSE seq[x]]

----------------------------------------------------------------------------
KInit ==
    /\ agent = [a \in Agents |-> [life |-> IF a \in Roots THEN "active" ELSE "absent",
                                  st |-> StartOf(a), step |-> 0, ctx |-> CtxInit,
                                  pp |-> NOPID, how |-> "none"]]
    /\ prom  = [p \in {} |-> NONE]
    /\ lab   = [a \in Agents |-> [l \in Labels |-> {}]]
    /\ inbox = [a \in Agents |-> {}]
    /\ sigq  = [a \in Agents |-> <<>>]
    /\ nsig  = 0
    /\ seq   = [a \in Agents |-> IF a \in Roots THEN 1 ELSE 0]   \* the start is an entry event
    /\ log   = {}
    /\ mail  = {}
    /\ stops = [a \in Agents |-> 0]

ArgChoices(its) == [{it.p : it \in {x \in its : x.kind = "effect"}} -> Args]

(* AgentTransition.  Pre: a is active, below the step bound; tr is a shape *)
(* its state allows; c a context; M messages of its inbox (those the       *)
(* handler consumes; any subset, possibly none); N the item counts within  *)
(* the declared bounds; X the arguments of every effect item; m a view of  *)
(* a's resolutions (the snapshot the handler saw), on which a join's       *)
(* condition must hold.  In one atomic step: the context, state and step   *)
(* move; the action applies; M is consumed; a enters its next state (an    *)
(* event).                                                                 *)
AgentTransition(a, tr, c, M, N, X, m) ==
    LET k   == agent[a].step
        s   == agent[a].st
        act == tr.act
        n1  == seq[a] + 1                                  \* this commit's event number
        its == Items(a, k, act, N)
        ids == {it.p : it \in its}
        ItOf(p)  == CHOOSE it \in its : it.p = p
        Kid(p)   == ChildFor(p)
        Spawned  == {p \in ids : ItOf(p).kind = "child" /\ Kid(p) # NONE /\ agent[Kid(p)].life = "absent"}
        Refused  == {p \in ids : ItOf(p).kind = "child"} \ Spawned
        kids     == {Kid(p) : p \in Spawned}
        New(p)   == [kind |-> ItOf(p).kind, owner |-> a, label |-> act.label, e |-> ItOf(p).e,
                     child |-> IF p \in Spawned THEN Kid(p) ELSE NONE,
                     args |-> IF p \in DOMAIN X THEN X[p] ELSE NONE, ost |-> s,
                     obs |-> IF p \in Refused THEN "fail" ELSE "pending", val |-> NONE,
                     rs |-> IF p \in Refused THEN n1 ELSE 0, joined |-> {}]
        J        == IF act.k = "join" THEN CondTakes(a, act.cond, m) \ {p \in Owned(a) : prom[p].joined # {}} ELSE {}
        Chosen   == IF act.k \in {"cancel", "signal", "drop"} THEN Select(a, act.sel) ELSE {}
        Cnl      == IF act.k = "cancel" THEN {p \in Chosen : ~IsSet(p)}
                    ELSE IF act.k \in {"finish", "fail"} THEN {p \in Open(a) : prom[p].kind = "timer"}
                    ELSE {}
        SigTo(x) == (IF act.k = "signal" /\ x \in {prom[p].child : p \in Chosen} THEN {act.sig} ELSE {})
                    \cup (IF x \in TermTargets(Cnl) THEN {"TERM"} ELSE {})
        final    == act.k \in {"finish", "fail"}
    IN
    /\ agent[a].life = "active" /\ k < MaxStep
    /\ tr \in Trans(s) /\ c \in Ctxs /\ M \subseteq inbox[a]
    /\ N \in CountChoices(act) /\ X \in ArgChoices(its) /\ m \in Views(a)
    /\ act.k = "join" => CondHolds(a, act.cond, m)
    /\ prom' = [p \in DOMAIN prom \cup ids |->
                  IF p \in ids THEN New(p)
                  ELSE IF p \in Cnl THEN Cancelled(prom[p], n1)
                  ELSE IF p \in J THEN [prom[p] EXCEPT !.joined = {k}]
                  ELSE prom[p]]
    /\ agent' = [x \in Agents |->
                   IF x = a THEN [agent[a] EXCEPT !.life = IF final THEN "terminating" ELSE "active",
                                                  !.how  = IF final THEN act.k ELSE @,
                                                  !.st   = IF final THEN s ELSE tr.to,
                                                  !.step = k + 1, !.ctx = c]
                   ELSE IF x \in kids THEN [agent[x] EXCEPT !.life = "active",
                                                            !.pp = CHOOSE p \in Spawned : Kid(p) = x]
                   ELSE agent[x]]
    /\ lab' = [lab EXCEPT ![a] = [l \in Labels |->
                 IF act.k \in {"emit", "spawn"} /\ l = act.label THEN @[l] \cup ids
                 ELSE IF act.k = "drop" THEN @[l] \ Chosen
                 ELSE @[l]]]
    /\ sigq'  = [x \in Agents |-> EnqKinds(sigq[x], SigTo(x))]
    /\ inbox' = [inbox EXCEPT ![a] = @ \ M]
    /\ seq'   = Bump({a} \cup kids)
    /\ log'   = log \cup {[a |-> a, k |-> k, s |-> s, to |-> tr.to, act |-> act, ctx |-> c, msgs |-> M,
                           args |-> X, ids |-> ids, joined |-> J, m |-> m,
                           members |-> IF act.k = "join" THEN Members(a, act.cond) ELSE <<>>,
                           taken |-> IF act.k = "join" THEN CondTakes(a, act.cond, m) ELSE {}]}
    /\ UNCHANGED <<nsig, mail, stops>>

(* FaultAgent.  a's handler raised, or returned something its state does   *)
(* not allow.  Nothing commits; a waits for an operator (CONT: run the     *)
(* step again; TERM, KILL).                                                *)
FaultAgent(a) ==
    /\ agent[a].life = "active" /\ agent[a].step < MaxStep
    /\ agent' = [agent EXCEPT ![a].life = "faulted"]
    /\ UNCHANGED <<prom, lab, inbox, sigq, nsig, seq, log, mail, stops>>

(* ResolvePromise.  An open effect resolves ok with a value, or fail or    *)
(* unknown; an open timer resolves ok.  An event for its owner.            *)
ResolvePromise(p, v, x) ==
    /\ p \in DOMAIN prom /\ prom[p].obs = "pending"
    /\ \/ prom[p].kind = "effect" /\ v = "ok" /\ x \in Vals
       \/ prom[p].kind = "effect" /\ v \in {"fail", "unknown"} /\ x = NONE
       \/ prom[p].kind = "timer" /\ v = "ok" /\ x = NONE
    /\ prom' = [prom EXCEPT ![p].obs = v, ![p].val = x, ![p].rs = seq[prom[p].owner] + 1]
    /\ seq'  = Bump({prom[p].owner})
    /\ UNCHANGED <<agent, lab, inbox, sigq, nsig, log, mail, stops>>

(* DeliverSignal.  The environment queues signal g for an agent that       *)
(* exists; USR carries a new message.                                      *)
DeliverSignal(a, g) ==
    /\ g \in Signals /\ nsig < MaxSignals /\ agent[a].life # "absent"
    /\ LET msg == IF g = "USR" THEN <<a, nsig>> ELSE NOMSG IN
       /\ sigq' = [sigq EXCEPT ![a] = Append(@, [k |-> g, m |-> msg])]
       /\ mail' = IF g = "USR" THEN mail \cup {msg} ELSE mail
    /\ nsig' = nsig + 1
    /\ UNCHANGED <<agent, prom, lab, inbox, seq, log, stops>>

(* ApplySignal.  The oldest queued signal of a applies:                    *)
(*   STOP  active -> stopped                                               *)
(*   CONT  stopped or faulted -> active (an entry event: a runs again)     *)
(*   TERM  active, stopped, faulted -> terminating (how: signal);          *)
(*         terminating -> terminating (how stays).  a's open effects and   *)
(*         timers are cancelled (an event), open children sent TERM        *)
(*   KILL  a and its live descendants end now; every open promise they own *)
(*         is cancelled, and the subtree root's spawn promise (an event    *)
(*         for its parent)                                                 *)
(*   USR   the message joins a's inbox (an event); also for an ended agent: *)
(*         the message is kept, never consumed                             *)
(* A signal that does not apply in a's life is dropped.                    *)
Kill(a) ==
    LET D   == {x \in {a} \cup Desc(a) : agent[x].life \in Live}
        own == {p \in DOMAIN prom : prom[p].owner \in D /\ ~IsSet(p)}
        top == {agent[x].pp : x \in {d \in D : agent[d].pp # NOPID /\ Parent(d) \notin D}}
        cut == own \cup {p \in top : ~IsSet(p)}
        par == {prom[p].owner : p \in cut}
    IN  /\ agent' = [x \in Agents |-> IF x \in D THEN [agent[x] EXCEPT !.life = "killed", !.how = "signal"]
                                     ELSE agent[x]]
        /\ prom' = [p \in DOMAIN prom |-> IF p \in cut
                      THEN [prom[p] EXCEPT !.obs = "cancelled", !.rs = seq[prom[p].owner] + 1] ELSE prom[p]]
        /\ seq' = Bump(par)
        /\ UNCHANGED <<inbox, lab>>

Term(a) ==
    LET P == Open(a) IN
    /\ agent' = [agent EXCEPT ![a].life = "terminating",
                              ![a].how = IF agent[a].life = "terminating" THEN @ ELSE "signal"]
    /\ prom'  = [p \in DOMAIN prom |-> IF p \in P THEN Cancelled(prom[p], seq[a] + 1) ELSE prom[p]]
    /\ seq'   = IF \E p \in P : prom[p].kind # "child" THEN Bump({a}) ELSE seq
    /\ UNCHANGED <<inbox, lab>>

ApplySignal(a) ==
    /\ sigq[a] # <<>>
    /\ LET h == Head(sigq[a]) L == agent[a].life
           term == h.k = "TERM" /\ L \in {"active", "stopped", "faulted", "terminating"}
           kids == IF term THEN TermTargets(Open(a)) ELSE {}
       IN  /\ sigq' = [x \in Agents |-> IF x = a THEN Tail(sigq[a])
                                       ELSE IF x \in kids THEN EnqKinds(sigq[x], {"TERM"}) ELSE sigq[x]]
           /\ stops' = IF h.k = "STOP" /\ L = "active" THEN [stops EXCEPT ![a] = @ + 1] ELSE stops
           /\ CASE h.k = "STOP" /\ L = "active" ->
                     agent' = [agent EXCEPT ![a].life = "stopped"] /\ UNCHANGED <<prom, inbox, seq, lab>>
                [] h.k = "CONT" /\ L \in {"stopped", "faulted"} ->
                     agent' = [agent EXCEPT ![a].life = "active"] /\ seq' = Bump({a})
                     /\ UNCHANGED <<prom, inbox, lab>>
                [] term -> Term(a)
                [] h.k = "KILL" /\ L \in Live -> Kill(a)
                [] h.k = "USR" ->
                     inbox' = [inbox EXCEPT ![a] = @ \cup {h.m}] /\ seq' = Bump({a})
                     /\ UNCHANGED <<agent, prom, lab>>
                [] OTHER -> UNCHANGED <<agent, prom, inbox, seq, lab>>
    /\ UNCHANGED <<nsig, log, mail>>

(* TerminateAgent.  A terminating agent that owns nothing open ends; its   *)
(* spawn promise in the parent resolves in the same step (an event for the *)
(* parent): ok with the final context as the result if it finished,        *)
(* fail if it failed, cancelled if it was terminated.                      *)
TerminateAgent(a) ==
    /\ agent[a].life = "terminating" /\ Open(a) = {}
    /\ agent' = [agent EXCEPT ![a].life = "done"]
    /\ LET pp == agent[a].pp
           how == agent[a].how
       IN  IF pp # NOPID /\ ~IsSet(pp)
             THEN /\ prom' = [prom EXCEPT ![pp].obs = CASE how = "finish" -> "ok" [] how = "fail" -> "fail"
                                                           [] OTHER -> "cancelled",
                                          ![pp].val = IF how = "finish" THEN agent[a].ctx ELSE NONE,
                                          ![pp].rs = seq[pp[1]] + 1]
                  /\ seq' = Bump({pp[1]})
             ELSE UNCHANGED <<prom, seq>>
    /\ UNCHANGED <<lab, inbox, sigq, nsig, log, mail, stops>>

----------------------------------------------------------------------------
(* At rest: nothing can happen without the environment.  An agent is idle  *)
(* when it has ended, is absent, stopped or faulted (an operator must act), *)
(* reached the model's step bound, or is terminating on children that are  *)
(* idle.  An active agent below the bound is never idle in the kernel (it  *)
(* may always commit); pending effects and timers may always resolve.      *)
RECURSIVE Idle(_, _)
Idle(a, n) ==
    \/ agent[a].life \in Terminal \cup {"absent", "stopped", "faulted"}
    \/ agent[a].life = "active" /\ agent[a].step = MaxStep
    \/ /\ n > 0 /\ agent[a].life \in {"active", "terminating"}
       /\ \A p \in Open(a) : prom[p].kind = "child" /\ prom[p].child # NONE /\ Idle(prom[p].child, n - 1)
       /\ agent[a].life = "terminating" \/ agent[a].step = MaxStep
AtRest == \A a \in Agents : Idle(a, Cardinality(Agents)) /\ sigq[a] = <<>>

Shapes(a) == Trans(agent[a].st)
KNext ==
    \/ \E a \in Agents :
         \/ \E tr \in Shapes(a), c \in Ctxs, M \in SUBSET inbox[a], m \in Views(a) :
              \E N \in CountChoices(tr.act) :
                \E X \in ArgChoices(Items(a, agent[a].step, tr.act, N)) : AgentTransition(a, tr, c, M, N, X, m)
         \/ FaultAgent(a) \/ ApplySignal(a) \/ TerminateAgent(a)
         \/ \E g \in Signals : DeliverSignal(a, g)
    \/ \E p \in DOMAIN prom : \E v \in {"ok", "fail", "unknown"}, x \in Vals \cup {NONE} : ResolvePromise(p, v, x)
    \/ AtRest /\ nsig = MaxSignals /\ UNCHANGED kvars

KSpec == KInit /\ [][KNext]_kvars

----------------------------------------------------------------------------
(* Guarantees of the kernel. *)

KTypeOK ==
    /\ \A a \in Agents : /\ agent[a].life \in Lives /\ agent[a].st \in States
                         /\ agent[a].step \in 0..MaxStep /\ agent[a].ctx \in Ctxs
                         /\ agent[a].how \in {"none", "finish", "fail", "signal"}
                         /\ seq[a] \in Nat
    /\ \A p \in DOMAIN prom : /\ prom[p].obs \in {"pending"} \cup Settled
                              /\ prom[p].kind \in {"effect", "child", "timer"}
                              /\ prom[p].owner = p[1]
                              /\ prom[p].kind = "effect" => prom[p].args \in Args
                              /\ prom[p].val \in Vals \cup Ctxs \cup {NONE}
                              /\ (prom[p].rs = 0) = (prom[p].obs = "pending")
                              /\ prom[p].rs <= seq[p[1]]
    /\ nsig \in 0..MaxSignals

LogOf(a) == {x \in log : x.a = a}

(* Every committed transition is a shape its state allows, one per step,   *)
(* steps dense from the entry state, each along a declared target.         *)
ValidTransition ==
    /\ \A x \in log : /\ [to |-> x.to, act |-> x.act] \in Trans(x.s)
                      /\ x.k = 0 => x.s = StartOf(x.a)
                      /\ x.k > 0 => \E y \in LogOf(x.a) : y.k = x.k - 1 /\ y.to = x.s
    /\ \A x, y \in log : x.a = y.a /\ x.k = y.k => x = y
    /\ \A a \in Agents : {x.k : x \in LogOf(a)} = 0..(agent[a].step - 1)

(* OneAction: every committed transition carries exactly one action kind   *)
(* within its state's declaration (WellFormed shapes).                     *)
OneAction == \A x \in log : x.act.k \in ActKinds /\ Within(x.s, [to |-> x.to, act |-> x.act])

(* Every promise was created by a committed transition of its owner, with  *)
(* that transition's arguments, label and origin state.                    *)
PromiseProvenance ==
    \A p \in DOMAIN prom :
        \E x \in log : /\ p \in x.ids /\ x.a = prom[p].owner /\ x.k = p[2] /\ x.s = prom[p].ost
                       /\ (p \in DOMAIN x.args => prom[p].args = x.args[p])
                       /\ prom[p].label = x.act.label

(* A label holds only its agent's own promises. *)
LabelIntegrity == \A a \in Agents, l \in Labels : \A p \in lab[a][l] : p \in Owned(a) /\ prom[p].label = l

(* Joins: a recorded join took exactly what its rule takes on the view the *)
(* handler saw, minus what was joined before; only owned promises; at most *)
(* once each.                                                              *)
JoinSound ==
    \A x \in log : x.act.k = "join" =>
        /\ x.joined \subseteq Owned(x.a)
        /\ \A p \in x.joined : prom[p].joined = {x.k}
JoinedByLog == \A p \in DOMAIN prom : prom[p].joined # {} =>
                  \E x \in LogOf(prom[p].owner) : {x.k} = prom[p].joined /\ x.act.k = "join" /\ p \in x.joined
(* Every joined promise had resolved by the view its join saw. *)
JoinOnResolved == \A x \in log : \A p \in x.joined : SetAt(p, x.m)

(* A live child has a live owner and an open spawn promise. *)
ChildOwnership ==
    \A c \in Agents :
        agent[c].life \in Live /\ agent[c].pp # NOPID =>
            /\ agent[Parent(c)].life \notin Terminal
            /\ ~IsSet(agent[c].pp) /\ prom[agent[c].pp].child = c

(* An ended agent owns nothing open; after finish or fail no timer is open. *)
EndedOwnsNothingOpen == \A a \in Agents : agent[a].life \in Terminal => Open(a) = {}
TimersEndWithAgent ==
    \A a \in Agents : agent[a].life \in {"terminating"} \cup Terminal =>
        \A p \in Open(a) : prom[p].kind # "timer"

(* A child's result reaches its parent as its ending says. *)
ChildResult ==
    \A c \in Agents : agent[c].life = "done" /\ agent[c].pp # NOPID =>
        prom[agent[c].pp].obs = CASE agent[c].how = "finish" -> "ok" [] agent[c].how = "fail" -> "fail"
                                     [] OTHER -> "cancelled"

(* A spawn starts exactly the child its promise id names, or is refused. *)
ChildPerSpawn ==
    \A p \in DOMAIN prom : prom[p].kind = "child" =>
        IF prom[p].child # NONE THEN prom[p].child = ChildFor(p) /\ agent[prom[p].child].pp = p
        ELSE prom[p].obs = "fail"

(* Ok resolutions of one agent are totally ordered by their numbers. *)
UniqueOkOrder ==
    \A p, q \in DOMAIN prom : p # q /\ p[1] = q[1] /\ prom[p].obs = "ok" /\ prom[q].obs = "ok"
                                => prom[p].rs # prom[q].rs

(* JoinRule, over history: re-evaluate each recorded join on the members  *)
(* and the view it recorded, from the (final) resolutions: the condition    *)
(* held, the rule took exactly what was recorded as taken, and what was    *)
(* joined is the taken set minus earlier joins.                            *)
(* An ordering defined independently of the kernel's Earliest/Before:     *)
(* repeatedly take the minimum by (rs, step, n).                           *)
LeqT(p, q) == \/ prom[p].rs < prom[q].rs
              \/ prom[p].rs = prom[q].rs /\ (p[2] < q[2] \/ (p[2] = q[2] /\ p[3] <= q[3]))
RECURSIVE Mins(_, _)
Mins(P, n) == IF n = 0 \/ P = {} THEN {}
              ELSE LET x == CHOOSE y \in P : \A z \in P : LeqT(y, z) IN {x} \cup Mins(P \ {x}, n - 1)
HoldsOn(r, S, m) ==
    CASE r.op = "all"    -> \A p \in S : SetAt(p, m)
      [] r.op = "any"    -> \E p \in S : SetAt(p, m)
      [] r.op = "first"  -> \E p \in S : OkAt(p, m)
      [] r.op = "quorum" -> Cardinality({p \in S : OkAt(p, m)}) >= r.q
TakesOn(r, S, m) ==
    CASE r.op = "all"    -> S
      [] r.op = "any"    -> {p \in S : SetAt(p, m)}
      [] r.op = "first"  -> Mins({p \in S : OkAt(p, m)}, 1)
      [] r.op = "quorum" -> Mins({p \in S : OkAt(p, m)}, r.q)
JoinRule ==
    \A x \in log : x.act.k = "join" =>
        LET c == x.act.cond
            H == {r \in c.rules : HoldsOn(r, x.members[r], x.m)}
        IN  /\ IF c.comb = "and" THEN H = c.rules ELSE H # {}
            /\ x.taken = UNION {TakesOn(r, x.members[r], x.m) : r \in H}
            /\ x.joined \subseteq x.taken
            /\ \A p \in x.taken \ x.joined : prom[p].joined # {} /\ \A j \in prom[p].joined : j < x.k

(* Messages: each sent message is queued, in the inbox, or consumed by     *)
(* exactly one transition; nothing else is consumed.                       *)
Consumed(msg) == {x \in log : msg \in x.msgs}
MessageIntegrity ==
    /\ \A msg \in mail :
         \/ \E i \in 1..Len(sigq[msg[1]]) : sigq[msg[1]][i].m = msg
         \/ msg \in inbox[msg[1]] /\ Consumed(msg) = {}
         \/ Cardinality(Consumed(msg)) = 1
    /\ \A x \in log : x.msgs \subseteq mail

KSafety == KTypeOK /\ ValidTransition /\ OneAction /\ PromiseProvenance /\ LabelIntegrity /\ JoinSound
           /\ JoinedByLog /\ JoinOnResolved /\ JoinRule /\ ChildOwnership /\ EndedOwnsNothingOpen
           /\ TimersEndWithAgent /\ ChildResult /\ ChildPerSpawn /\ UniqueOkOrder /\ MessageIntegrity

(* The context, state and step change only by a committed transition, to   *)
(* exactly what it recorded.                                               *)
ContextAtomicity ==
    [][\A a \in Agents :
         (agent'[a].ctx # agent[a].ctx \/ agent'[a].st # agent[a].st \/ agent'[a].step # agent[a].step) =>
            \E x \in log' \ log : x.a = a /\ x.k = agent[a].step /\ x.ctx = agent'[a].ctx
                                 /\ agent'[a].step = x.k + 1]_kvars

(* A resolution, its value and number never change; arguments, owner,      *)
(* label and origin never change; joined is set once, only by a commit of  *)
(* the owner.                                                              *)
ResolutionFinality ==
    [][\A p \in DOMAIN prom :
         /\ IsSet(p) => prom'[p].obs = prom[p].obs /\ prom'[p].val = prom[p].val /\ prom'[p].rs = prom[p].rs
         /\ prom'[p].args = prom[p].args /\ prom'[p].label = prom[p].label /\ prom'[p].ost = prom[p].ost]_kvars
NoDuplicateJoin ==
    [][\A p \in DOMAIN prom : prom[p].joined # {} => prom'[p].joined = prom[p].joined]_kvars
JoinAtomicity ==
    [][\A p \in DOMAIN prom : prom'[p].joined # prom[p].joined =>
         \E x \in log' \ log : x.a = prom[p].owner /\ p \in x.joined]_kvars

(* Labels change only by the agent's own commits. *)
LabelsByCommit == [][lab' # lab => log' # log]_kvars

(* The event sequence only grows. *)
SeqMonotonic == [][\A a \in Agents : seq'[a] >= seq[a]]_kvars

(* An ended agent never changes and gets no new promise. *)
TerminalIsolation ==
    [][\A a \in Agents : agent[a].life \in Terminal =>
         agent'[a] = agent[a] /\ \A p \in DOMAIN prom' \ DOMAIN prom : prom'[p].owner # a]_kvars

KActionSafety == ContextAtomicity /\ ResolutionFinality /\ NoDuplicateJoin /\ JoinAtomicity /\ SeqMonotonic
                 /\ TerminalIsolation /\ LabelsByCommit

=============================================================================
