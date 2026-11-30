----------------------------- MODULE Instances -----------------------------
(***************************************************************************)
(* The instance graphs checked by TLC.  Each state lists its declaration   *)
(* (To, Uses) and the transition shapes its handler may return (Trans);    *)
(* WellFormed checks that every shape is within the declaration.  Bad(s)   *)
(* are shapes outside it that a faulty worker may propose (the engine must *)
(* refuse them).                                                           *)
(*                                                                         *)
(*  A  r: s1 -emit [e1]->x-> s2 -join All(x)-> s3 -finish                   *)
(*  B  r: p -emit [e1 x2, e2, timer]->x-> w;                                *)
(*        w -join Quorum(2, x.effects.unjoined)-> d | -go-> p | -cancel x-> g *)
(*        d, g -finish                                                     *)
(*  C  r: q -emit [ea, eb]->x-> v -join All(x)-> f -finish                  *)
(*  E  r: s0 -emit [e1 x0..2]->x-> s1 -join All(x)-> s2 -finish             *)
(*  J  r: p -emit [e1 x3, timer]->x-> w;                                    *)
(*        w -join <JoinOp>(x.effects)-> late | -go-> late;                 *)
(*        late -join All(x.effects.unjoined)-> f | -join First(unjoined)    *)
(*        or All(x.timer)-> f | -finish; f -finish                         *)
(*  L  r: p0 -spawn kid-> p1 -join All(kid.unjoined)-> p0 | -> p2;          *)
(*        p2 -finish;  k1, k2: c0 -finish | -fail   (a loop spawns twice;  *)
(*        the third spawn is refused by the limit)                         *)
(*  P  r: o -emit [e1, timer]->x-> w;  w -join Any(x.unjoined)-> w2 | -go-> w2 *)
(*        | -finish;  w2 -go-> w | -join All(x)-> w | -drop x.joined-> w   *)
(*        | -finish (messages: USR)                                        *)
(*  D  r: p0 -spawn kid-> p1 -signal TERM kid-> p2 | -join All(kid)-> p2;  *)
(*        p2 -finish;  k: c0 -emit [e2, timer]->y-> c1;                     *)
(*        c1 -join Any(y.unjoined)-> c1 | -finish                          *)
(*  M  r: a0 -spawn kid-> a1 | -finish; a1 -join All(kid)-> a2 -finish;    *)
(*     k1 the same from b0; k2 the same from a0 (its spawn is refused)     *)
(*  T  r: tp0 -spawn kid-> tp1 -signal TERM kid-> tp2 -join All(kid)-> tp3   *)
(*        -finish;  k: tc0 -emit [e1]->y-> tc1 -join All(y)-> tc2 -finish   *)
(***************************************************************************)
EXTENDS Graph

CONSTANTS Instance, PolicyA, PolicyB, ReconcileB, JoinOp

X(l)  == Sel(l, "any", "any")
XE(l) == Sel(l, "effect", "any")
XU(l) == Sel(l, "any", "unjoined")
XEU(l) == Sel(l, "effect", "unjoined")
JoinOpRule(s) == CASE JoinOp = "any" -> AnyOf(s) [] JoinOp = "first" -> FirstOf(s) [] OTHER -> QuorumOf(2, s)

MCAgents == CASE Instance \in {"D", "T"} -> {"r", "k"} [] Instance \in {"M", "L"} -> {"r", "k1", "k2"} [] OTHER -> {"r"}
MCRoots  == {"r"}
MCLabels == CASE Instance \in {"D", "L", "M", "T"} -> {"kid", "y"} [] OTHER -> {"x"}

MCStatesOf == [A |-> {"s1", "s2", "s3"}, B |-> {"p", "w", "d", "g"}, C |-> {"q", "v", "f"},
               E |-> {"s0", "s1", "s2"}, J |-> {"p", "w", "late", "f"}, L |-> {"p0", "p1", "p2", "c0"},
               P |-> {"o", "w", "w2"}, D |-> {"p0", "p1", "p2", "c0", "c1"},
               M |-> {"a0", "a1", "a2", "b0", "b1", "b2"}, T |-> {"tp0", "tp1", "tp2", "tp3", "tc0", "tc1", "tc2"}]
MCStates == MCStatesOf[Instance]

MCStartOf(a) == CASE Instance = "A" -> "s1" [] Instance = "B" -> "p" [] Instance = "C" -> "q"
                  [] Instance = "E" -> "s0" [] Instance = "J" -> "p" [] Instance = "P" -> "o"
                  [] Instance = "L" -> IF a = "r" THEN "p0" ELSE "c0"
                  [] Instance = "D" -> IF a = "r" THEN "p0" ELSE "c0"
                  [] Instance = "M" -> IF a = "k1" THEN "b0" ELSE "a0"
                  [] Instance = "T" -> IF a = "r" THEN "tp0" ELSE "tc0"

\* The shapes per state (the handler's possible choices).
MCTrans(s) ==
  CASE Instance = "A" ->
         CASE s = "s1" -> {T("s2", EmitA(<<EffItem("e1", 1, 1)>>, "x"))}
           [] s = "s2" -> {T("s3", JoinA(Only(AllOf(X("x")))))}
           [] OTHER    -> {T(FIN, FinishA)}
    [] Instance = "B" ->
         CASE s = "p" -> {T("w", EmitA(<<EffItem("e1", 2, 2), EffItem("e2", 1, 1), TmrItem>>, "x"))}
           [] s = "w" -> {T("d", JoinA(Only(QuorumOf(2, XEU("x"))))), T("p", GoA), T("g", CancelA(XEU("x")))}
           [] OTHER   -> {T(FIN, FinishA)}
    [] Instance = "C" ->
         CASE s = "q" -> {T("v", EmitA(<<EffItem("ea", 1, 1), EffItem("eb", 1, 1)>>, "x"))}
           [] s = "v" -> {T("f", JoinA(Only(AllOf(X("x")))))}
           [] OTHER   -> {T(FIN, FinishA)}
    [] Instance = "E" ->
         CASE s = "s0" -> {T("s1", EmitA(<<EffItem("e1", 0, 2)>>, "x"))}
           [] s = "s1" -> {T("s2", JoinA(Only(AllOf(X("x")))))}
           [] OTHER    -> {T(FIN, FinishA)}
    [] Instance = "J" ->
         CASE s = "p"    -> {T("w", EmitA(<<EffItem("e1", 3, 3), TmrItem>>, "x"))}
           [] s = "w"    -> {T("late", JoinA(Only(JoinOpRule(XE("x"))))), T("late", GoA)}
           [] s = "late" -> {T("f", JoinA(Only(AllOf(XEU("x"))))), T(FIN, FinishA),
                             T("f", JoinA(Cond("or", {FirstOf(XEU("x")), AllOf(Sel("x", "timer", "any"))})))}
           [] OTHER      -> {T(FIN, FinishA)}
    [] Instance = "L" ->
         CASE s = "p0" -> {T("p1", SpawnA(1, 1, "kid"))}
           [] s = "p1" -> {T("p0", JoinA(Only(AllOf(XU("kid"))))), T("p2", JoinA(Only(AllOf(XU("kid")))))}
           [] s = "p2" -> {T(FIN, FinishA)}
           [] OTHER    -> {T(FIN, FinishA), T(FAIL, FailA)}
    [] Instance = "P" ->
         CASE s = "o"  -> {T("w", EmitA(<<EffItem("e1", 1, 1), TmrItem>>, "x"))}
           [] s = "w"  -> {T("w2", JoinA(Only(AnyOf(XU("x"))))), T("w2", GoA), T(FIN, FinishA)}
           [] OTHER    -> {T("w", GoA), T("w", JoinA(Only(AllOf(X("x"))))), T("w", DropA(Sel("x", "any", "joined"))),
                           T(FIN, FinishA)}
    [] Instance = "D" ->
         CASE s = "p0" -> {T("p1", SpawnA(1, 1, "kid"))}
           [] s = "p1" -> {T("p2", SignalA(X("kid"), "TERM")), T("p2", JoinA(Only(AllOf(X("kid")))))}
           [] s = "c0" -> {T("c1", EmitA(<<EffItem("e2", 1, 1), TmrItem>>, "y"))}
           [] s = "c1" -> {T("c1", JoinA(Only(AnyOf(XU("y"))))), T(FIN, FinishA)}
           [] OTHER    -> {T(FIN, FinishA)}
    [] Instance = "M" ->
         CASE s \in {"a0", "b0"} -> {T(IF s = "a0" THEN "a1" ELSE "b1", SpawnA(1, 1, "kid")), T(FIN, FinishA)}
           [] s \in {"a1", "b1"} -> {T(IF s = "a1" THEN "a2" ELSE "b2", JoinA(Only(AllOf(X("kid")))))}
           [] OTHER              -> {T(FIN, FinishA)}
    [] Instance = "T" ->
         CASE s = "tp0" -> {T("tp1", SpawnA(1, 1, "kid"))}
           [] s = "tp1" -> {T("tp2", SignalA(X("kid"), "TERM"))}
           [] s = "tp2" -> {T("tp3", JoinA(Only(AllOf(X("kid")))))}
           [] s = "tc0" -> {T("tc1", EmitA(<<EffItem("e1", 1, 1)>>, "y"))}
           [] s = "tc1" -> {T("tc2", JoinA(Only(AllOf(X("y")))))}
           [] OTHER     -> {T(FIN, FinishA)}

\* The declarations, derived so that each shape is within them (WellFormed checks it).
MCTo(s)   == {tr.to : tr \in {x \in MCTrans(s) : x.to \in MCStates}}
MCUses(s) ==
    LET em == {tr.act : tr \in {x \in MCTrans(s) : x.act.k = "emit"}}
        es == {it.e : it \in UNION {{a.items[i] : i \in 1..Len(a.items)} : a \in em}} \ {NONE}
        sp == {tr.act : tr \in {x \in MCTrans(s) : x.act.k = "spawn"}}
        Max(e) == LET H == {a.items[i].hi : <<a, i>> \in {<<a2, i2>> \in em \X (1..3) : i2 <= Len(a2.items) /\ a2.items[i2].e = e}}
                  IN CHOOSE h \in H : \A z \in H : z <= h
    IN [i \in es \cup (IF sp # {} THEN {CHILD} ELSE {}) |-> IF i = CHILD THEN 1 ELSE Max(i)]

\* Outside the declaration: a target not in To, a list over its maximum.
MCBad(s) ==
    CASE Instance = "A" /\ s = "s1" -> {T("s3", GoA), T("s2", EmitA(<<EffItem("e1", 2, 2)>>, "x"))}
      [] OTHER -> {}

MCCtxs    == IF Instance \in {"A", "C"} THEN {"c0", "c1"} ELSE {"c0"}
MCEffects == CASE Instance = "C" -> {"ea", "eb"} [] Instance \in {"M", "L"} -> {} [] Instance = "D" -> {"e2"}
               [] Instance = "B" -> {"e1", "e2"} [] OTHER -> {"e1"}
MCPolicyOf(e) == CASE e = "ea" -> PolicyA [] e = "eb" -> PolicyB
                   [] e = "e2" -> "non_repeatable" [] OTHER -> "idempotent"
MCReconcilable(e) == IF e = "eb" THEN ReconcileB ELSE TRUE

\* Child slots, by spawn promise id (NONE: refused by a limit).
MCChildFor(p) ==
    CASE Instance \in {"D", "T"} /\ p = <<"r", 0, 1>> -> "k"
      [] Instance = "M" /\ p = <<"r", 0, 1>>  -> "k1"
      [] Instance = "M" /\ p = <<"k1", 0, 1>> -> "k2"
      [] Instance = "L" /\ p = <<"r", 0, 1>>  -> "k1"
      [] Instance = "L" /\ p = <<"r", 2, 1>>  -> "k2"
      [] OTHER -> NONE
=============================================================================
