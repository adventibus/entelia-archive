---------------------------- MODULE Composition ----------------------------
(***************************************************************************)
(* Subgraph composition is compile-time flattening, not a node type.       *)
(*                                                                         *)
(* A call state names a subgraph, passes it promise references as          *)
(* parameters (by value, when the call is entered), and maps the           *)
(* subgraph's exit outcomes to its own transitions.  A subgraph leaves     *)
(* through EXIT transitions.  Names are local to a call: a subgraph sees   *)
(* only its own bindings and its parameters, never the caller's names.     *)
(*                                                                         *)
(* The compiler flattens: a flat state is the path of call states down to  *)
(* a plain state; a name is bound in the scope of that path, so two calls, *)
(* or two entries of one call, never share bindings; entering a call       *)
(* starts its scope afresh and binds its parameters from the caller's      *)
(* scope; an exit becomes one flat transition whose actions are the exit's *)
(* actions followed by the caller's, in one commit.                        *)
(*                                                                         *)
(* This module runs a nested interpreter (a call stack of frames, each     *)
(* with its own bindings; push and pop are internal steps) and the flat    *)
(* interpreter in lockstep on the same handler outcomes, and checks that   *)
(* between handlers they agree on the position and, for every handler run, *)
(* on its state, outcome, the effects emitted (in order) and the promise   *)
(* behind each name its join reads.                                        *)
(*                                                                         *)
(* Instance (one handler step per arrow):                                  *)
(*   main: n0 -go/emit ex->x-> call1(S, in := x)                           *)
(*         call1 -ok/emit ec->c-> n1 [reads x]   call1 -err-> FIN          *)
(*         n1 -again-> call1 (a repeated call)   n1 -go-> call2(S, in := x)*)
(*         call2 -ok, err-> FIN                                            *)
(*   S:    u0 [reads in] -a/emit ea->x-> u1      (S's own x)               *)
(*         u0 -retry/emit er->x-> u0 (a loop inside S)   u0 -b-> EXIT err  *)
(*         u1 calls T;  u1 -ok/emit es->x-> EXIT ok                        *)
(*   T:    t0 -z/emit et->w-> EXIT ok                                      *)
(* Assumption: no subgraph starts with a call state (at most one call is   *)
(* entered per transition).  Follows docs/plans/execution-model.md §2.     *)
(***************************************************************************)
EXTENDS Naturals, Sequences, TLC

CONSTANT MaxSteps   \* bound on handler steps

Front(q) == SubSeq(q, 1, Len(q) - 1)
Last(q)  == q[Len(q)]

FIN == "FIN"
IsExit(t)  == t \in {"EXIT_ok", "EXIT_err"}
ExitOut(t) == IF t = "EXIT_ok" THEN "ok" ELSE "err"
UNBOUND == "unbound"

AllStates == {"n0", "call1", "n1", "call2", "u0", "u1", "t0"}
AllOuts   == {"go", "again", "a", "b", "retry", "z", "ok", "err"}
Start(g)   == CASE g = "main" -> "n0" [] g = "S" -> "u0" [] g = "T" -> "t0"
Callee(s)  == CASE s \in {"call1", "call2"} -> "S" [] s = "u1" -> "T" [] OTHER -> "none"
IsCall(s)  == Callee(s) # "none"
GraphOf(s) == CASE s \in {"n0", "call1", "n1", "call2"} -> "main"
                [] s \in {"u0", "u1"} -> "S"
                [] s = "t0" -> "T"
Params(g)  == IF g = "S" THEN {"in"} ELSE {}
Arg(c, p)  == "x"                      \* call1 and call2 pass the caller's x as in
Reads(s)   == CASE s = "n1" -> {"x"} [] s = "u0" -> {"in"} [] OTHER -> {}

Outs(s) == CASE s = "n0" -> {"go"}  [] s = "n1" -> {"again", "go"}
             [] s = "u0" -> {"a", "b", "retry"} [] s = "t0" -> {"z"}
             [] s \in {"call1", "call2"} -> {"ok", "err"}
             [] s = "u1" -> {"ok"}

Tgt(s, o) == CASE s = "n0" -> "call1"
               [] s = "call1" -> IF o = "ok" THEN "n1" ELSE FIN
               [] s = "n1" -> IF o = "again" THEN "call1" ELSE "call2"
               [] s = "call2" -> FIN
               [] s = "u0" -> (CASE o = "a" -> "u1" [] o = "retry" -> "u0" [] OTHER -> "EXIT_err")
               [] s = "u1" -> "EXIT_ok"
               [] s = "t0" -> "EXIT_ok"

(* An action emits effect e and binds its promise to name b in the scope *)
(* of the state that declares it.                                        *)
Em(e, b) == [e |-> e, b |-> b]
Act(s, o) == CASE s = "n0" -> <<Em("ex", "x")>>
               [] s = "u0" /\ o = "a" -> <<Em("ea", "x")>>
               [] s = "u0" /\ o = "retry" -> <<Em("er", "x")>>
               [] s = "u1" -> <<Em("es", "x")>>
               [] s = "t0" -> <<Em("et", "w")>>
               [] s = "call1" /\ o = "ok" -> <<Em("ec", "c")>>
               [] OTHER -> <<>>

Effs(A)   == [i \in 1..Len(A) |-> A[i].e]
Tok(k, e) == <<k, e>>                  \* the promise an action creates at handler step k

(* The compiler's scope rule: a subgraph's joins read only its own names   *)
(* and its parameters.                                                      *)
BoundIn(g) == UNION {{Act(s, o)[i].b : i \in 1..Len(Act(s, o))} :
                     <<s, o>> \in {so \in AllStates \X AllOuts : GraphOf(so[1]) = g /\ so[2] \in Outs(so[1])}}
ASSUME \A s \in AllStates : Reads(s) \subseteq BoundIn(GraphOf(s)) \cup Params(GraphOf(s))

----------------------------------------------------------------------------
Look(env, key) == IF key \in DOMAIN env THEN env[key] ELSE UNBOUND

(* Nested bindings: a frame's names. *)
NBind(env, A, k) ==
    LET f[i \in 0..Len(A)] == IF i = 0 THEN env ELSE (A[i].b :> Tok(k, A[i].e)) @@ f[i - 1]
    IN  f[Len(A)]

(* Flat bindings: keys <<scope, name>>; acts carry the scope they bind in. *)
FBind(env, A, k) ==
    LET f[i \in 0..Len(A)] == IF i = 0 THEN env
                              ELSE (<<A[i].sc, A[i].a.b>> :> Tok(k, A[i].a.e)) @@ f[i - 1]
    IN  f[Len(A)]

(* The compiler's flat transition from the state at the end of path pre ++ <<s>>: *)
(* pop through exits, collecting actions with their scope, until a target   *)
(* in some enclosing graph.                                                 *)
RECURSIVE Resolve(_, _, _, _)
Resolve(pre, s, o, acc) ==
    LET t == Tgt(s, o)
        A == acc \o [i \in 1..Len(Act(s, o)) |-> [a |-> Act(s, o)[i], sc |-> pre]]
    IN  IF IsExit(t) THEN Resolve(Front(pre), Last(pre), ExitOut(t), A)
        ELSE [to |-> IF t = FIN THEN <<>> ELSE Append(pre, t), sc |-> pre, acts |-> A]

(* Entering a call: descend to the subgraph's start in a fresh scope whose *)
(* parameters are bound from the caller's scope.                           *)
Enter(r) ==
    IF r.to # <<>> /\ IsCall(Last(r.to))
      THEN [to |-> Append(r.to, Start(Callee(Last(r.to)))), call |-> Last(r.to), sc |-> r.sc, acts |-> r.acts]
      ELSE [to |-> r.to, call |-> "none", sc |-> r.sc, acts |-> r.acts]

Under(key, ns) == Len(key[1]) >= Len(ns) /\ SubSeq(key[1], 1, Len(ns)) = ns

EnterScope(env, r) ==
    IF r.call = "none" THEN env
    ELSE LET ns   == Append(r.sc, r.call)
             kept == {key \in DOMAIN env : ~Under(key, ns)}
             new  == {<<ns, p>> : p \in Params(Callee(r.call))}
         IN  [key \in kept \cup new |->
                IF key \in kept THEN env[key] ELSE Look(env, <<r.sc, Arg(r.call, key[2])>>)]

----------------------------------------------------------------------------
VARIABLES
    stk,      \* nested: call stack of frames [st, env]
    pend,     \* nested: an exit being unwound: [x |-> outcome] or <<>>
    ntrace,   \* nested: handler events <<state, outcome, effects, reads>>
    fpos,     \* flat: current flat state (a path), <<>> after FIN
    fenv,     \* flat: bindings keyed <<scope, name>>
    ftrace,   \* flat: handler events
    steps

vars == <<stk, pend, ntrace, fpos, fenv, ftrace, steps>>

Init ==
    /\ stk = <<[st |-> "n0", env |-> <<>>]>> /\ pend = <<>> /\ ntrace = <<>>
    /\ fpos = <<"n0">> /\ fenv = <<>> /\ ftrace = <<>> /\ steps = 0

Top    == stk[Len(stk)]
Stable == pend = <<>> /\ IF stk = <<>> THEN TRUE ELSE ~IsCall(Top.st)
NReads(F) == [n \in Reads(F.st) |-> Look(F.env, n)]
FReads    == [n \in Reads(Last(fpos)) |-> Look(fenv, <<Front(fpos), n>>)]

(* A nested frame moves to target t of its own graph. *)
NMove(t, env) ==
    IF IsExit(t) THEN stk' = Front(stk) /\ pend' = [x |-> ExitOut(t)]
    ELSE IF t = FIN THEN stk' = <<>> /\ pend' = <<>>
    ELSE stk' = Append(Front(stk), [st |-> t, env |-> env]) /\ pend' = <<>>

(* Both interpreters run one handler with the same outcome. *)
Handler(o) ==
    /\ Stable /\ stk # <<>> /\ steps < MaxSteps
    /\ o \in Outs(Top.st)
    /\ LET F == Top
           A == Act(F.st, o)
           r == Enter(Resolve(Front(fpos), Last(fpos), o, <<>>))
       IN  /\ ntrace' = Append(ntrace, <<F.st, o, Effs(A), NReads(F)>>)
           /\ NMove(Tgt(F.st, o), NBind(F.env, A, steps))
           /\ ftrace' = Append(ftrace, <<Last(fpos), o, [i \in 1..Len(r.acts) |-> r.acts[i].a.e], FReads>>)
           /\ fpos' = r.to
           /\ fenv' = EnterScope(FBind(fenv, r.acts, steps), r)
    /\ steps' = steps + 1

(* Nested internal steps: no handler runs, nothing is committed. *)
Push ==
    /\ pend = <<>> /\ stk # <<>> /\ IsCall(Top.st)
    /\ LET c == Top.st IN
       stk' = Append(stk, [st |-> Start(Callee(c)),
                           env |-> [p \in Params(Callee(c)) |-> Look(Top.env, Arg(c, p))]])
    /\ UNCHANGED <<pend, ntrace, fpos, fenv, ftrace, steps>>

(* The caller's call state takes the exit outcome; its actions belong to   *)
(* the same handler step, because the flat graph commits them together.   *)
Pop ==
    /\ pend # <<>>
    /\ LET c == Top.st  x == pend.x  A == Act(c, x)  last == ntrace[Len(ntrace)] IN
       /\ ntrace' = [ntrace EXCEPT ![Len(ntrace)] = <<last[1], last[2], last[3] \o Effs(A), last[4]>>]
       /\ NMove(Tgt(c, x), NBind(Top.env, A, steps - 1))
    /\ UNCHANGED <<fpos, fenv, ftrace, steps>>

Done  == stk = <<>> /\ pend = <<>> /\ UNCHANGED vars
Limit == steps = MaxSteps /\ Stable /\ UNCHANGED vars

Next == (\E o \in {"go", "again", "a", "b", "retry", "z"} : Handler(o)) \/ Push \/ Pop \/ Done \/ Limit

Spec == Init /\ [][Next]_vars

----------------------------------------------------------------------------
(* Between handlers, the flat position is the nested call path. *)
SamePosition == Stable => fpos = [i \in 1..Len(stk) |-> stk[i].st]

(* Same handlers, outcomes, effects in order, and the same promise behind  *)
(* every name each join reads.                                             *)
SameTrace == Stable => ntrace = ftrace

(* The kernel sees only plain states. *)
FlatIsPlain == fpos # <<>> => ~IsCall(Last(fpos))

(* A flat state carries its call site: a path from the main graph. *)
CallSitesDistinct == fpos # <<>> => GraphOf(fpos[1]) = "main"

(* Reach witnesses. *)
Unwound    == \E i \in 1..Len(ftrace) : ftrace[i][1] = "t0" /\ ftrace[i][3] = <<"et", "es", "ec">>
SecondCall == fpos = <<"call2", "u1", "t0">>
Reentered  == \E i \in 1..Len(ftrace) : ftrace[i][1] = "n1" /\ ftrace[i][2] = "again"
                 /\ \E j \in (i + 1)..Len(ftrace) : ftrace[j][1] = "u0"
SubLoop    == \E i \in 1..Len(ftrace) : ftrace[i][1] = "u0" /\ ftrace[i][2] = "retry"

=============================================================================
