------------------------------- MODULE Graph -------------------------------
(***************************************************************************)
(* The agent graph: an immutable definition, compiled once.                *)
(*                                                                         *)
(* A state DECLARES what it may do; its handler DECIDES, at run time, what *)
(* it does.  The declaration:                                              *)
(*   To(s)    the states it may go to, and FIN (finish) / FAIL (fail)      *)
(*   Uses(s)  the imports it may start, with a maximum per transition:     *)
(*            an effect symbol, or "child" for spawned agents              *)
(* A handler run ends in exactly one of: a transition (a target and ONE    *)
(* action), pending (nothing commits), or a fault.  Actions:               *)
(*   go                      no action                                     *)
(*   emit(items, label)      start effect invocations and timers; their    *)
(*                           promises join the label                       *)
(*   spawn(label)            start child agents; their promises join label *)
(*   join(cond)              record the promises the condition takes       *)
(*   cancel(sel)             request cancellation of selected promises     *)
(*   signal(sel, g)          send STOP/CONT/TERM/KILL to selected children *)
(*   drop(sel)               remove selected promises from their label     *)
(*   finish / fail           end the agent (target FIN / FAIL)             *)
(*                                                                         *)
(* A handler is pure computation and is not part of the graph's meaning.   *)
(* The model checks a finite set of transition SHAPES per state, Trans(s): *)
(* the choices a handler may make, each within the declaration             *)
(* (WellFormed).  Counts, arguments, the next context and the consumed     *)
(* messages are chosen by the handler at run time (Kernel.tla).            *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANTS
    Agents,          \* agent ids (roots and pre-allocated child slots)
    Roots,           \* agents running from the start
    States,          \* state ids
    StartOf(_),      \* agent -> its entry state
    To(_),           \* state -> the targets it may go to (states, FIN, FAIL)
    Uses(_),         \* state -> [import -> max per transition]  (import: an effect, or "child")
    Trans(_),        \* state -> the transition shapes a handler may return (model choices)
    Labels,          \* label names
    Ctxs,            \* context values a handler may produce
    Effects,         \* effect symbols
    PolicyOf(_),     \* effect -> invocation policy
    Reconcilable(_), \* effect -> its provider can tell whether a key was applied and fence it
    Args,            \* abstract argument values a handler may give an effect invocation
    Vals,            \* abstract result values an effect may return
    ChildFor(_),     \* spawn promise id -> the child slot it starts (NONE: refused by a limit)
    MaxStep          \* bound on committed transitions per agent (model bound)

FIN  == "FIN"
FAIL == "FAIL"
NONE == "none"
CHILD == "child"

Policies  == {"read_only", "idempotent", "deduplicated", "non_repeatable"}

(* Items of an emit list: n in lo..hi invocations of effect e, or a timer. *)
EffItem(e, lo, hi) == [k |-> "effect", e |-> e,    lo |-> lo, hi |-> hi]
TmrItem            == [k |-> "timer",  e |-> NONE, lo |-> 1,  hi |-> 1]

(* Selections: the promises of a label, filtered by kind and by joined.   *)
(*   kind:   "any" | "effect" | "timer" | "child"                         *)
(*   joined: "any" | "unjoined" | "joined"                                *)
Sel(l, kind, joined) == [label |-> l, kind |-> kind, joined |-> joined]

(* Join conditions: one rule over a selection, or And/Or of rules.        *)
(*   All(S)        every promise in S resolved          takes all of S    *)
(*   Any(S)        at least one resolved                takes the resolved *)
(*   First(S)      at least one resolved ok             takes the earliest *)
(*                                                      ok                *)
(*   Quorum(q, S)  at least q resolved ok               takes the q        *)
(*                                                      earliest ok       *)
Rule(op, q, s) == [op |-> op, q |-> q, sel |-> s]
AllOf(s)       == Rule("all", 0, s)
AnyOf(s)       == Rule("any", 0, s)
FirstOf(s)     == Rule("first", 1, s)
QuorumOf(q, s) == Rule("quorum", q, s)
Cond(comb, rules) == [comb |-> comb, rules |-> rules]   \* comb: "and" | "or"
Only(r)           == Cond("and", {r})

(* Actions, one record shape for every kind. *)
NOSEL  == Sel(NONE, "any", "any")
NOCOND == Cond("and", {})
Act(k, items, lo, hi, label, cond, sel, g) ==
    [k |-> k, items |-> items, lo |-> lo, hi |-> hi, label |-> label, cond |-> cond, sel |-> sel, sig |-> g]
GoA            == Act("go",     <<>>,  0,  0,  NONE, NOCOND, NOSEL, NONE)
EmitA(its, l)  == Act("emit",   its,   0,  0,  l,    NOCOND, NOSEL, NONE)
SpawnA(lo, hi, l) == Act("spawn", <<>>, lo, hi, l,   NOCOND, NOSEL, NONE)
JoinA(c)       == Act("join",   <<>>,  0,  0,  NONE, c,      NOSEL, NONE)
CancelA(s)     == Act("cancel", <<>>,  0,  0,  NONE, NOCOND, s,     NONE)
SignalA(s, g)  == Act("signal", <<>>,  0,  0,  NONE, NOCOND, s,     g)
DropA(s)       == Act("drop",   <<>>,  0,  0,  NONE, NOCOND, s,     NONE)
FinishA        == Act("finish", <<>>,  0,  0,  NONE, NOCOND, NOSEL, NONE)
FailA          == Act("fail",   <<>>,  0,  0,  NONE, NOCOND, NOSEL, NONE)

T(to, act) == [to |-> to, act |-> act]

ActKinds == {"go", "emit", "spawn", "join", "cancel", "signal", "drop", "finish", "fail"}
CtlSignals == {"STOP", "CONT", "TERM", "KILL"}

(* The items a transition creates, given the counts N the handler chose   *)
(* (N[i] items of the i-th list entry; a spawn has one entry).  Promise   *)
(* ids are <<agent, step, n>>: the n-th item of the transition, issued    *)
(* when it commits, never by the attempt that produced it.                 *)
Entries(act) == IF act.k = "emit" THEN act.items
                ELSE IF act.k = "spawn" THEN <<[k |-> "child", e |-> NONE, lo |-> act.lo, hi |-> act.hi]>>
                ELSE <<>>
HiOf(act) == LET H == {Entries(act)[i].hi : i \in 1..Len(Entries(act))} \cup {0}
             IN  CHOOSE h \in H : \A x \in H : x <= h
CountChoices(act) == {N \in [1..Len(Entries(act)) -> 0..HiOf(act)] :
                        \A i \in 1..Len(Entries(act)) : N[i] \in Entries(act)[i].lo..Entries(act)[i].hi}
RECURSIVE SumTo(_, _)
SumTo(N, i) == IF i = 0 THEN 0 ELSE N[i] + SumTo(N, i - 1)
Items(a, k, act, N) ==
    UNION {{[p |-> <<a, k, SumTo(N, i - 1) + j>>, kind |-> Entries(act)[i].k, e |-> Entries(act)[i].e] :
             j \in 1..N[i]} : i \in 1..Len(Entries(act))}

(* What the compiler accepts: every shape a handler may return is within   *)
(* its state's declaration, with exactly one action.                       *)
EmitWithin(s, act) ==
    \A i \in 1..Len(act.items) :
        act.items[i].k = "timer" \/
        (act.items[i].e \in DOMAIN Uses(s) /\ act.items[i].lo <= act.items[i].hi
         /\ act.items[i].hi <= Uses(s)[act.items[i].e])
Within(s, tr) ==
    /\ tr.act.k \in ActKinds
    /\ IF tr.act.k = "finish" THEN tr.to = FIN ELSE IF tr.act.k = "fail" THEN tr.to = FAIL
       ELSE tr.to \in To(s) /\ tr.to \in States
    /\ tr.act.k = "emit" => tr.act.label \in Labels /\ EmitWithin(s, tr.act)
    /\ tr.act.k = "spawn" => /\ tr.act.label \in Labels /\ CHILD \in DOMAIN Uses(s)
                             /\ tr.act.lo <= tr.act.hi /\ tr.act.hi <= Uses(s)[CHILD]
    /\ tr.act.k \in {"cancel", "signal", "drop"} => tr.act.sel.label \in Labels
    /\ tr.act.k = "signal" => tr.act.sig \in CtlSignals
    /\ tr.act.k = "join" => \A r \in tr.act.cond.rules : r.sel.label \in Labels /\ r.op \in {"all", "any", "first", "quorum"}

WellFormed ==
    /\ \A a \in Agents : StartOf(a) \in States
    /\ \A s \in States : To(s) \subseteq States \cup {FIN, FAIL} /\ Trans(s) # {}
    /\ \A s \in States : \A tr \in Trans(s) : Within(s, tr)
    /\ \A e \in Effects : PolicyOf(e) \in Policies

=============================================================================
