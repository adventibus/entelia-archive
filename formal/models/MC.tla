-------------------------------- MODULE MC --------------------------------
(* Engine models: the engine with its properties, over an instance graph, *)
(* and the witnesses of models/reach.txt.                                  *)
EXTENDS Properties, Instances

RetriedInvocation   == \E p \in DOMAIN journal : journal[p].ep >= 2
ReconciledUnknown   == \E p \in DOMAIN journal : journal[p].src = "reconcile" /\ journal[p].st # "absent"
FencedAbsent        == \E p \in DOMAIN journal : journal[p].st = "absent"
StaleReportRejected == \E x \in receipts : x.st = "rejected"
ResultAfterCancel   == \E p \in DOMAIN journal : journal[p].st = "after_cancel"
ObservedUnknown     == \E p \in DOMAIN prom : prom[p].obs = "unknown"
MessageConsumed     == \E x \in log : x.msgs # {}
SubtreeKilled       == \A a \in Agents : agent[a].life = "killed"
ChildTerminatedByParent == \E a \in Agents \ Roots : agent[a].life = "done" /\ agent[a].how = "signal"
                           /\ \E x \in log : x.s = "p1"
StoppedWithResultInFlight == \E a \in Agents : agent[a].life = "stopped" /\ \E r \in rep : r.a = a
SpawnRefused        == \E p \in DOMAIN prom : prom[p].kind = "child" /\ prom[p].obs = "fail"
BackgroundWork      == \E x \in log : x.s = "w" /\ x.o = "again"
                       /\ \E p \in DOMAIN prom : p[2] = 0 /\ prom[p].kind = "effect" /\ prom[p].obs = "pending"
QuorumByDeadline    == \E x \in log : x.s = "w" /\ \E p \in DOMAIN prom : p[2] = x.k - 1 /\ prom[p].kind = "effect"
                       /\ prom[p].obs = "pending" /\ \E q \in DOMAIN prom : prom[q].kind = "timer" /\ prom[q].obs = "ok"
=============================================================================
