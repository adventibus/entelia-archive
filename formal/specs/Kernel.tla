------------------------------ MODULE Kernel ------------------------------
(***************************************************************************)
(* The kernel: what a correct execution is.                                *)
(*                                                                         *)
(* An ideal machine with no workers, network, store, leases or failures    *)
(* of its own.  Every step is one of six actions; each is atomic.          *)
(*                                                                         *)
(*   AgentTransition(a, o, c, M, X)  agent a takes outcome o with next     *)
(*                     context c, consuming messages M; X gives the        *)
(*                     arguments of each effect invocation it emits        *)
(*   FaultAgent(a)     a's handler failed (an exception or an invalid      *)
(*                     result): a waits for an operator; nothing commits   *)
(*   ResolvePromise(p, v, x)  an effect or timer promise settles to v      *)
(*                     with result value x                                 *)
(*   DeliverSignal(a, g)      signal g is queued for agent a               *)
(*   ApplySignal(a)    the oldest queued signal of a applies               *)
(*   TerminateAgent(a) a terminating agent whose promises have all         *)
(*                     settled ends                                        *)
(*                                                                         *)
(* The engine (Engine.tla) implements this machine: every engine step is   *)
(* one of these actions or changes none of these variables.                *)
(***************************************************************************)
EXTENDS Graph, TLC

CONSTANTS
    Signals,     \* signal kinds the environment may send: subset of SigKinds
    MaxSignals   \* bound on signals the environment sends in one run (model bound)

(***************************************************************************)
(* State.  All of it is durable (the store holds it); none is derived.     *)
(*                                                                         *)
(* agent[a]  [life, st, step, ctx, pp, how]                                *)
(*           life: absent, active, stopped, faulted, terminating, done,    *)
(*           killed.  st, step, ctx: the current state, the number of      *)
(*           committed transitions, the context; changed only by           *)
(*           AgentTransition.  pp: the spawn promise in the parent (NOPID  *)
(*           for a root).  how: why a terminating agent ends ("finish":    *)
(*           it reached FIN; "signal": TERM).                              *)
(* prom[p]   [kind, owner, bind, e, child, args, obs, val]                 *)
(*           created only by AgentTransition.  args: the arguments of an   *)
(*           effect invocation, fixed when its transition commits.  obs:   *)
(*           what the owner observes: pending, then ok, fail, unknown or   *)
(*           cancelled; val: the result value of an ok effect.  A settled  *)
(*           obs and its val never change.                                 *)
(* bound[a]  name -> the promises the last transition of a bound to it     *)
(* inbox[a]  messages delivered to a and not yet consumed                  *)
(* sigq[a]   signals queued for a, applied in order                        *)
(* nsig      signals sent so far (also numbers messages)                   *)
(* log, mail, stops: verification history (committed transitions, sent     *)
(*           messages, STOPs applied per agent); never read by an action   *)
(***************************************************************************)
VARIABLES agent, prom, bound, inbox, sigq, nsig, log, mail, stops

kvars == <<agent, prom, bound, inbox, sigq, nsig, log, mail, stops>>

SigKinds == {"STOP", "CONT", "TERM", "KILL", "USR"}
Settled  == {"ok", "fail", "unknown", "cancelled"}
Terminal == {"done", "killed"}
Live     == {"active", "stopped", "faulted", "terminating"}
Lives    == {"absent"} \cup Live \cup Terminal
NOPID    == <<>>
NOMSG    == <<>>
CtxInit  == CHOOSE c \in Ctxs : TRUE

----------------------------------------------------------------------------
(* Readiness.  Atoms read promises, the inbox or a timer; they never       *)
(* consume or cancel anything.  Ready is monotone: promises only settle,   *)
(* and an inbox shrinks only by the agent's own transition, so a ready     *)
(* state stays ready until it moves.                                       *)
IsSet(p) == prom[p].obs \in Settled
Bound(a, b) == IF b = NONE THEN {} ELSE bound[a][b]
ReadPids(a, s) == UNION {Bound(a, x.b) : x \in JoinOf(s).atoms}

AtomHolds(a, x) ==
    LET T  == Bound(a, x.b)
        OK == {p \in T : prom[p].obs = "ok"}
        Op == {p \in T : ~IsSet(p)}
    IN  CASE x.k = "all"    -> Op = {}
          [] x.k = "any"    -> Op # T
          [] x.k = "first"  -> OK # {} \/ Op = {}
          [] x.k = "quorum" -> Cardinality(OK) >= x.q \/ Cardinality(OK) + Cardinality(Op) < x.q
          [] x.k = "msg"    -> inbox[a] # {}
          [] x.k = "fired"  -> OK # {}

Ready(a) ==
    LET J == JoinOf(agent[a].st) IN
    IF J.op = "and" THEN \A x \in J.atoms : AtomHolds(a, x) ELSE \E x \in J.atoms : AtomHolds(a, x)

(* The messages a transition consumes: if its join has a message atom and  *)
(* the inbox is not empty, a nonempty subset of the inbox; otherwise none  *)
(* (so a message-or-deadline join that fired by its deadline consumes      *)
(* nothing and can still move).                                            *)
Consumable(a) ==
    IF HasMsg(agent[a].st) /\ inbox[a] # {} THEN SUBSET inbox[a] \ {{}} ELSE {{}}

(* The effect invocations a transition emits, and their possible arguments. *)
EffIds(a, s, o) == {it.p : it \in {x \in Items(a, agent[a].step, s, o) : x.act.k = "effect"}}
ArgChoices(a, s, o) == [EffIds(a, s, o) -> Args]

(* Ownership. *)
Parent(c) == IF agent[c].pp = NOPID THEN NONE ELSE agent[c].pp[1]
RECURSIVE Anc(_, _)
Anc(c, n) == IF n = 0 \/ Parent(c) = NONE THEN {} ELSE {Parent(c)} \cup Anc(Parent(c), n - 1)
Desc(a)   == {c \in Agents : a \in Anc(c, Cardinality(Agents))}
Open(a)   == {p \in DOMAIN prom : prom[p].owner = a /\ ~IsSet(p)}

(* Signals a step enqueues, in a fixed order. *)
SigOrder(g) == CASE g = "STOP" -> 1 [] g = "CONT" -> 2 [] g = "TERM" -> 3 [] g = "KILL" -> 4 [] OTHER -> 5
EnqKinds(q, ks) == q \o [i \in 1..Cardinality(ks) |->
                           [k |-> CHOOSE x \in ks : Cardinality({y \in ks : SigOrder(y) < SigOrder(x)}) = i - 1,
                            m |-> NOMSG]]

(* Cancelling promise p: an effect or timer settles cancelled at once; a   *)
(* child promise stays pending and the child is sent TERM (it settles when *)
(* the child ends).  Cancellation never undoes anything outside.           *)
CancelObs(r) == IF r.kind = "child" THEN r ELSE [r EXCEPT !.obs = "cancelled"]
TermTargets(P) == {prom[p].child : p \in {q \in P : prom[q].kind = "child"}}

----------------------------------------------------------------------------
KInit ==
    /\ agent = [a \in Agents |-> [life |-> IF a \in Roots THEN "active" ELSE "absent",
                                  st |-> StartOf(a), step |-> 0, ctx |-> CtxInit,
                                  pp |-> NOPID, how |-> "none"]]
    /\ prom  = [p \in {} |-> NONE]
    /\ bound = [a \in Agents |-> [b \in Binds |-> {}]]
    /\ inbox = [a \in Agents |-> {}]
    /\ sigq  = [a \in Agents |-> <<>>]
    /\ nsig  = 0
    /\ log   = {}
    /\ mail  = {}
    /\ stops = [a \in Agents |-> 0]

(* AgentTransition.  Pre: a is active, its join is ready, o is a declared  *)
(* outcome, M is consumable, X gives every emitted invocation arguments.   *)
(* In one atomic step: the position, step and context move; every promise *)
(* of the transition is created with its arguments (a spawn that cannot be *)
(* honoured fails at once) and bound; children start; cancel actions       *)
(* cancel; signal actions are queued; M is consumed.  A FIN target makes   *)
(* a terminating: it ends once everything it owns has settled (it is not   *)
(* cancelled; a cancel action or TERM does that).                          *)
AgentTransition(a, o, c, M, X) ==
    LET k   == agent[a].step
        s   == agent[a].st
        t   == Target(s, o)
        A   == Acts(s, o)
        its == Items(a, k, s, o)
        ids == {it.p : it \in its}
        ActOf(p) == (CHOOSE it \in its : it.p = p).act
        Kid(p)   == ChildFor(a, ActOf(p).bind)
        Spawned  == {p \in ids : ActOf(p).k = "spawn" /\ Kid(p) # NONE /\ agent[Kid(p)].life = "absent"}
        Refused  == {p \in ids : ActOf(p).k = "spawn"} \ Spawned
        kids     == {Kid(p) : p \in Spawned}
        New(p)   == [kind |-> PromKind(ActOf(p)), owner |-> a, bind |-> ActOf(p).bind,
                     e |-> ActOf(p).e, child |-> IF p \in Spawned THEN Kid(p) ELSE NONE,
                     args |-> IF p \in DOMAIN X THEN X[p] ELSE NONE,
                     obs |-> IF p \in Refused THEN "fail" ELSE "pending", val |-> NONE]
        Cancel   == {p \in UNION {bound[a][A[i].bind] : i \in {j \in 1..Len(A) : A[j].k = "cancel"}} :
                       ~IsSet(p)}
        SigTo(x) == {A[i].sig : i \in {j \in 1..Len(A) :
                       A[j].k = "signal" /\ x \in {prom[p].child : p \in bound[a][A[j].bind]}}}
                    \cup (IF x \in TermTargets(Cancel) THEN {"TERM"} ELSE {})
    IN
    /\ agent[a].life = "active" /\ k < MaxStep /\ Ready(a)
    /\ o \in Outcomes(s) /\ c \in Ctxs /\ M \in Consumable(a) /\ X \in ArgChoices(a, s, o)
    /\ prom' = [p \in DOMAIN prom \cup ids |->
                  IF p \in ids THEN New(p) ELSE IF p \in Cancel THEN CancelObs(prom[p]) ELSE prom[p]]
    /\ agent' = [x \in Agents |->
                   IF x = a THEN [agent[a] EXCEPT !.life = IF t = FIN THEN "terminating" ELSE "active",
                                                  !.how  = IF t = FIN THEN "finish" ELSE @,
                                                  !.st   = IF t = FIN THEN s ELSE t,
                                                  !.step = k + 1, !.ctx = c]
                   ELSE IF x \in kids THEN [agent[x] EXCEPT !.life = "active",
                                                            !.pp = CHOOSE p \in Spawned : Kid(p) = x]
                   ELSE agent[x]]
    /\ bound' = [bound EXCEPT ![a] = [b \in Binds |->
                   IF b \in BindsOf(s, o) THEN {it.p : it \in {y \in its : y.act.bind = b}} ELSE bound[a][b]]]
    /\ sigq'  = [x \in Agents |-> EnqKinds(sigq[x], SigTo(x))]
    /\ inbox' = [inbox EXCEPT ![a] = @ \ M]
    /\ log'   = log \cup {[a |-> a, k |-> k, s |-> s, o |-> o, ctx |-> c, msgs |-> M, args |-> X, ids |-> ids]}
    /\ UNCHANGED <<nsig, mail, stops>>

(* FaultAgent.  a's handler raised, or returned an undeclared outcome or   *)
(* an invalid payload.  Nothing commits: position, context and promises    *)
(* stay; a is faulted and runs no handler until an operator resumes it     *)
(* (CONT: retry on the same snapshot) or aborts it (TERM, KILL).           *)
FaultAgent(a) ==
    /\ agent[a].life = "active" /\ agent[a].step < MaxStep /\ Ready(a)
    /\ agent' = [agent EXCEPT ![a].life = "faulted"]
    /\ UNCHANGED <<prom, bound, inbox, sigq, nsig, log, mail, stops>>

(* ResolvePromise.  An open effect settles to ok with a result value, or to *)
(* fail or unknown; an open timer to ok.  Child promises settle only       *)
(* through TerminateAgent.                                                 *)
ResolvePromise(p, v, x) ==
    /\ p \in DOMAIN prom /\ prom[p].obs = "pending"
    /\ \/ prom[p].kind = "effect" /\ v = "ok" /\ x \in Vals
       \/ prom[p].kind = "effect" /\ v \in {"fail", "unknown"} /\ x = NONE
       \/ prom[p].kind = "timer" /\ v = "ok" /\ x = NONE
    /\ prom' = [prom EXCEPT ![p].obs = v, ![p].val = x]
    /\ UNCHANGED <<agent, bound, inbox, sigq, nsig, log, mail, stops>>

(* DeliverSignal.  The environment (a user, an operator, another system)   *)
(* queues signal g for an agent that exists; USR carries a new message.    *)
DeliverSignal(a, g) ==
    /\ g \in Signals /\ nsig < MaxSignals /\ agent[a].life # "absent"
    /\ LET m == IF g = "USR" THEN <<a, nsig>> ELSE NOMSG IN
       /\ sigq' = [sigq EXCEPT ![a] = Append(@, [k |-> g, m |-> m])]
       /\ mail' = IF g = "USR" THEN mail \cup {m} ELSE mail
    /\ nsig' = nsig + 1
    /\ UNCHANGED <<agent, prom, bound, inbox, log, stops>>

(* ApplySignal.  The oldest queued signal of a applies:                    *)
(*   STOP  active -> stopped (no handler runs until CONT)                  *)
(*   CONT  stopped or faulted -> active (a faulted agent retries its step) *)
(*   TERM  active, stopped or faulted -> terminating (how: signal);        *)
(*         terminating -> terminating (it already reached FIN; how stays). *)
(*         Either way a's open effects and timers are cancelled and its    *)
(*         open children are sent TERM                                     *)
(*   KILL  a and all its live descendants end now (killed); every open     *)
(*         promise they own is cancelled, and so is the spawn promise of   *)
(*         the subtree's root in its parent                                *)
(*   USR   the message joins a's inbox (also of an ended agent: it is      *)
(*         kept, never consumed)                                           *)
(* A signal that does not apply in a's current life is dropped.  STOP and  *)
(* CONT concern a only, never its children.                                *)
Kill(a) ==
    LET D   == {x \in {a} \cup Desc(a) : agent[x].life \in Live}
        own == {p \in DOMAIN prom : prom[p].owner \in D /\ ~IsSet(p)}
        top == {agent[x].pp : x \in {d \in D : agent[d].pp # NOPID /\ Parent(d) \notin D}}
        cut == own \cup {p \in top : ~IsSet(p)}
    IN  /\ agent' = [x \in Agents |-> IF x \in D THEN [agent[x] EXCEPT !.life = "killed", !.how = "signal"]
                                     ELSE agent[x]]
        /\ prom' = [p \in DOMAIN prom |-> IF p \in cut THEN [prom[p] EXCEPT !.obs = "cancelled"] ELSE prom[p]]
        /\ UNCHANGED inbox

Term(a) ==
    LET P == Open(a) IN
    /\ agent' = [agent EXCEPT ![a].life = "terminating",
                              ![a].how = IF agent[a].life = "terminating" THEN @ ELSE "signal"]
    /\ prom'  = [p \in DOMAIN prom |-> IF p \in P THEN CancelObs(prom[p]) ELSE prom[p]]
    /\ UNCHANGED inbox

ApplySignal(a) ==
    /\ sigq[a] # <<>>
    /\ LET h == Head(sigq[a]) L == agent[a].life
           term == h.k = "TERM" /\ L \in {"active", "stopped", "faulted", "terminating"}
           kids == IF term THEN TermTargets(Open(a)) ELSE {}
       IN  /\ sigq' = [x \in Agents |-> IF x = a THEN Tail(sigq[a])
                                       ELSE IF x \in kids THEN EnqKinds(sigq[x], {"TERM"}) ELSE sigq[x]]
           /\ stops' = IF h.k = "STOP" /\ L = "active" THEN [stops EXCEPT ![a] = @ + 1] ELSE stops
           /\ CASE h.k = "STOP" /\ L = "active" ->
                     agent' = [agent EXCEPT ![a].life = "stopped"] /\ UNCHANGED <<prom, inbox>>
                [] h.k = "CONT" /\ L \in {"stopped", "faulted"} ->
                     agent' = [agent EXCEPT ![a].life = "active"] /\ UNCHANGED <<prom, inbox>>
                [] term -> Term(a)
                [] h.k = "KILL" /\ L \in Live -> Kill(a)
                [] h.k = "USR" ->
                     inbox' = [inbox EXCEPT ![a] = @ \cup {h.m}] /\ UNCHANGED <<agent, prom>>
                [] OTHER -> UNCHANGED <<agent, prom, inbox>>
    /\ UNCHANGED <<bound, nsig, log, mail>>

(* TerminateAgent.  A terminating agent with nothing open ends; its spawn  *)
(* promise in the parent settles in the same step: ok if it finished,      *)
(* cancelled if it was terminated before reaching FIN.                     *)
TerminateAgent(a) ==
    /\ agent[a].life = "terminating" /\ Open(a) = {}
    /\ agent' = [agent EXCEPT ![a].life = "done"]
    /\ LET pp == agent[a].pp IN
       prom' = IF pp # NOPID /\ ~IsSet(pp)
                 THEN [prom EXCEPT ![pp].obs = IF agent[a].how = "finish" THEN "ok" ELSE "cancelled"]
                 ELSE prom
    /\ UNCHANGED <<bound, inbox, sigq, nsig, log, mail, stops>>

----------------------------------------------------------------------------
(* At rest: an agent that has ended, is stopped or faulted (an operator    *)
(* must act), reached the model's step bound, waits for a message, or      *)
(* waits on a child that is at rest.                                       *)
RECURSIVE Idle(_, _)
Idle(a, n) ==
    \/ agent[a].life \in Terminal \cup {"absent", "stopped", "faulted"}
    \/ agent[a].step = MaxStep
    \/ agent[a].life = "active" /\ ~Ready(a) /\ HasMsg(agent[a].st) /\ inbox[a] = {}
    \/ /\ n > 0 /\ agent[a].life = "active" /\ ~Ready(a)
       /\ \E p \in ReadPids(a, agent[a].st) : prom[p].kind = "child" /\ ~IsSet(p) /\ Idle(prom[p].child, n - 1)
AtRest == \A a \in Agents : Idle(a, Cardinality(Agents)) /\ sigq[a] = <<>>

KNext ==
    \/ \E a \in Agents :
         \/ \E o \in Outcomes(agent[a].st), c \in Ctxs :
              \E M \in Consumable(a), X \in ArgChoices(a, agent[a].st, o) : AgentTransition(a, o, c, M, X)
         \/ FaultAgent(a) \/ ApplySignal(a) \/ TerminateAgent(a)
         \/ \E g \in Signals : DeliverSignal(a, g)
    \/ \E p \in DOMAIN prom : \E v \in {"ok", "fail", "unknown"}, x \in Vals \cup {NONE} : ResolvePromise(p, v, x)
    \/ AtRest /\ nsig = MaxSignals /\ UNCHANGED kvars

KSpec == KInit /\ [][KNext]_kvars

----------------------------------------------------------------------------
(* Guarantees of the kernel (checked on the kernel and, through the        *)
(* refinement, on the engine).                                             *)

KTypeOK ==
    /\ \A a \in Agents : /\ agent[a].life \in Lives /\ agent[a].st \in States
                         /\ agent[a].step \in 0..MaxStep /\ agent[a].ctx \in Ctxs
    /\ \A p \in DOMAIN prom : /\ prom[p].obs \in {"pending"} \cup Settled
                              /\ prom[p].kind \in {"effect", "child", "timer"}
                              /\ prom[p].owner = p[1]
                              /\ prom[p].kind = "effect" => prom[p].args \in Args
                              /\ prom[p].val \in Vals \cup {NONE}
    /\ nsig \in 0..MaxSignals

LogOf(a) == {x \in log : x.a = a}

(* Every committed transition took a declared outcome along a graph edge,  *)
(* one per step, steps dense from the entry state.                         *)
ValidTransition ==
    /\ \A x \in log : /\ x.o \in Outcomes(x.s)
                      /\ x.k = 0 => x.s = StartOf(x.a)
                      /\ x.k > 0 => \E y \in LogOf(x.a) : y.k = x.k - 1 /\ Target(y.s, y.o) = x.s
    /\ \A x, y \in log : x.a = y.a /\ x.k = y.k => x = y
    /\ \A a \in Agents : {x.k : x \in LogOf(a)} = 0..(agent[a].step - 1)

(* Every promise was created by a committed transition, with the arguments *)
(* that transition gave it.                                                *)
PromiseProvenance ==
    \A p \in DOMAIN prom : \E x \in log : p \in x.ids /\ (p \in DOMAIN x.args => prom[p].args = x.args[p])

(* A live child has a live owner and an open spawn promise. *)
ChildOwnership ==
    \A c \in Agents :
        agent[c].life \in Live /\ agent[c].pp # NOPID =>
            /\ agent[Parent(c)].life \notin Terminal
            /\ ~IsSet(agent[c].pp) /\ prom[agent[c].pp].child = c

(* An ended agent owns nothing open. *)
EndedOwnsNothingOpen == \A a \in Agents : agent[a].life \in Terminal => Open(a) = {}

(* Messages: each sent message is queued, in the inbox, or consumed by     *)
(* exactly one transition; nothing else is consumed.                       *)
Consumed(m) == {x \in log : m \in x.msgs}
MessageIntegrity ==
    /\ \A m \in mail :
         \/ \E i \in 1..Len(sigq[m[1]]) : sigq[m[1]][i].m = m
         \/ m \in inbox[m[1]] /\ Consumed(m) = {}
         \/ Cardinality(Consumed(m)) = 1
    /\ \A x \in log : x.msgs \subseteq mail

KSafety == KTypeOK /\ ValidTransition /\ PromiseProvenance /\ ChildOwnership
           /\ EndedOwnsNothingOpen /\ MessageIntegrity

(* The position, step and context change only by a committed transition,   *)
(* and to exactly what that transition recorded.                           *)
ContextOnlyByTransition ==
    [][\A a \in Agents :
         (agent'[a].ctx # agent[a].ctx \/ agent'[a].st # agent[a].st \/ agent'[a].step # agent[a].step) =>
            \E x \in log' \ log : x.a = a /\ x.k = agent[a].step /\ x.ctx = agent'[a].ctx
                                 /\ agent'[a].step = x.k + 1]_kvars

(* A settled observation and its value never change; arguments never      *)
(* change.                                                                 *)
ObservationFinal ==
    [][\A p \in DOMAIN prom :
         /\ IsSet(p) => prom'[p].obs = prom[p].obs /\ prom'[p].val = prom[p].val
         /\ prom'[p].args = prom[p].args]_kvars

(* An ended agent never changes and gets no new promise. *)
TerminalIsolation ==
    [][\A a \in Agents : agent[a].life \in Terminal =>
         agent'[a] = agent[a] /\ \A p \in DOMAIN prom' \ DOMAIN prom : prom'[p].owner # a]_kvars

KActionSafety == ContextOnlyByTransition /\ ObservationFinal /\ TerminalIsolation

=============================================================================
