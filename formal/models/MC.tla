-------------------------------- MODULE MC --------------------------------
(* Engine models: the engine with its properties, over an instance graph, *)
(* and the witnesses of models/reach.txt.                                  *)
EXTENDS Properties, Instances
ASSUME WellFormed

CONSTANT LiveBody   \* liveness runs: the body acts when it can (does not return pending)

\* The liveness assumption about bodies: when some shape of the state is possible on the snapshot
\* (a join whose condition holds, or any other action), the body does not return pending.
\* In P the body waits (returns pending) until it sees a message or a resolution, so live-P exercises
\* activation after pending; elsewhere it acts whenever some shape is possible.
MCMustAct(a, s, sn) ==
    /\ LiveBody
    /\ \E tr \in MCTrans(s) : tr.act.k # "join" \/ KS!CondHolds(a, tr.act.cond, KS!Norm(a, sn.seq))
    /\ Instance = "P" /\ s \in {"w", "w2"} => sn.msgs # {} \/ \E p \in DOMAIN sn.obs : sn.obs[p].st # "pending"

\* Journal witnesses.
RetriedInvocation   == \E p \in DOMAIN journal : journal[p].ep >= 2
ReconciledUnknown   == \E p \in DOMAIN journal : journal[p].src = "reconcile" /\ journal[p].st # "absent"
FencedAbsent        == \E p \in DOMAIN journal : journal[p].st = "absent"
StaleReportRejected == \E x \in receipts : x.st = "rejected"
ResultAfterCancel   == \E p \in DOMAIN journal : journal[p].st = "after_cancel"
ObservedUnknown     == \E p \in DOMAIN prom : prom[p].obs = "unknown"
OperatorDecided     == \E p \in DOMAIN journal : journal[p].dec # NONE
TruthAfterDecision  == \E p \in DOMAIN journal : journal[p].dec # NONE /\ journal[p].st \in {"done_ok", "done_fail"}
RetriedWithSameArgs == \E x, y \in exec : x.p = y.p /\ x.ep # y.ep
FaultThenCommitted  == \E y \in receipts : y.st = "faulted" /\ \E c \in commits : c.a = y.a /\ c.k = y.k
InvalidRefused      == \E y \in receipts : y.st = "invalid"
OrJoinCommitted     == \E x \in log : x.act.k = "join" /\ x.act.cond.comb = "or" /\ x.joined # {}
DroppedJoined       == \E x \in log : x.act.k = "drop" /\ \E p \in DOMAIN prom : prom[p].joined # {} /\ p \notin lab[x.a]["x"]
CancelCommitted     == \E x \in log : x.act.k = "cancel" /\ \E p \in DOMAIN prom : prom[p].obs = "cancelled" /\ prom[p].kind = "effect"
StoppedWithResultInFlight == \E a \in Agents : agent[a].life = "stopped" /\ \E r \in rep : r.a = a
RepeatedStopCont    == \E a \in Agents : stops[a] >= 2 /\ agent[a].life = "active"

\* Lists, labels, joins.
EmittedNone   == \E x \in log : x.act.k = "emit" /\ x.ids = {}
EmittedMax    == \E x \in log : x.act.k = "emit" /\ Cardinality(x.ids) = 2
JoinedEmpty   == \E x \in log : x.act.k = "join" /\ x.joined = {}
JoinLeftRunning == \E x \in log : x.s = "w" /\ x.act.k = "join" /\ x.joined # {}
                     /\ \E p \in KS!Owned(x.a) : prom[p].kind = "effect" /\ p \notin x.joined /\ ~(KS!SetAt(p, x.m))
QuorumTookEarliest == \E x \in log : x.s = "w" /\ x.act.k = "join"
                        /\ \E p \in KS!Owned(x.a) : KS!OkAt(p, x.m) /\ p \notin x.taken /\ prom[p].kind = "effect"
LateJoinedLater == \E x \in log : x.s = "late" /\ x.act.k = "join" /\ x.joined # {}
TimerBoundedJoin == \E x \in log : x.s = "w" /\ x.act.k = "go"
                      /\ \E p \in KS!Owned(x.a) : prom[p].kind = "timer" /\ KS!SetAt(p, x.m)
FinishWaitedForRest == \E a \in Agents : agent[a].life = "terminating" /\ agent[a].how = "finish"
                         /\ \E p \in KS!Open(a) : prom[p].kind = "effect"
PendingThenWoken  == \E x \in pendings : \E c \in commits : c.a = x.a /\ c.k = x.k /\ c.sn.seq > x.sq
TimersCancelledAtFinish == \E p \in DOMAIN prom : prom[p].kind = "timer" /\ prom[p].obs = "cancelled"
                             /\ agent[prom[p].owner].how = "finish"

\* Activation and messages.
EventDuringRun    == \E a \in Agents : lease[a].held /\ snap[a] # NOSNAP /\ seq[a] > snap[a].seq
PendingThenCommit == \E x \in pendings : \E c \in commits : c.a = x.a /\ c.k = x.k
WokeByMessage     == \E x \in pendings : \E c \in commits : c.a = x.a /\ c.k = x.k /\ c.sn.msgs # {}
MessageConsumed   == \E x \in log : x.msgs # {}
ReadNotConsumed   == \E c \in commits : c.sn.msgs # {} /\ c.msgs = {}

\* Children.
SecondChildSpawned == agent["k2"].life # "absent" /\ \E p \in DOMAIN prom : prom[p].child = "k2" /\ p[2] = 2
ThirdSpawnRefused  == \E p \in DOMAIN prom : prom[p].kind = "child" /\ prom[p].child = NONE /\ prom[p].obs = "fail"
ChildFailedJoined  == \E p \in DOMAIN prom : prom[p].kind = "child" /\ prom[p].child # NONE
                        /\ prom[p].obs = "fail" /\ prom[p].joined # {}
ChildTerminatedByParent == \E a \in Agents \ Roots : agent[a].life = "done" /\ agent[a].how = "signal"
SubtreeKilled      == \A a \in Agents : agent[a].life \in {"killed", "absent"} /\ agent["r"].life = "killed"
ChildTerminatedByParentT == agent["k"].life = "done" /\ agent["k"].how = "signal" /\ agent["r"].life = "done"
TerminatedAfterWorkerFault == faults >= 1 /\ \A a \in Agents : agent[a].life \in KS!Terminal
=============================================================================
