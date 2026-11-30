----------------------------- MODULE Instances -----------------------------
(***************************************************************************)
(* The small graphs the models check, selected by the constant Instance.   *)
(*                                                                         *)
(*  A  one agent, one effect:                                              *)
(*       s1 -go/emit e1->x-> s2 [All x] -done-> FIN                        *)
(*  B  parallel effects, a timer, a quorum with a deadline, a loop:        *)
(*       p -fan/emit e1 x2, e2 ->x, timer->dl-> w [Quorum 2 of x | dl]     *)
(*       w -again-> p   (earlier effects finish in the background)         *)
(*       w -done/cancel x-> FIN                                            *)
(*  C  two effects joined; the policies come from the model:               *)
(*       q -go/emit ea, eb ->x-> v [All x] -done-> FIN                     *)
(*  D  parent and child; the parent signals its child; the child waits     *)
(*     for messages:                                                       *)
(*       p0 -spawn/spawn kid, emit e1->x-> p1 [All x]                      *)
(*       p1 -stop/signal TERM to kid-> p2 [All kid] -done-> FIN            *)
(*       c0 -work/emit e2->y-> c1 [Message] -again-> c1, -done-> FIN       *)
(*  M  mutual spawn: A spawns B, B spawns A, a third level is refused      *)
(***************************************************************************)
EXTENDS Graph

CONSTANTS Instance, PolicyA, PolicyB   \* PolicyA/PolicyB: the policies of ea/eb in C

MCAgents == CASE Instance = "D" -> {"r", "k"} [] Instance = "M" -> {"r", "k1", "k2"} [] OTHER -> {"r"}
MCRoots  == {"r"}
MCStates == CASE Instance = "A" -> {"s1", "s2"}
              [] Instance = "B" -> {"p", "w"}
              [] Instance = "C" -> {"q", "v"}
              [] Instance = "D" -> {"p0", "p1", "p2", "c0", "c1"}
              [] Instance = "M" -> {"a0", "a1", "b0", "b1"}
MCStartOf(a) == CASE Instance = "A" -> "s1" [] Instance = "B" -> "p" [] Instance = "C" -> "q"
                  [] Instance = "D" -> IF a = "r" THEN "p0" ELSE "c0"
                  [] Instance = "M" -> IF a = "k1" THEN "b0" ELSE "a0"
MCOutcomes(s) == CASE s = "s1" -> {"go"} [] s = "s2" -> {"done"}
                   [] s = "p" -> {"fan"} [] s = "w" -> {"again", "done"}
                   [] s = "q" -> {"go"} [] s = "v" -> {"done"}
                   [] s = "p0" -> {"spawn"} [] s = "p1" -> {"stop"} [] s = "p2" -> {"done"}
                   [] s = "c0" -> {"work"} [] s = "c1" -> {"again", "done"}
                   [] s \in {"a0", "b0"} -> {"call", "stop"} [] s \in {"a1", "b1"} -> {"done"}
MCTarget(s, o) == CASE s = "s1" -> "s2" [] s = "p" -> "w"
                    [] s = "w" -> IF o = "again" THEN "p" ELSE FIN
                    [] s = "q" -> "v" [] s = "p0" -> "p1" [] s = "p1" -> "p2" [] s = "c0" -> "c1"
                    [] s = "c1" -> IF o = "again" THEN "c1" ELSE FIN
                    [] s = "a0" -> IF o = "call" THEN "a1" ELSE FIN
                    [] s = "b0" -> IF o = "call" THEN "b1" ELSE FIN
                    [] OTHER -> FIN
MCActs(s, o) == CASE s = "s1" -> <<Eff("e1", "x", 1)>>
                  [] s = "p" -> <<Eff("e1", "x", 2), Eff("e2", "x", 1), Tmr("dl")>>
                  [] s = "w" /\ o = "done" -> <<Cnl("x")>>
                  [] s = "q" -> <<Eff("ea", "x", 1), Eff("eb", "x", 1)>>
                  [] s = "p0" -> <<Spw("kid"), Eff("e1", "x", 1)>>
                  [] s = "p1" -> <<Sig("kid", "TERM")>>
                  [] s = "c0" -> <<Eff("e2", "y", 1)>>
                  [] s \in {"a0", "b0"} /\ o = "call" -> <<Spw("kid")>>
                  [] OTHER -> <<>>
MCJoinOf(s) == CASE s = "s2" -> Jn("All", {"x"}, 0, NONE)
                 [] s = "w" -> Jn("Quorum", {"x"}, 2, "dl")
                 [] s = "v" -> Jn("All", {"x"}, 0, NONE)
                 [] s = "p1" -> Jn("All", {"x"}, 0, NONE)
                 [] s = "p2" -> Jn("All", {"kid"}, 0, NONE)
                 [] s = "c1" -> Jn("Message", {}, 0, NONE)
                 [] s \in {"a1", "b1"} -> Jn("All", {"kid"}, 0, NONE)
                 [] OTHER -> Jn("Ready", {}, 0, NONE)
MCBinds   == {"x", "dl", "kid", "y"}
MCCtxs    == IF Instance \in {"A", "C"} THEN {"c0", "c1"} ELSE {"c0"}
MCEffects == CASE Instance = "C" -> {"ea", "eb"} [] Instance = "M" -> {} [] Instance = "A" -> {"e1"}
               [] OTHER -> {"e1", "e2"}
MCPolicyOf(e) == CASE e = "ea" -> PolicyA [] e = "eb" -> PolicyB
                   [] e = "e2" -> "non_repeatable" [] OTHER -> "idempotent"
MCChildFor(a, b) == CASE Instance = "D" /\ a = "r" /\ b = "kid" -> "k"
                      [] Instance = "M" /\ a = "r" /\ b = "kid" -> "k1"
                      [] Instance = "M" /\ a = "k1" /\ b = "kid" -> "k2"
                      [] OTHER -> NONE

ASSUME WellFormed
=============================================================================
