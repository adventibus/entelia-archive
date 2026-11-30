------------------------------- MODULE Graph -------------------------------
(***************************************************************************)
(* The agent graph: syntax, the compiler's checks, and the small graphs    *)
(* each verification phase runs.                                           *)
(*                                                                         *)
(* An agent is an entry state and a set of states.  A state has a handler  *)
(* (abstract here), a readiness condition (a join over promises and        *)
(* messages, or'ed with a deadline) and outcome-keyed transitions.  A      *)
(* transition has a target (a state or FIN) and actions that create        *)
(* durable intents: emit an effect, spawn a child, start a timer, signal   *)
(* a child, request cancellation.  There are no Compute / Start / Await    *)
(* node types: effects and spawns are transition actions and waiting is a  *)
(* state's readiness.  Subgraphs are flattened by the compiler before the  *)
(* kernel sees them (Composition.tla).                                     *)
(*                                                                         *)
(* Follows docs/plans/execution-model.md sections 2, 4, 6 and 8 and        *)
(* docs/plans/protocol-3.md section 4 (Action, Join, deterministic ids).   *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANT Phase   \* which example graph to check: "A", "B", "C1", "C2", "D", "M"

FIN  == "FIN"
NONE == "none"

Policies  == {"read_only", "idempotent", "deduplicated", "non_repeatable"}
JoinKinds == {"Ready", "All", "Any", "First", "Quorum", "Message"}

(* Action constructors: one record shape for every kind. *)
Eff(e, b, n) == [k |-> "effect", e |-> e,    n |-> n, bind |-> b,    to |-> NONE, sig |-> NONE]
Spw(b)       == [k |-> "spawn",  e |-> NONE, n |-> 1, bind |-> b,    to |-> NONE, sig |-> NONE]
Tmr(b)       == [k |-> "timer",  e |-> NONE, n |-> 1, bind |-> b,    to |-> NONE, sig |-> NONE]
Sig(to, s)   == [k |-> "signal", e |-> NONE, n |-> 1, bind |-> NONE, to |-> to,   sig |-> s]
Cnl(b)       == [k |-> "cancel", e |-> NONE, n |-> 1, bind |-> b,    to |-> NONE, sig |-> NONE]

(* Readiness: kind over the promises bound to `targets`, or'ed with the    *)
(* deadline timer bound to `dl` (NONE: no deadline).  q: quorum size.      *)
Jn(kind, targets, q, dl) == [kind |-> kind, targets |-> targets, q |-> q, dl |-> dl]

----------------------------------------------------------------------------
(* The example graphs.                                                     *)
(*                                                                         *)
(*  A   one agent, one effect: s1 --go/emit x--> s2 [All x] --done--> FIN  *)
(*  B   loop, parallel effects, timer, quorum with a deadline:             *)
(*        p --fan/emit e1 x2, e2, timer dl--> w [Quorum 2 of x | dl]       *)
(*        w --again--> p   (older effects finish in the background)       *)
(*        w --done--> FIN  (terminating cancels what is still open)       *)
(*  C1, C2  two effects joined, under every fault, one policy pair each:   *)
(*        q --go/emit ea, eb--> v [All x] --done--> FIN                    *)
(*  D   parent and child, signals, a message join, authority narrowing:   *)
(*        p0 --spawn/spawn kid, emit e1--> p1 [All kid, x] --done--> FIN   *)
(*        c0 --work/emit e2--> c1 [Message] --done--> FIN, --again--> c1  *)
(*        e2 needs write; the child is only allowed read                  *)
(*  M   bounded mutual spawn: A spawns B, B spawns A, the third is refused *)

Agents == CASE Phase = "D" -> {"r", "k"}
            [] Phase = "M" -> {"r", "k1", "k2"}
            [] OTHER       -> {"r"}

Roots == {"r"}

States == CASE Phase = "A"            -> {"s1", "s2"}
            [] Phase = "B"            -> {"p", "w"}
            [] Phase \in {"C1", "C2"} -> {"q", "v"}
            [] Phase = "D"            -> {"p0", "p1", "c0", "c1"}
            [] Phase = "M"            -> {"a0", "a1", "b0", "b1"}

StartOf(a) == CASE Phase = "A"            -> "s1"
                [] Phase = "B"            -> "p"
                [] Phase \in {"C1", "C2"} -> "q"
                [] Phase = "D"            -> IF a = "r" THEN "p0" ELSE "c0"
                [] Phase = "M"            -> IF a = "k1" THEN "b0" ELSE "a0"

Outcomes(s) == CASE s = "s1" -> {"go"}     [] s = "s2" -> {"done"}
                 [] s = "p"  -> {"fan"}    [] s = "w"  -> {"again", "done"}
                 [] s = "q"  -> {"go"}     [] s = "v"  -> {"done"}
                 [] s = "p0" -> {"spawn"}  [] s = "p1" -> {"done"}
                 [] s = "c0" -> {"work"}   [] s = "c1" -> {"done", "again"}
                 [] s \in {"a0", "b0"} -> {"call", "stop"}
                 [] s \in {"a1", "b1"} -> {"done"}

Target(s, o) == CASE s = "s1" -> "s2"
                  [] s = "p"  -> "w"
                  [] s = "w"  -> IF o = "again" THEN "p" ELSE FIN
                  [] s = "q"  -> "v"
                  [] s = "p0" -> "p1"
                  [] s = "c0" -> "c1"
                  [] s = "c1" -> IF o = "again" THEN "c1" ELSE FIN
                  [] s = "a0" -> IF o = "call" THEN "a1" ELSE FIN
                  [] s = "b0" -> IF o = "call" THEN "b1" ELSE FIN
                  [] OTHER    -> FIN

Acts(s, o) == CASE s = "s1" -> <<Eff("e1", "x", 1)>>
                [] s = "p"  -> <<Eff("e1", "x", 2), Eff("e2", "x", 1), Tmr("dl")>>
                [] s = "q"  -> <<Eff("ea", "x", 1), Eff("eb", "x", 1)>>
                [] s = "p0" -> <<Spw("kid"), Eff("e1", "x", 1)>>
                [] s = "c0" -> <<Eff("e2", "y", 1)>>
                [] s \in {"a0", "b0"} /\ o = "call" -> <<Spw("kid")>>
                [] OTHER    -> <<>>

JoinOf(s) == CASE s = "s2" -> Jn("All", {"x"}, 0, NONE)
               [] s = "w"  -> Jn("Quorum", {"x"}, 2, "dl")
               [] s = "v"  -> Jn("All", {"x"}, 0, NONE)
               [] s = "p1" -> Jn("All", {"kid", "x"}, 0, NONE)
               [] s = "c1" -> Jn("Message", {}, 0, NONE)
               [] s \in {"a1", "b1"} -> Jn("All", {"kid"}, 0, NONE)
               [] OTHER    -> Jn("Ready", {}, 0, NONE)

Binds == {"x", "dl", "kid", "y"}
(* Two context values where context atomicity is the point; one elsewhere. *)
Ctxs  == IF Phase \in {"A", "C1", "C2"} THEN {"c0", "c1"} ELSE {"c0"}

Effects == CASE Phase \in {"C1", "C2"} -> {"ea", "eb"}
             [] Phase = "M"            -> {}
             [] Phase = "A"            -> {"e1"}
             [] OTHER                  -> {"e1", "e2"}

PolicyOf(e) == CASE Phase = "C1" -> IF e = "ea" THEN "idempotent" ELSE "non_repeatable"
                 [] Phase = "C2" -> IF e = "ea" THEN "read_only" ELSE "deduplicated"
                 [] OTHER        -> IF e = "e2" THEN "non_repeatable" ELSE "idempotent"

(* The child slot a spawn fills (agents are pre-allocated slots); NONE:    *)
(* refused, as by a depth limit.                                           *)
ChildFor(a, b) == CASE Phase = "D" /\ a = "r"  /\ b = "kid" -> "k"
                    [] Phase = "M" /\ a = "r"  /\ b = "kid" -> "k1"
                    [] Phase = "M" /\ a = "k1" /\ b = "kid" -> "k2"
                    [] OTHER -> NONE

(* Workspace access: 0 none, 1 read, 2 write. *)
Need(e)  == IF e = "e2" /\ Phase = "D" THEN 2 ELSE 1
Allow(a) == IF a = "r" THEN 2 ELSE 1

----------------------------------------------------------------------------
(* Logical ids: <<agent, committed step, action index, item index>>.  They *)
(* depend only on the committed transition, never on the attempt.          *)
Promising(act) == act.k \in {"effect", "spawn", "timer"}
PromKind(act)  == CASE act.k = "effect" -> "effect"
                    [] act.k = "spawn"  -> "child"
                    [] OTHER            -> "timer"

Items(a, k, s, o) ==
    LET A == Acts(s, o) IN
    UNION {{[p |-> <<a, k, i, j>>, act |-> A[i]] : j \in 1..A[i].n} :
           i \in {i2 \in 1..Len(A) : Promising(A[i2])}}

AllOutcomes   == UNION {Outcomes(s) : s \in States}
StartStates   == {StartOf(a) : a \in Agents}
BindsOf(s, o) == {Acts(s, o)[i].bind : i \in {j \in 1..Len(Acts(s, o)) : Promising(Acts(s, o)[j])}}
Preds(s)      == {pr \in States \X AllOutcomes : pr[2] \in Outcomes(pr[1]) /\ Target(pr[1], pr[2]) = s}

(* Definite binding (the compiler's rule): the names bound on every path   *)
(* into s.  A greatest fixpoint, iterated from "everything".              *)
Meet(S) == {b \in Binds : \A X \in S : b \in X}
RECURSIVE DefB(_, _)
DefB(s, n) ==
    LET entry == IF s \in StartStates THEN {} ELSE Binds
    IN  IF n = 0 THEN entry
        ELSE LET inc == {DefB(pr[1], n - 1) \cup BindsOf(pr[1], pr[2]) : pr \in Preds(s)}
             IN  entry \cap (IF inc = {} THEN Binds ELSE Meet(inc))

JoinNames(s) == JoinOf(s).targets \cup (IF JoinOf(s).dl = NONE THEN {} ELSE {JoinOf(s).dl})

(* What the compiler accepts. *)
WellFormed ==
    /\ \A a \in Agents : StartOf(a) \in States
    /\ \A s \in States : Outcomes(s) # {}
    /\ \A s \in States, o \in AllOutcomes : o \in Outcomes(s) => Target(s, o) \in States \cup {FIN}
    /\ \A s \in States : JoinOf(s).kind \in JoinKinds
    /\ \A s \in States : JoinOf(s).kind \in {"Any", "First", "Quorum"} => JoinOf(s).targets # {}
    /\ \A s \in States : JoinNames(s) \subseteq DefB(s, Cardinality(States))
    /\ \A e \in Effects : PolicyOf(e) \in Policies
    /\ \A a \in Agents, b \in Binds : ChildFor(a, b) # NONE => Allow(ChildFor(a, b)) <= Allow(a)

=============================================================================
