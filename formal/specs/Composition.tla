---------------------------- MODULE Composition ----------------------------
(***************************************************************************)
(* Subgraph composition is compile-time flattening, not a node type.       *)
(*                                                                         *)
(* A nested graph may have call states: a call state names a subgraph and  *)
(* maps the subgraph's exit outcomes to its own transitions.  A subgraph   *)
(* leaves through EXIT(x) transitions.  The compiler flattens: a flat      *)
(* state is the path of call states down to a plain state, and an exit    *)
(* becomes one flat transition whose actions are the exit's actions        *)
(* followed by the caller's transition actions, in one commit.             *)
(*                                                                         *)
(* This module runs a nested interpreter (a call stack; push and pop are   *)
(* internal steps) and the flat interpreter in lockstep on the same        *)
(* handler outcomes, and checks that whenever the nested one is between    *)
(* handlers they agree on the position, the handlers run, the outcomes and *)
(* the actions emitted; that the flat graph has only plain states; and     *)
(* that two calls of the same subgraph are distinct flat states.           *)
(*                                                                         *)
(* Example: main n0 -go-> call1 (S) -ok-> n1 -go-> call2 (S) -ok/err-> FIN, *)
(* call1 -err-> FIN.  S: u0 -a-> u1, u0 -b/emit eb-> EXIT err; u1 is a     *)
(* call of T, u1 -ok/emit es-> EXIT ok.  T: t0 -z/emit et-> EXIT ok.       *)
(* Follows docs/plans/execution-model.md section 2 (subgraphs are          *)
(* flattened by the compiler).                                             *)
(***************************************************************************)
EXTENDS Naturals, Sequences

Front(s) == SubSeq(s, 1, Len(s) - 1)

CONSTANT MaxSteps   \* bound on handler steps

FIN == "FIN"
EXIT(x) == IF x = "ok" THEN "EXIT_ok" ELSE "EXIT_err"
IsExit(t) == t \in {"EXIT_ok", "EXIT_err"}
ExitOut(t) == IF t = "EXIT_ok" THEN "ok" ELSE "err"
FFIN == <<>>    \* the flat graph's FIN: the empty path

Graphs == {"main", "S", "T"}
Start(g) == CASE g = "main" -> "n0" [] g = "S" -> "u0" [] g = "T" -> "t0"
GraphOf(s) == CASE s \in {"n0", "call1", "n1", "call2"} -> "main"
                [] s \in {"u0", "u1"} -> "S"
                [] s = "t0" -> "T"
Callee(s) == CASE s \in {"call1", "call2"} -> "S" [] s = "u1" -> "T" [] OTHER -> "none"
IsCall(s) == Callee(s) # "none"

(* Outcomes of plain states (handlers) and exit outcomes of call states. *)
Outs(s) == CASE s = "n0" -> {"go"}  [] s = "n1" -> {"go"}
             [] s = "u0" -> {"a", "b"} [] s = "t0" -> {"z"}
             [] s \in {"call1", "call2"} -> {"ok", "err"}
             [] s = "u1" -> {"ok"}

Tgt(s, o) == CASE s = "n0" -> "call1"
               [] s = "call1" -> IF o = "ok" THEN "n1" ELSE FIN
               [] s = "n1" -> "call2"
               [] s = "call2" -> FIN
               [] s = "u0" -> IF o = "a" THEN "u1" ELSE EXIT("err")
               [] s = "u1" -> EXIT("ok")
               [] s = "t0" -> EXIT("ok")

Act(s, o) == CASE s = "u0" /\ o = "b" -> <<"eb">>
               [] s = "u1" -> <<"es">>
               [] s = "t0" -> <<"et">>
               [] s = "call1" /\ o = "ok" -> <<"ec">>
               [] OTHER -> <<>>

----------------------------------------------------------------------------
(* The compiler: flat states are call paths ending in a plain state. *)
RECURSIVE Enter(_, _)
Enter(pre, s) == IF IsCall(s) THEN Enter(Append(pre, s), Start(Callee(s))) ELSE Append(pre, s)

(* Resolve a transition taken at the end of path pre \o <<s>>: pop through *)
(* exits, collecting actions, until a target in some enclosing graph.      *)
RECURSIVE Resolve(_, _, _, _)
Resolve(pre, s, o, acc) ==
    LET t == Tgt(s, o) A == acc \o Act(s, o) IN
    IF IsExit(t) THEN Resolve(Front(pre), pre[Len(pre)], ExitOut(t), A)
    ELSE IF t = FIN THEN [to |-> FFIN, acts |-> A]
    ELSE [to |-> Enter(pre, t), acts |-> A]

FlatStep(f, o) == Resolve(Front(f), f[Len(f)], o, <<>>)

Last(f) == f[Len(f)]
RECURSIVE Reach(_, _)
Reach(S, n) == IF n = 0 THEN S
               ELSE Reach(S \cup UNION {{FlatStep(f, o).to : o \in Outs(Last(f))} : f \in S \ {FFIN}}, n - 1)
FlatStates == Reach({Enter(<<>>, Start("main"))}, 8) \ {FFIN}   \* the compiled graph

----------------------------------------------------------------------------
VARIABLES
    stk,      \* nested: call stack, each frame the current state of one graph
    pend,     \* nested: an exit being unwound: [x |-> outcome] or <<>>
    ntrace,   \* nested: events emitted (handler, outcome, actions)
    fpos,     \* flat: current flat state or FIN
    ftrace,   \* flat: events emitted
    steps

vars == <<stk, pend, ntrace, fpos, ftrace, steps>>

Init ==
    /\ stk = <<"n0">> /\ pend = <<>> /\ ntrace = <<>>
    /\ fpos = Enter(<<>>, "n0") /\ ftrace = <<>> /\ steps = 0

Top == stk[Len(stk)]
Stable == pend = <<>> /\ IF stk = <<>> THEN TRUE ELSE ~IsCall(Top)

(* Both interpreters run one handler with the same outcome. *)
Handler(o) ==
    /\ Stable /\ stk # <<>> /\ steps < MaxSteps
    /\ o \in Outs(Top)
    /\ LET t == Tgt(Top, o) f == FlatStep(fpos, o) IN
       /\ ntrace' = Append(ntrace, <<Top, o, Act(Top, o)>>)
       /\ IF IsExit(t) THEN stk' = Front(stk) /\ pend' = [x |-> ExitOut(t)]
          ELSE IF t = FIN THEN stk' = <<>> /\ pend' = <<>>
          ELSE stk' = Append(Front(stk), t) /\ pend' = <<>>
       /\ fpos' = f.to
       /\ ftrace' = Append(ftrace, <<Last(fpos), o, f.acts>>)
    /\ steps' = steps + 1

(* Nested internal steps (no handler runs, nothing is committed). *)
Push ==
    /\ pend = <<>> /\ stk # <<>> /\ IsCall(Top)
    /\ stk' = Append(stk, Start(Callee(Top)))
    /\ UNCHANGED <<pend, ntrace, fpos, ftrace, steps>>

(* The caller's call state takes the exit outcome: its actions join the    *)
(* last handler event, because the flat graph commits them together.      *)
Pop ==
    /\ pend # <<>>
    /\ LET c == Top x == pend.x t == Tgt(c, x)
           last == ntrace[Len(ntrace)]
       IN  /\ ntrace' = [ntrace EXCEPT ![Len(ntrace)] = <<last[1], last[2], last[3] \o Act(c, x)>>]
           /\ IF IsExit(t) THEN stk' = Front(stk) /\ pend' = [x |-> ExitOut(t)]
              ELSE IF t = FIN THEN stk' = <<>> /\ pend' = <<>>
              ELSE stk' = Append(Front(stk), t) /\ pend' = <<>>
    /\ UNCHANGED <<fpos, ftrace, steps>>

Done == stk = <<>> /\ pend = <<>> /\ UNCHANGED vars
Bound == steps = MaxSteps /\ Stable /\ UNCHANGED vars

Next == (\E o \in {"go", "a", "b", "z"} : Handler(o)) \/ Push \/ Pop \/ Done \/ Bound

Spec == Init /\ [][Next]_vars

----------------------------------------------------------------------------
(* Between handlers, the flat position is the nested call path. *)
SamePosition == Stable => fpos = stk   \* both are <<>> after FIN

(* Same handlers, outcomes and actions, in the same order. *)
SameTrace == Stable => ntrace = ftrace

(* The kernel sees only plain states: the flat position is never a call. *)
FlatIsPlain == fpos # FFIN => ~IsCall(Last(fpos))

(* A flat state carries its call site: it is a path from the main graph,  *)
(* so the two calls of S are different flat states (and get different     *)
(* promise ids).                                                           *)
CallSitesDistinct == fpos # FFIN => GraphOf(fpos[1]) = "main"

(* Reach witness: the second call of S reaches T. *)
SecondCall == fpos = <<"call2", "u1", "t0">>

(* Reach witness: an exit from T unwinds through S into main in one commit. *)
Unwound == \E i \in 1..Len(ftrace) : ftrace[i][1] = "t0" /\ ftrace[i][3] = <<"et", "es", "ec">>

=============================================================================
