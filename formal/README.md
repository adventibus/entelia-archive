# The entelia execution semantics

This directory is the normative specification of how entelia executes agents. It answers three
questions:

| Question | Answered by |
|---|---|
| What is a correct agent execution? | `specs/Kernel.tla` |
| Does it stay correct with workers, a store and failures? | `specs/Engine.tla` + refinement (`specs/Properties.tla`) |
| Does the Rust implementation follow it? | state-space conformance of `core/kernel/src/exec.rs` and `core/engine/src/exec.rs` (§9); not yet the running engine |

The specification is checked with TLC on small instances (§10). A pass means TLC explored every
ordering of the modelled steps in those instances and found no violation; it is not a proof for all
sizes, and it says nothing yet about the Rust code.

Out of scope: workspace files (a workspace is an ordinary filesystem resource that effects change;
its consistency is each effect's contract), subgraph composition (the SDK composes definitions and
submits an ordinary agent definition), SDK syntax, and queue scheduling policy.

```
specs/Graph.tla       the graph: states, their declarations (to, uses), actions; what the compiler accepts
specs/Kernel.tla      the ideal machine: six actions, no workers or failures; kernel guarantees
specs/Engine.tla      the distributed machine: workers, leases, store, journal, failures
specs/Properties.tla  refinement, engine safety, liveness and their assumptions
models/               the instance graphs (Instances.tla), the TLC runs (*.cfg), reach witnesses;
                      models/extended/ holds optional long runs that make check skips
mutations.txt         planted bugs, each with the property that must catch it
tools/verify.py       the runner (pinned TLC, no other dependency); tools/models.py writes models/*.cfg
results/              TLC output of the last run
```

---

## 1. Graph model

An agent is a graph of states. A state **declares** what it may do — `To(s)`, the states it may go to
(and $\mathsf{FIN}$, $\mathsf{FAIL}$), and `Uses(s)`, the imports it may start with a maximum per
transition (an effect, or `child` for spawned agents). Its handler **decides**, at run time, what it
does. A handler run ends in exactly one of:

* a **transition**: a target and **one** action, the next context, the messages it consumes;
* **pending**: nothing commits (the engine runs the handler again on the agent's next event, §4);
* a **fault**.

| Action | Effect when the transition commits |
|---|---|
| `go` | none |
| `emit(items, l)` | items are `n ∈ lo..hi` invocations of an effect (arguments from the handler) or a timer; their promises join label `l` |
| `spawn(l)` | `n ∈ lo..hi` children `ChildFor(p)` (a spawn the limits refuse fails at once); their promises join `l` |
| `join(cond)` | record, on the run's view, the promises the condition takes (below) |
| `cancel(sel)`, `signal(sel, g)`, `drop(sel)` | cancel the selected open promises (a child gets TERM); send STOP/CONT/TERM/KILL to the selected children; remove the selected promises from their label |
| `finish`, `fail` | the agent becomes terminating (how: finish / fail); its own pending timers are cancelled |

The model checks a finite set of **transition shapes** per state, `Trans(s)` — the choices a handler
may make, each within the declaration (`WellFormed`, assumed by every model). Counts, arguments, the
next context and the consumed messages are chosen by the handler.

**Ids.** A promise id is $\langle a, k, n \rangle$ — agent, step of the committed transition, position
in its list — issued when the transition commits. A child's slot is `ChildFor` of its spawn promise,
so a loop that spawns again starts another child.

**Selections and joins.** A selection is a label filtered by kind (effect, timer, child) and by joined
(any, unjoined, joined). "Resolved" is any final resolution (ok, fail, unknown, cancelled).

| Rule | Holds on the view when | Takes |
|---|---|---|
| `All(S)` | every promise in S resolved | all of S |
| `Any(S)` | at least one resolved | the resolved ones |
| `First(S)` | at least one resolved ok | the ok one resolved earliest |
| `Quorum(q, S)` | at least q resolved ok | the q ok ones resolved earliest |

`And`/`Or` combine rules (all hold / at least one holds; the union of what the holding rules take). A
join records what its rules take minus what the agent joined before; it may record nothing. "Earliest"
is by event number (below), then by id; ok resolutions never share a number.

## 2. Runtime state

## 2. Runtime state

The whole state is $M = (K, D, W)$ plus verification history $H$.

| Part | Variable | Meaning | Changed by | Durable |
|---|---|---|---|---|
| $K$ | `agent[a]` | life (absent, active, stopped, faulted, terminating, done, killed), current state, step, context, spawn promise, why it ends (finish, fail, signal) | kernel actions only | yes |
| | `prom[p]` | kind, owner, label, child, origin state, **arguments** `args`, **resolution** `obs`, value `val`, event number `rs`, `joined` (the step that joined it) | AgentTransition (create, cancel, join), ResolvePromise, ApplySignal, TerminateAgent | yes |
| | `lab[a][l]` | the promises in label `l` (membership only) | AgentTransition (emit, spawn, drop) | yes |
| | `inbox[a]`, `sigq[a]` | delivered messages; queued signals | DeliverSignal, ApplySignal, AgentTransition | yes |
| | `seq[a]` | the agent's **event sequence**: entering a state (a commit, the start, CONT), a resolution of one of its promises, a message reaching its inbox | kernel actions | yes |
| $D$ | `snap[a]` | the frozen snapshot of the current run: its event number, every promise in the agent's labels, the inbox | FreezeSnapshot, commit, pending, signals | yes |
| | `handled[a]` | the event number of the last run that ended in a commit or pending | CommitTransition, ReportPending | yes |
| | `journal[p]` | the **invocation record** of an effect: status, epoch, result, source | commit, dispatch, results, recovery, reconcile, cancellation | yes |
| | `lease[a]` | epoch (durable) and holder (volatile) | AcquireLease, commit, timeouts, crash | epoch yes, holder no |
| | `link` | effect → pinned version | never after start | yes |
| | `up` | the engine is running | crash, recover | no |
| $W$ | `aw`, `ew` | agent and effect worker tasks (live, slow or zombie) | the engine hands out; workers take | outside |
| | `rep`, `erep`, `receipts` | reports to the engine; answers to workers | workers, network | outside |
| | `exec` | what effects did in the world: $\langle p, \mathit{ep}, \mathit{args}, r, \mathit{val}, \mathit{applied}\rangle$ | effect workers | outside |
| $H$ | `log`, `mail`, `stops`, `commits`, `pendings`, `launched`, `reported`, `faults` | history for properties; never read by an action | | — |

An effect has **two records**: the observation `prom[p].obs` (pending → ok | fail | unknown |
cancelled; final once settled) is what the agent sees; the journal `journal[p].st` tracks the real
invocation and keeps changing after the promise settled, after cancellation and after the agent
ended.

| Journal status | Meaning |
|---|---|
| `queued` | committed, not yet handed out (cancelling it means it never runs) |
| `running` | handed to a worker under an epoch |
| `retry` | a repeatable invocation was lost; handed out again under a new epoch |
| `unknown` | a non-repeatable invocation was lost; never re-run automatically |
| `cancel_req` | running when cancelled; the provider was asked to stop |
| `done_ok`, `done_fail` | the outcome is known (reported or reconciled) |
| `after_cancel` | the result arrived after cancellation; kept |
| `absent` | reconciled as never applied, with the provider key fenced (only a provider that supports reconcile) |
| `decided` | an operator decided an Unknown the provider cannot reconcile; recorded as a decision, not a fact |
| `cancelled` | cancelled before it ran, or a repeatable invocation given up after cancellation |

## 3. Kernel actions

The kernel (`Kernel.tla`) is the ideal machine. Every step is one of six atomic actions. There is
**no readiness** in the kernel: an active agent may commit any shape its state declares; when it runs
is the engine's business (activation, §4).

| Action | Precondition | Effect |
|---|---|---|
| **AgentTransition**$(a, tr, c, M, N, X, m)$ | $a$ active, below the step bound; $tr \in \mathit{Trans}(s)$; $M \subseteq \mathit{inbox}[a]$; $N$ counts within the bounds; $X$ the arguments of every effect item; $m$ a view (an event number); a join's condition holds on the view $m$ | step $+1$, state $\to$ target, context $\to c$; the one action applies (promises created with their origin and label, children started, joins recorded, cancels, signals, drops; finish/fail cancel own timers and make $a$ terminating); $M$ consumed; an entry event for $a$ (and each new child) |
| **FaultAgent**$(a)$ | $a$ active, below the step bound | $a$ faulted: the handler raised or returned something its state does not allow; nothing commits |
| **ResolvePromise**$(p, v, x)$ | $p$ an open effect ($v \in$ {ok, fail, unknown}) or timer ($v$ = ok) | resolution $v$, value $x$, the owner's next event number |
| **DeliverSignal**$(a, g)$ | signal budget left | $g$ queued for $a$; USR carries a new message |
| **ApplySignal**$(a)$ | a signal is queued | the oldest applies (§6); CONT and USR are events |
| **TerminateAgent**$(a)$ | $a$ terminating; nothing it owns is open | $a$ done; its spawn promise in the parent resolves (ok with the final context if it finished, fail if it failed, cancelled if terminated) — an event for the parent |

## 4. Engine actions

The engine (`Engine.tla`) implements the kernel. It changes $K$ **only** by calling the kernel's
actions; all its other bookkeeping is in $D$ and $W$.

| Engine action | Kernel action | Engine responsibility |
|---|---|---|
| FreezeSnapshot | — | **activation**: only when the agent has an unhandled event ($\mathit{seq}[a] > \mathit{handled}[a]$); freeze the event number, every promise in its labels and its inbox |
| AcquireLease | — | a new epoch; the task carries the frozen snapshot |
| ExecuteHandler | — | a worker returns a transition (any shape, or one outside the declaration from a faulty worker), pending, or a handler fault |
| **CommitTransition** | AgentTransition | accept only for the current step and epoch, and only a valid transition (its shape is allowed, a join holds on the snapshot's view, it consumes only messages the run saw); one transaction: kernel transition with the snapshot's view + journal records + receipt + `handled` := the snapshot's number |
| ReportPending | — | pending for the current step and epoch: `handled` := the snapshot's number, release the lease; nothing in $K$ changes |
| **HandlerFault**, **RejectInvalid** | FaultAgent | a handler fault, or a transition the engine refuses: release the lease, keep the snapshot |
| RejectReport | — | answer a stale report; a report sent again gets the answer the first one got |
| DispatchEffect | — | hand a committed, queued invocation to an effect worker under a new epoch, at the pinned version |
| RunEffect | — | the world executes it (a deduplicating provider applies a key once) |
| **ReceiveEffectResult** | ResolvePromise or none | journal every current-epoch result; settle the promise only if still pending |
| **RecoverInvocation**, LoseEffectWorker | ResolvePromise(unknown) or none | give up on a lost invocation: retry (repeatable), Unknown (non-repeatable) |
| RetryInvocation | — | repeatable only, only while awaited |
| **ReconcileInvocation** | ResolvePromise or none | only if the provider supports it: the applied execution's result and value, or absent (and fence the key) |
| **DecideUnknown** | ResolvePromise or none | provider cannot reconcile: an operator's decision, recorded as a decision |
| **FireTimer** | ResolvePromise(ok) | |
| **ReceiveSignal / ApplySignal / FinishAgent** | DeliverSignal / ApplySignal / TerminateAgent | plus: drop leases of agents that leave active; journal cancellations |
| TimeoutLease, ExpireLease, LoseAgentWorker, Drop…, CrashEngine, RecoverEngine | — | recovery and faults |

An event that arrives while a run decides has a larger number than the run's snapshot, so the agent
runs again after it: no lost wake. A run is never given without an unhandled event: no busy loop.

**Store contract.** Every engine action is one serializable transaction over $K \cup D$; $K$ and
the durable part of $D$ survive `CrashEngine`. The model states this contract; how SQLite or
PostgreSQL provide it is not modelled.

## 5. Commit and recovery semantics

* **Commit before launch.** For a transition $t$ with effects $E_t$:
  $\mathrm{Commit}(t) \prec \mathrm{Launch}(E_t)$. Dispatch reads only committed, queued journal
  records.
* **One commit per step.** A report commits only if its step is the agent's step, its epoch the
  current lease epoch, the lease held and the agent active. A crash before the commit loses nothing
  durable: the step runs again on the same frozen snapshot.
* **Receipts.** A worker whose response was lost and who reports again gets the same answer
  ("committed", "faulted"), never a conflicting one.
* **Arguments and results.** An invocation's arguments are fixed when its transition commits; every
  execution, including every retry, uses them. A result carries a value; the value the agent observes
  comes from an execution of that very invocation, and a frozen snapshot holds the same values on every
  retry of the step.
* **Handler faults are not worker loss.** A lost worker (crash, expired lease) is retried
  automatically on the same snapshot. A handler that raises or returns an undeclared outcome or an
  invalid payload faults the agent: nothing commits, the snapshot is kept, and an operator resumes it
  (CONT: retry the step) or aborts it (TERM, KILL).
* **Effects by policy.**

| Policy | When an invocation is lost |
|---|---|
| `read_only`, `idempotent` | retry under a new epoch |
| `deduplicated` | retry; the provider applies the key (the promise id) once |
| `non_repeatable` | Unknown; never re-run automatically; reconciled by asking the provider |

* **Unknown: observe or block** (`ObserveUnknown`). *Observe*: the promise settles as `unknown`
  and the agent decides; the journal stays Unknown until reconciled. *Block*: the promise stays
  pending until reconciled. Both are safe; only *observe* lets agents finish when nobody
  reconciles. Recommendation: observe by default.
* **Reconcile is an optional provider capability.** A provider that supports it answers whether a
  key was applied and fences it. If it was applied, the journal records **that execution's result** —
  it may be a failure; having run is not having succeeded. If not, the journal records `absent` and the
  key is fenced, so a still-running worker can no longer apply it. Without support, an Unknown stays
  Unknown until an operator decides; the decision is recorded as `decided`, never as a fact, and a
  result that arrives later is still journaled.

## 6. Signal and termination semantics

Signals are queued durably and applied one at a time, serialised with commits.

| Signal | In life | Effect |
|---|---|---|
| STOP | active | stopped: no handler runs; an in-flight result can no longer commit |
| CONT | stopped, faulted | active, and an event (a faulted agent retries its step on the same snapshot) |
| TERM | active, stopped, faulted | terminating (how: signal): open effects and timers cancelled, open children sent TERM |
| TERM | terminating (finishing after FIN) | stays terminating (how: finish): what is still open is cancelled; its own result stands |
| KILL | any live | the agent and its whole subtree killed in one step; every open promise they own cancelled, and the subtree root's spawn promise |
| USR | any | the message joins the inbox (an event) |

A signal that does not apply in the current life is dropped. STOP and CONT concern the target agent
only; stopping a subtree is a separate, explicit control. A parent waiting on a stopped child waits
until the child is continued.

**Termination.** `finish` and `fail` wait for every effect and child the agent owns to settle (also
ones dropped from their label) and cancel only the agent's own pending timers (a transition that
wants other stragglers dropped cancels them first). TERM and KILL cancel — TERM also
for an agent already finishing, whose own result (its final transition) stands.
**Cancellation is a request, not a rollback:** an effect or timer promise settles cancelled at once,
but an invocation already handed out may still run; its result is journaled as `after_cancel`, and an
Unknown invocation stays Unknown. The agent's lifecycle and the invocation's are independent records.

## 7. Safety and liveness properties

Safety holds with no fairness assumption.

| Property | Guarantee | Where |
|---|---|---|
| `ContextAtomicity` | the context, state and step change only by a committed transition, to exactly what it recorded | kernel |
| `ValidTransition`, `OneAction` | every committed transition is a shape its state allows, with one action within the declaration; one per step, steps dense, each along a declared target | kernel |
| `PromiseProvenance` | every promise was created by a committed transition of its owner, with that transition's arguments, label and origin state | kernel |
| `LabelIntegrity` | a label holds only its agent's own promises | kernel |
| `JoinSound`, `JoinedByLog`, `JoinOnResolved`, `JoinRule` | a recorded join took exactly what its rule takes on the members and the view it saw (re-evaluated from history), minus earlier joins; only owned, resolved promises | kernel |
| `NoDuplicateJoin`, `JoinAtomicity` | `joined` is set once, only by its owner's join | kernel |
| `ResolutionFinality` | a resolution, its value and number never change; arguments, label, origin never change | kernel |
| `SeqMonotonic` | the event sequence only grows | kernel |
| `UniqueOkOrder` | ok resolutions of one agent have distinct numbers | kernel |
| `ChildOwnership`, `ChildPerSpawn`, `ChildResult` | a live child has a live owner and an open spawn promise; a spawn starts exactly the child its id names; the spawn promise resolves as the child ended (ok, fail, cancelled) | kernel |
| `EndedOwnsNothingOpen`, `TimersEndWithAgent` | an ended agent owns nothing open; a terminating or ended agent owns no open timer | kernel |
| `TerminalIsolation` | an ended agent never changes and gets no new promise | kernel |
| `MessageIntegrity` | every message is queued, in the inbox, or consumed by exactly one transition | kernel |
| `Refines` | every engine behaviour is a kernel behaviour | refinement |
| `RunAfterEvent`, `NoSpuriousRun`, `HandledMonotonic` | a run is frozen only for an unhandled event; every commit and pending report handles a number above the one before; `handled` only grows | engine |
| `PendingPreservesState` | a pending run changes nothing in $K$ | engine |
| `ConsumeOnlySeen`, `ViewIsSnapshot` | a commit consumes only messages its run saw; a join is evaluated on the snapshot's view | engine |
| `CommitBeforeLaunch` | $\mathrm{Launch}(p) \implies \exists t \in \mathit{log} : p \in \mathrm{Emitted}(t)$ | engine |
| `NoLostIntent` | every committed transition's promises exist, effects with a journal record | engine |
| `LeaseFencing`, `SingleAttempt` | only the current lease holder commits; at most one attempt can still commit | engine |
| `SnapshotFixed`, `CommitUsesFrozenSnapshot`, `SnapshotStability`, `FaultKeepsSnapshot` | a frozen snapshot is never recomputed; the handler saw it; it holds the final resolution, value, number and joined of every settled promise; a faulted agent keeps it | engine |
| `ReceiptConsistency` | one attempt never gets conflicting answers | engine |
| `ResultIntegrity`, `ResultIdentity` | a journaled result and value are those of a real execution; the observation agrees with the journal or a recorded decision; an ok value came from that invocation | engine |
| `ArgumentStability` | every execution and every task uses the arguments committed with the intent | engine |
| `ReconcileOnlyIfSupported`, `ReconcileTruth` | only a provider that supports it is asked; `absent` is true when concluded and stays true | engine |
| `AtMostOnce`, `NoAutoRerun` | deduplicated and non-repeatable effects change the world at most once; non-repeatable are invoked at most once | engine |
| `LateResultRecorded`, `NoForgottenInvocation`, `UnknownTraceable`, `UnknownSemantics` | as before: late results journaled; cancellation never erases a launched non-repeatable invocation; Unknown changes only by learning or a decision; observing vs blocking | engine |
| `BindingStability`, `LinkPinned`, `JournalWithinPidSpace` | every launch uses the version pinned at run start; every invocation is one the graph can create | engine |

**Liveness** (`LiveSpec`). *Assumptions*: weak fairness for the engine's steps (it eventually takes
each enabled step and recovers from a crash), live workers eventually run their current task, timers
fire, and — where `OperatorReconciles` — Unknown invocations are eventually reconciled by the
provider or decided by an operator. Zombie tasks
and the environment get no fairness; faults are bounded, so every behaviour has a last fault.
Liveness models also assume a well-behaved body (`LiveBody`): when some shape of its state is
possible on the snapshot it does not return pending, and its joins hold (`HonestJoins`).
*Guarantees*: an agent with an unhandled event below the step bound eventually runs past it
(`NoLostWake`); a committed invocation
is eventually launched or no longer wanted (`IntentDispatched`); an awaited effect eventually
settles for the agent (`EffectSettles`); a terminating agent ends (`TerminationCompletes`); the root
ends (`RootEnds`, for graphs that always reach FIN); the journal eventually knows what became of every
launched invocation (`JournalResolves`).

## 8. Refinement mapping

The kernel's variables are the engine's $K$ variables, unchanged (identity mapping). The engine
changes them only inside the kernel's own actions (`KS!AgentTransition`, …), so each engine step is
a kernel step or leaves $K$ unchanged (a stuttering step):

$$
\mathit{Engine} \;\Rightarrow\; \mathit{Kernel}!\mathit{KSpec}
$$

TLC checks this as the action property `Refines`. Because the engine reuses the kernel's actions
verbatim, the check mainly guards against the engine writing $K$ outside them (a mutation that ends an
agent without the kernel's termination rule is caught). The kernel's guarantees (§7, "kernel") are
checked both on the kernel alone (`kernel-*` models, every behaviour the kernel allows) and on the
engine.

## 9. Rust implementation mapping

Two Rust modules implement this model, and are checked against it:

* `core/kernel/src/exec.rs`: the kernel, `reduce(graph, state, event)`, one event per kernel action.
* `core/engine/src/exec.rs`: the engine logic over a `State` (K + D), one function per engine
  action; it changes K only through `reduce`.

`core/kernel/tests/exec_conformance.rs` and `core/engine/tests/exec_conformance.rs` explore the
same instances as TLC, state by state, and compare state counts and every property. The running
engine (`core/engine/src/service`) keeps each run as one store document holding that `State`, and
calls these functions in one store transaction per change (`Service::act`).

**Restarts, in the model.** In the specification a crash releases every lease at once and
the next scheduling starts a new epoch. The service keeps leases in the run document with their
deadlines, so a restart is invisible to them: a worker that reconnects within one beat period
(`ENTELIA_BEAT_TTL`) resumes its session and keeps its leases (its reports are under the same
epoch, as if no crash had happened); a lease whose session does not come back is released by the
scheduler after that grace, one agent at a time with the engine up. That is not `CrashEngine`
(which releases every lease at once with the engine down): per agent it is `TimeoutLease` (the
worker is gone), or `ExpireLease`, the bounded fault, if the worker is in fact still alive. A
restart is therefore, in the model, no crash for the leases that survive it and a lease timeout
or expiry for the others. `exec::recover` is `CrashEngine` itself, which the conformance tests use. The mapping:

| TLA+ | Rust responsibility |
|---|---|
| `Graph.tla` (`WellFormed`, `DefB`) | compiler: definition → graph, definite binding |
| `Ready`, `Consumable` | kernel: readiness evaluation (pure) |
| AgentTransition | kernel: `reduce(graph, record, HandlerResult) → (record, intents)` |
| FaultAgent | kernel: `reduce(…, HandlerFault)` |
| ResolvePromise | kernel: `reduce(…, PromiseSettled)` |
| DeliverSignal, ApplySignal | kernel: `reduce(…, Signal)` |
| TerminateAgent | kernel: `reduce(…, ChildEnded)` / termination check |
| FreezeSnapshot | engine: durable snapshot write |
| AcquireLease, TimeoutLease | `exec::acquire_lease`, `exec::timeout_lease`; the service's scheduler tick |
| CommitTransition, HandlerFault, RejectReport | engine: one store transaction (kernel record + journal + receipt); step CAS and epoch check; handler-result validation |
| DispatchEffect, RetryInvocation | engine invocation manager (pinned version from the linker) |
| ReceiveEffectResult | engine journal |
| RecoverInvocation, ReconcileInvocation, DecideUnknown | engine recovery; provider reconcile with fencing where supported; operator decisions |
| CrashEngine, RecoverEngine | `exec::recover`; the service keeps run documents in the store and releases unreturned leases after the restart grace (`TimeoutLease`/`ExpireLease` per agent, above) |
| `snap`, `journal`, `lease`, `link` | store tables |
| `aw`, `ew`, `rep`, `erep`, `receipts` | worker protocol messages |

**Trace format.** The engine will log each logical step as one JSON line:

```json
{"seq": 812, "action": "CommitTransition", "agent": "r", "step": 0, "epoch": 1,
 "outcome": "go", "ctx_digest": "…", "consumed": [], "created": [["r",0,1,1]],
 "journal": {"[\"r\",0,1,1]": {"st": "queued", "ep": 0}}}
```

`action` is one of the engine actions of §4; the other fields are the values of the variables that
action changes, restricted to $K$ and $D$ (contexts by digest).

**Conformance.**

1. *State-space conformance* (done). `core/kernel/tests/exec_conformance.rs` explores every state
   `reduce` reaches on the kernel models, enumerating the same events as `KNext`;
   `core/engine/tests/exec_conformance.rs` does the same for `Machine` on the engine models, with the
   world (worker tasks, reports in flight, executions, the fault budget) modelled as in `Engine.tla`.
   In every state the safety properties of §7 are checked, on every step the action properties, and
   the number of distinct states must equal TLC's for the same model (read from `results/`). Both
   share the instance graphs (`core/kernel/tests/support/instances.rs`, a copy of
   `models/Instances.tla`). Equal counts with every property holding is strong evidence that the code
   and the specification admit the same behaviours at these sizes; it is not a state-by-state
   comparison and not a proof for other sizes.

   | Rust test | Models (TLC state counts must match) |
   |---|---|
   | kernel `exec_conformance` | kernel-A, kernel-E, kernel-J, kernel-L, kernel-M, kernel-P; with `--ignored`: kernel-D |
   | engine `exec_conformance` | A, E, L, M, P, Pf, C1v; with `--ignored`: B, C1n, C1t, D, J-any, J-first, J-quorum |

2. *Engine traces* (not done). Integration tests run the engine under injected faults (killed workers, dropped
   and duplicated reports, restarts, zombie effect workers) and record the trace above. Each trace is
   checked against `Engine.tla` with TLC trace validation: the spec is constrained to follow the
   trace, and every logged step must be an engine action or a stuttering step.
3. *Runtime assertions* (not done). `CommitBeforeLaunch`, `ValidTransition`, `ResolutionFinality`,
   `LateResultRecorded` and `AtMostOnce` (against a test provider) as checks in test builds.

Until 2 and 3 exist, nothing checks that the running engine (store, scheduler, routes) behaves
as `Machine` does.

## 10. Verification results and limitations

Reproduce (Java 11+, Python 3; TLC is downloaded once and checked by SHA-256):

```sh
cd formal
export TMPDIR=<a disk with a few GB free>   # TLC state files
make check       # every model in models/
make reach       # every witness in models/reach.txt is reachable
make mutations   # every planted bug in mutations.txt is caught; every checked property has one
```

**What each model is for.** Each property is checked on the smallest model that exercises it.

| Model | Purpose | Checks |
|---|---|---|
| kernel-A, E, J, L, P, D, M | every behaviour the kernel alone allows on each graph | kernel guarantees |
| A | basic execution; two argument and result values; two link versions; transitions outside the declaration refused | safety; liveness (live-A) |
| B | fan-out, quorum, loop, cancel | safety |
| C1, C2 | every fault kind × every policy; C1 with two argument and result values | safety; liveness (live-C1) |
| C1f | handler faults, resumed or aborted by an operator | safety |
| C1n | a provider that cannot reconcile; operator decisions | safety; liveness (live-C1n) |
| C1o | Unknown observed by the agent | safety; liveness with nobody reconciling (live-C1o) |
| C1t | TERM while invoking and while finishing | safety; liveness (live-C1t) |
| E | an emit of 0..2 items; worker and report faults | safety |
| J-any, J-first, J-quorum | each join rule over three effects bounded by a timer; the rest joined later | safety |
| L | a loop that spawns twice; a child that fails; a third spawn refused | safety |
| P, Pf | pending and activation: resolutions, a timer and messages racing runs; read vs consumed; a lost worker or lease | safety; liveness (live-P: `NoLostWake`) |
| D, Ds, D2 | parent and child: TERM, KILL, messages; repeated STOP/CONT; faults | safety |
| M | mutual spawn, refused third level, KILL | safety |
| live-Dterm | parent-child termination: TERM from the parent and from outside, worker faults | `TerminationCompletes`, `RootEnds` |

**Results (round 3, this model).** Checked with TLC 2.19 on the final specifications; each model's
output is in `results/<model>.txt`. A and the kernel models (`kernel-*`) were checked before the
model files' last regeneration in this round: their rows are to be confirmed by a re-run.

| Model | Distinct states | Result |
|---|---|---|
| A | 1,896 | pass |
| kernel-A | 138 | pass |
| kernel-E | 228 | pass |
| kernel-J | 1,286,118 | pass |
| kernel-L | 182 | pass |
| kernel-M | 1,001 | pass |
| kernel-P | 72,320 | pass |
| C1f | 9,610,352 | pass |
| C1 | 1,717,088 | pass |
| E | 8,660 | pass |
| L | 862 | pass |
| M | 21,966 | pass |
| P | 8,043,452 | pass |
| Pf | 2,685,251 | pass |
| C1n | 754,882 | pass |
| C1o | 2,499,740 | pass |
| C1t | 2,370,928 | pass |
| C1v | 430,362 | pass |
| C2 | 2,569,140 | pass |
| J-any | 3,458,134 | pass |
| J-first | 3,058,630 | pass |
| J-quorum | 2,498,086 | pass |
| kernel-D | 4,926,589 | pass |
| live-A | 241 | pass |
| live-C1 | 1,228,081 | pass |
| live-C1n | 548,999 | pass |
| live-C1o | 1,428,569 | pass |

**Not yet run on this round's specifications** (paused for machine resources; the files in
`results/` for them are from earlier drafts and do not count): B, D, Ds, D2, live-C1t, live-P
(`NoLostWake`), live-Dterm, the reach witnesses (`reach.txt`) and the 70 mutations
(`mutations.txt`). `make -C formal all` runs them. The Rust kernel and engine are checked against
the same instances state by state (`core/kernel/tests`, `core/engine/tests`): every kernel model,
except kernel-D (`#[ignore]`d by default; it was run once and matched), and the engine models A,
E, L, M, C1v, P and Pf; the longer engine models (B, C1n, C1t, D, J-*) are `#[ignore]`d and not
yet run. A and the kernel models were checked before the model files' last regeneration in this
round, and are to be re-run with the rest.

**Limitations.**

* Selections by ids (a label narrowed to ids, or ids alone across the agent's labels) are an
  extension the specification does not model: `Sel` selects by label, kind and joined only. Their
  members are always a subset of the agent's labelled promises (the engine refuses any other id),
  so the ownership and join invariants carry over, but a rule over ids across labels is not one
  of the modelled rules, and neither TLC nor the conformance tests explore it.

* Bounded instances: at most 3 agents, 2–3 steps per agent, 3 effects per step, 2 faults, 4 signals,
  two argument and two result values.
  No claim for larger sizes or unbounded recursion.
* The model is the design, written by hand; it is not extracted from code.
* Handlers are abstract (any shape of their state, any context); time is abstract (timers fire at any moment);
  agents are pre-allocated slots; effect targets (files, APIs) are not modelled.
* Refinement covers $K$; worker and effect internals are not part of the kernel's meaning.
* The store's transaction contract is assumed, not checked against SQLite or PostgreSQL.
* Witnesses (`reach`) show situations are reachable; they do not prove every interleaving of them is
  covered beyond the model's bounds.
