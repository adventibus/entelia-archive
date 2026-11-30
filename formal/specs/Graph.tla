------------------------------- MODULE Graph -------------------------------
(***************************************************************************)
(* The agent graph: an immutable definition, compiled once.                *)
(*                                                                         *)
(*   G = (S, s0, Sigma, J, T)                                              *)
(*   S        states; each agent type has an entry state s0                *)
(*   Sigma(s) outcomes the handler of s may return                         *)
(*   J(s)     readiness: when the handler of s may run (a join: And or Or  *)
(*            over atoms on promises, messages and timers)                 *)
(*   T(s, o)  = (target, actions): target is a state or FIN; actions are   *)
(*            the intents the transition creates                           *)
(*                                                                         *)
(* A handler is pure computation and is not part of the graph's meaning:   *)
(* the kernel treats it as a choice of outcome and next context.  There    *)
(* are no node types besides states: effects, spawns, timers, signals and  *)
(* cancellations are transition actions; waiting is readiness.             *)
(*                                                                         *)
(* The concrete graphs checked are in models/MC.tla.                       *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANTS
    Agents,          \* agent ids (roots and pre-allocated child slots)
    Roots,           \* agents running from the start
    States,          \* state ids
    StartOf(_),      \* agent -> its entry state
    Outcomes(_),     \* state -> declared outcomes
    Target(_, _),    \* state, outcome -> next state or FIN
    Acts(_, _),      \* state, outcome -> sequence of actions
    JoinOf(_),       \* state -> readiness condition
    Binds,           \* names a transition binds promises to
    Ctxs,            \* context values a handler may produce
    Effects,         \* effect symbols
    PolicyOf(_),     \* effect -> invocation policy
    Reconcilable(_), \* effect -> its provider can tell whether a key was applied and fence it
    Args,            \* abstract argument values a handler may give an effect invocation
    Vals,            \* abstract result values an effect may return
    ChildFor(_, _),  \* agent, binding name -> the child slot a spawn fills (NONE: refused)
    MaxStep          \* bound on committed transitions per agent (model bound)

FIN  == "FIN"
NONE == "none"

Policies  == {"read_only", "idempotent", "deduplicated", "non_repeatable"}

(* Actions: one record shape for every kind.                               *)
(*   Eff(e, b, n)  emit n invocations of effect e, bind the promises to b  *)
(*   Spw(b)        spawn the child slot ChildFor(agent, b), bind it to b   *)
(*   Tmr(b)        start a timer, bind it to b                             *)
(*   Sig(b, s)     send control signal s (STOP, CONT, TERM, KILL) to the   *)
(*                 children bound to b; messages come from the outside     *)
(*   Cnl(b)        request cancellation of the promises bound to b         *)
Eff(e, b, n) == [k |-> "effect", e |-> e,    n |-> n, bind |-> b, sig |-> NONE]
Spw(b)       == [k |-> "spawn",  e |-> NONE, n |-> 1, bind |-> b, sig |-> NONE]
Tmr(b)       == [k |-> "timer",  e |-> NONE, n |-> 1, bind |-> b, sig |-> NONE]
Sig(b, s)    == [k |-> "signal", e |-> NONE, n |-> 1, bind |-> b, sig |-> s]
Cnl(b)       == [k |-> "cancel", e |-> NONE, n |-> 1, bind |-> b, sig |-> NONE]

(* Readiness: a combinator over atoms.  An atom reads the promises bound  *)
(* to name b, the inbox, or a timer; it never consumes or cancels them.    *)
(*   AllOf(b)  every promise bound to b settled                            *)
(*   AnyOf(b)  some promise bound to b settled                             *)
(*   FirstOf(b) some ok, or all settled (none can succeed any more)        *)
(*   QuorumOf(q, b) q ok, or too few open to reach q                       *)
(*   Msg       the inbox is not empty                                      *)
(*   Fired(b)  the timer bound to b has fired                              *)
(* Join("and", atoms) needs all, Join("or", atoms) one; Join("and", {}) is *)
(* always ready.  There is no expression language beyond this.             *)
Atom(k, b, q) == [k |-> k, b |-> b, q |-> q]
AllOf(b)       == Atom("all", b, 0)
AnyOf(b)       == Atom("any", b, 0)
FirstOf(b)     == Atom("first", b, 0)
QuorumOf(q, b) == Atom("quorum", b, q)
Msg            == Atom("msg", NONE, 0)
Fired(b)       == Atom("fired", b, 0)
Join(op, atoms) == [op |-> op, atoms |-> atoms]
Always         == Join("and", {})
AtomKinds == {"all", "any", "first", "quorum", "msg", "fired"}
HasMsg(s) == \E x \in JoinOf(s).atoms : x.k = "msg"

Promising(act) == act.k \in {"effect", "spawn", "timer"}
PromKind(act)  == CASE act.k = "effect" -> "effect" [] act.k = "spawn" -> "child" [] OTHER -> "timer"

(* Promise ids: <<agent, step of the committed transition, action index,   *)
(* item index>>.  They depend on the committed transition only, never on   *)
(* the attempt that produced it.                                           *)
Items(a, k, s, o) ==
    LET A == Acts(s, o) IN
    UNION {{[p |-> <<a, k, i, j>>, act |-> A[i]] : j \in 1..A[i].n} :
           i \in {i2 \in 1..Len(A) : Promising(A[i2])}}
ItemIds(a, k, s, o) == {it.p : it \in Items(a, k, s, o)}

AllOutcomes   == UNION {Outcomes(s) : s \in States}
StartStates   == {StartOf(a) : a \in Agents}
BindsOf(s, o) == {Acts(s, o)[i].bind : i \in {j \in 1..Len(Acts(s, o)) : Promising(Acts(s, o)[j])}}
Preds(s)      == {pr \in States \X AllOutcomes : pr[2] \in Outcomes(pr[1]) /\ Target(pr[1], pr[2]) = s}

(* Definite binding: the names bound on every path into s (a greatest      *)
(* fixpoint, iterated from all names).                                     *)
Meet(X) == {b \in Binds : \A Y \in X : b \in Y}
RECURSIVE DefB(_, _)
DefB(s, n) ==
    LET entry == IF s \in StartStates THEN {} ELSE Binds
    IN  IF n = 0 THEN entry
        ELSE LET inc == {DefB(pr[1], n - 1) \cup BindsOf(pr[1], pr[2]) : pr \in Preds(s)}
             IN  entry \cap (IF inc = {} THEN Binds ELSE Meet(inc))

JoinNames(s) == {x.b : x \in {y \in JoinOf(s).atoms : y.b # NONE}}

(* What the compiler accepts. *)
WellFormed ==
    /\ \A a \in Agents : StartOf(a) \in States
    /\ \A s \in States : Outcomes(s) # {}
    /\ \A s \in States, o \in AllOutcomes : o \in Outcomes(s) => Target(s, o) \in States \cup {FIN}
    /\ \A s \in States : JoinOf(s).op \in {"and", "or"} /\ \A x \in JoinOf(s).atoms : x.k \in AtomKinds
    /\ \A s \in States : JoinOf(s).op = "or" => JoinOf(s).atoms # {}
    /\ \A s \in States : JoinNames(s) \subseteq DefB(s, Cardinality(States))
    /\ \A e \in Effects : PolicyOf(e) \in Policies

=============================================================================
