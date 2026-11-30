----------------------------- MODULE Workspace -----------------------------
(***************************************************************************)
(* The effect recovery contract for workspace files.                      *)
(*                                                                         *)
(* An agent emits write W1 to a file, waits for it, then emits write W2 to *)
(* the same file.  Both are idempotent, so the engine retries a lost       *)
(* invocation, and a worker declared lost may still run (a zombie).        *)
(* Idempotent is not enough: a late repeat of W1 that lands after W2 would *)
(* overwrite W2 (a lost update), though each write alone is idempotent.    *)
(*                                                                         *)
(* Contract: an invocation fixes, when it is first dispatched, the file    *)
(* version it is based on.  A write applies only to that version (compare  *)
(* and swap); finding its own write already applied is success (the        *)
(* idempotent repeat); anything else is a conflict, reported, never        *)
(* applied.  The graph needs no new abstraction for this: it is part of    *)
(* the effect's recovery contract.  Follows docs/plans/execution-model.md  *)
(* section 13, item 4.                                                     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANT MaxFaults

Writes == {"w1", "w2"}
NOBASE == 99

VARIABLES
    file,     \* [ver, by]: the file's version and the write that made it
    st,       \* write -> "none" (not emitted), "running", "retry", "done", "conflict"
    ep,       \* write -> current invocation epoch
    base,     \* write -> the version it is based on, fixed at first dispatch
    tasks,    \* worker tasks <<write, epoch>> handed out (live or zombie)
    faults,
    applied,  \* history: writes in the order they changed the file
    refused   \* history: writes whose attempt got a conflict

vars == <<file, st, ep, base, tasks, faults, applied, refused>>

Init ==
    /\ file = [ver |-> 0, by |-> "none"]
    /\ st = [w \in Writes |-> IF w = "w1" THEN "running" ELSE "none"]
    /\ ep = [w \in Writes |-> IF w = "w1" THEN 1 ELSE 0]
    /\ base = [w \in Writes |-> IF w = "w1" THEN 0 ELSE NOBASE]
    /\ tasks = {<<"w1", 1>>}
    /\ faults = 0
    /\ applied = <<>>
    /\ refused = {}

(* The agent emits W2 only after W1 has settled (it waits for it). *)
EmitW2 ==
    /\ st["w1"] \in {"done", "conflict"} /\ st["w2"] = "none"
    /\ st' = [st EXCEPT !["w2"] = "running"]
    /\ ep' = [ep EXCEPT !["w2"] = 1]
    /\ base' = [base EXCEPT !["w2"] = file.ver]
    /\ tasks' = tasks \cup {<<"w2", 1>>}
    /\ UNCHANGED <<file, faults, applied, refused>>

(* The report settles the write only for its current epoch. *)
Settle(w, t, res) ==
    st' = IF t[2] = ep[w] /\ st[w] \in {"running", "retry"} THEN [st EXCEPT ![w] = res] ELSE st

(* A worker performs its write against the version fixed for it. *)
Apply(t) ==
    LET w == t[1] IN
    /\ t \in tasks
    /\ tasks' = tasks \ {t}
    /\ IF file.ver = base[w]
         THEN /\ file' = [ver |-> file.ver + 1, by |-> w]
              /\ applied' = applied \o <<w>>
              /\ Settle(w, t, "done")
              /\ UNCHANGED refused
         ELSE /\ UNCHANGED <<file, applied>>
              /\ IF file.by = w /\ file.ver = base[w] + 1
                   THEN Settle(w, t, "done") /\ UNCHANGED refused
                   ELSE Settle(w, t, "conflict") /\ refused' = refused \cup {w}
    /\ UNCHANGED <<ep, base, faults>>

(* Fault: the engine declares a running invocation lost; its worker may    *)
(* still run (zombie).                                                     *)
Lose(w) ==
    /\ faults < MaxFaults /\ st[w] = "running"
    /\ st' = [st EXCEPT ![w] = "retry"]
    /\ faults' = faults + 1
    /\ UNCHANGED <<file, ep, base, tasks, applied, refused>>

(* Retry: a new epoch, the same base version. *)
Retry(w) ==
    /\ st[w] = "retry"
    /\ st' = [st EXCEPT ![w] = "running"]
    /\ ep' = [ep EXCEPT ![w] = @ + 1]
    /\ tasks' = tasks \cup {<<w, ep[w] + 1>>}
    /\ UNCHANGED <<file, base, faults, applied, refused>>

Done == tasks = {} /\ \A w \in Writes : st[w] \in {"done", "conflict"} /\ UNCHANGED vars

Next == EmitW2 \/ (\E t \in tasks : Apply(t)) \/ (\E w \in Writes : Lose(w) \/ Retry(w)) \/ Done

Spec == Init /\ [][Next]_vars

----------------------------------------------------------------------------
TypeOK == file.ver \in 0..4 /\ \A w \in Writes : st[w] \in {"none", "running", "retry", "done", "conflict"}

(* No lost update: once W2 has changed the file, nothing changes it again. *)
NoLostUpdate == \A i \in 1..Len(applied) : applied[i] = "w2" => i = Len(applied)

(* Each write changes the file at most once, however often it is retried. *)
AppliedOnce == \A w \in Writes : Cardinality({i \in 1..Len(applied) : applied[i] = w}) <= 1

(* Reach: a zombie of W1 tries to write after W2 and gets a conflict. *)
ZombieRefused == "w1" \in refused /\ file.by = "w2"

=============================================================================
