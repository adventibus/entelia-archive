# The entelia execution semantics

This directory is the normative specification of how entelia executes agents. It answers three
questions:

| Question | Answered by |
|---|---|
| What is a correct agent execution? | `specs/Kernel.tla` |
| Does it stay correct with workers, a store and failures? | `specs/Engine.tla` + refinement (`specs/Properties.tla`) |
| Does the Rust implementation follow it? | trace conformance (§9; **not done yet**) |

The specification is checked with TLC on small instances (§10). A pass means TLC explored every
ordering of the modelled steps in those instances and found no violation; it is not a proof for all
sizes, and it says nothing yet about the Rust code.

Out of scope: workspace files (a workspace is an ordinary filesystem resource that effects change;
its consistency is each effect's contract), subgraph composition (the SDK composes definitions and
submits an ordinary agent definition), SDK syntax, and queue scheduling policy.

```
specs/Graph.tla       the graph: states, readiness, transitions, actions; what the compiler accepts
specs/Kernel.tla      the ideal machine: five actions, no workers or failures; kernel guarantees
specs/Engine.tla      the distributed machine: workers, leases, store, journal, failures
specs/Properties.tla  refinement, engine safety, liveness and their assumptions
models/               the instance graphs (Instances.tla), the TLC runs (*.cfg), reach witnesses
mutations.txt         planted bugs, each with the property that must catch it
tools/verify.py       the runner (pinned TLC, no other dependency); tools/models.py writes models/*.cfg
results/              TLC output of the last run
```

---

## 1. Graph model

An agent is a graph $G = (S, s_0, \Sigma, J, T)$.

* $S$ — states; $s_0$ — the entry state.
* $\Sigma(s)$ — the outcomes the handler of $s$ may return. A handler is pure computation; it
  returns an outcome and the next context, never a next state.
* $J(s)$ — readiness: when the handler of $s$ may run. A join over promises, optionally or'ed with a
  deadline.
* $T(s, o) = (\mathit{target}, \mathit{actions})$ — the target is a state or $\mathsf{FIN}$; the
  actions are the intents the transition creates:

| Action | Creates |
|---|---|
| `Eff(e, b, n)` | $n$ invocations of effect $e$; promises bound to name $b$ |
| `Spw(b)` | the child agent `ChildFor(a, b)`; its promise bound to $b$ (refused, and failed at once, if the slot is taken or there is none) |
| `Tmr(b)` | a timer; its promise bound to $b$ |
| `Sig(b, s)` | the control signal $s \in \{\mathsf{STOP, CONT, TERM, KILL}\}$ for the children bound to $b$ |
| `Cnl(b)` | a cancellation request for the open promises bound to $b$ |

There are no other node types: no Compute, Start or Await. Waiting is readiness. A **promise id** is
$\langle a, k, i, j \rangle$ — agent, step of the committed transition, action index, item index — so
it depends on the committed transition, never on the attempt that produced it.

**Joins.** Let $T$ be the promises bound to the join's names, $\mathit{OK} \subseteq T$ those observed
ok and $\mathit{Open} \subseteq T$ those still pending.

| Join | Ready when |
|---|---|
| `Ready` | always |
| `All` | $\mathit{Open} = \emptyset$ |
| `Any` | $\mathit{Open} \ne T$ |
| `First` | $\mathit{OK} \ne \emptyset \lor \mathit{Open} = \emptyset$ |
| `Quorum(q)` | $\lvert\mathit{OK}\rvert \ge q \;\lor\; \lvert\mathit{OK}\rvert + \lvert\mathit{Open}\rvert < q$ |
| `Message` | the inbox is not empty |
| $\ldots \lor$ `Deadline(dl)` | also when the timer bound to `dl` is ok |

Readiness is monotone: promises only settle, and an inbox shrinks only by the agent's own
transition. A ready state stays ready until it moves.

**Compiler rule (definite binding).** Every name a join reads must be bound on every path into its
state (`WellFormed` in `Graph.tla`).

## 2. Runtime state

The whole state is $M = (K, D, W)$ plus verification history $H$.

| Part | Variable | Meaning | Changed by | Durable |
|---|---|---|---|---|
| $K$ | `agent[a]` | life, current state, step, context, spawn promise, why it ends | kernel actions only | yes |
| | `prom[p]` | kind, owner, child, **observation** `obs` | AgentTransition (create), ResolvePromise, ApplySignal, TerminateAgent | yes |
| | `bound[a]` | name → promises of the last transition that bound it | AgentTransition | yes |
| | `inbox[a]`, `sigq[a]` | delivered messages; queued signals | DeliverSignal, ApplySignal, AgentTransition | yes |
| $D$ | `snap[a]` | the frozen join snapshot of the current step | FreezeSnapshot, commit, signals | yes |
| | `journal[p]` | the **invocation record** of an effect: status, epoch, result, source | commit, dispatch, results, recovery, reconcile, cancellation | yes |
| | `lease[a]` | epoch (durable) and holder (volatile) | AcquireLease, commit, timeouts, crash | epoch yes, holder no |
| | `link` | effect → pinned version | never after start | yes |
| | `up` | the engine is running | crash, recover | no |
| $W$ | `aw`, `ew` | agent and effect worker tasks (live, slow or zombie) | the engine hands out; workers take | outside |
| | `rep`, `erep`, `receipts` | reports to the engine; answers to workers | workers, network | outside |
| | `exec` | what effects did in the world: $\langle p, \mathit{ep}, r, \mathit{applied}\rangle$ | effect workers | outside |
| $H$ | `log`, `mail`, `commits`, `launched`, `reported`, `faults` | history for properties; never read by an action | | — |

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
| `absent` | reconciled as never applied, with the provider key fenced |
| `cancelled` | cancelled before it ran, or a repeatable invocation given up after cancellation |

## 3. Kernel actions

The kernel (`Kernel.tla`) is the ideal machine. Every step is one of five atomic actions; there is
no catch-all environment step.

| Action | Precondition | Effect |
|---|---|---|
| **AgentTransition**$(a, o, c, M)$ | $a$ active; $\mathit{Ready}(a)$; $o \in \Sigma(s)$; $M$ a nonempty subset of the inbox for a Message join, else $\emptyset$ | step $+1$, state $\to$ target, context $\to c$; every promise of the transition created and bound; children started; cancel actions applied; signal actions queued; $M$ consumed; to $\mathsf{FIN}$: life terminating |
| **ResolvePromise**$(p, v)$ | $p$ an open effect ($v \in$ {ok, fail, unknown}) or timer ($v$ = ok) | `obs` $\to v$ |
| **DeliverSignal**$(a, g)$ | signal budget left | $g$ queued for $a$; USR carries a new message |
| **ApplySignal**$(a)$ | a signal is queued | the oldest applies (§6) |
| **TerminateAgent**$(a)$ | $a$ terminating; nothing it owns is open | $a$ done; its spawn promise in the parent settles (ok if it finished, cancelled if it was terminated) |

Example. With `s1 -go/emit e1->x-> s2 [All x] -done-> FIN`:

$$
\langle s1, 0, c_0 \rangle \xrightarrow{\textsf{AgentTransition}(r,\,go,\,c_1,\,\emptyset)}
\langle s2, 1, c_1 \rangle,\ \mathit{prom}[\langle r,0,1,1\rangle].obs = \mathsf{pending}
\xrightarrow{\textsf{ResolvePromise}(\langle r,0,1,1\rangle,\,ok)} \cdots
$$

## 4. Engine actions

The engine (`Engine.tla`) implements the kernel. It changes $K$ **only** by calling the kernel's
actions; all its other bookkeeping is in $D$ and $W$.

| Engine action | Kernel action | Engine responsibility |
|---|---|---|
| FreezeSnapshot | — | the first time the join is ready, store what the handler will see |
| AcquireLease | — | a new epoch; the task carries the frozen snapshot |
| ExecuteHandler | — | a worker computes an outcome and context (any) |
| **CommitTransition** | AgentTransition | accept only for the current step and epoch; one transaction: kernel transition + journal records + receipt |
| RejectReport | — | answer a stale report; a duplicate of a committed one is answered "committed" again |
| DispatchEffect | — | hand a committed, queued invocation to an effect worker under a new epoch, at the pinned version |
| RunEffect | — | the world executes it (a deduplicating provider applies a key once) |
| **ReceiveEffectResult** | ResolvePromise or none | journal every current-epoch result; settle the promise only if still pending |
| **RecoverInvocation**, LoseEffectWorker | ResolvePromise(unknown) or none | give up on a lost invocation: retry (repeatable), Unknown (non-repeatable) |
| RetryInvocation | — | repeatable only, only while awaited |
| **ReconcileInvocation** | ResolvePromise or none | ask the provider: the applied execution's result, or absent (and fence the key) |
| **FireTimer** | ResolvePromise(ok) | |
| **ReceiveSignal / ApplySignal / FinishAgent** | DeliverSignal / ApplySignal / TerminateAgent | plus: drop leases of agents that leave active; journal cancellations |
| TimeoutLease, ExpireLease, LoseAgentWorker, Drop…, CrashEngine, RecoverEngine | — | recovery and faults |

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
* **Receipts.** A worker whose commit response was lost and who reports again is answered
  "committed", never "rejected".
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
* **Reconcile.** If the provider applied the invocation, the journal records **that execution's
  result** — it may be a failure; having run is not having succeeded. If not, the journal records
  `absent` and the key is fenced, so a still-running worker can no longer apply it. Without a fence,
  "did not run" is not a sound conclusion.

## 6. Signal and termination semantics

Signals are queued durably and applied one at a time, serialised with commits.

| Signal | In life | Effect |
|---|---|---|
| STOP | active | stopped: no handler runs; an in-flight result can no longer commit |
| CONT | stopped | active |
| TERM | active, stopped | terminating: open effects and timers cancelled, open children sent TERM |
| KILL | any live | the agent and its whole subtree killed in one step; every open promise they own cancelled, and the subtree root's spawn promise |
| USR | any | the message joins the inbox |

A signal that does not apply in the current life is dropped. STOP and CONT concern the target agent
only; stopping a subtree is a separate, explicit control. A parent waiting on a stopped child waits
until the child is continued.

**Termination.** Reaching $\mathsf{FIN}$ waits for everything the agent owns to settle; it cancels
nothing (a transition that wants stragglers dropped says `Cnl(b)`). TERM and KILL cancel.
**Cancellation is a request, not a rollback:** an effect or timer promise settles cancelled at once,
but an invocation already handed out may still run; its result is journaled as `after_cancel`, and an
Unknown invocation stays Unknown. The agent's lifecycle and the invocation's are independent records.

## 7. Safety and liveness properties

Safety holds with no fairness assumption.

| Property | Guarantee | Where |
|---|---|---|
| `ContextOnlyByTransition` | $\mathit{ctx}'_a \ne \mathit{ctx}_a \lor st'_a \ne st_a \lor \mathit{step}'_a \ne \mathit{step}_a \implies$ a new committed transition of $a$ records exactly $\mathit{ctx}'_a$ and step | kernel |
| `ValidTransition` | every committed transition follows a declared edge; one per step, steps dense | kernel |
| `PromiseProvenance` | every promise was created by a committed transition | kernel |
| `ObservationFinal` | a settled observation never changes | kernel |
| `TerminalIsolation` | an ended agent never changes and gets no new promise | kernel |
| `EndedOwnsNothingOpen` | an ended agent owns no open promise | kernel |
| `ChildOwnership` | a live child has a live owner and an open spawn promise | kernel |
| `MessageIntegrity` | every message is queued, in the inbox, or consumed by exactly one transition | kernel |
| `Refines` | every engine behaviour is a kernel behaviour | refinement |
| `CommitBeforeLaunch` | $\mathrm{Launch}(p) \implies \exists t \in \mathit{log} : p \in \mathrm{Emitted}(t)$ | engine |
| `NoLostIntent` | every committed transition's promises exist, effects with a journal record | engine |
| `LeaseFencing`, `SingleAttempt` | only the current lease holder commits; at most one attempt can still commit | engine |
| `JoinStability`, `CommitUsesFrozenSnapshot` | a frozen snapshot is never recomputed; the handler saw it | engine |
| `ReceiptConsistency` | one attempt never gets conflicting answers | engine |
| `ResultIntegrity` | a journaled result is the result of a real execution (same epoch for a report, the applied one for a reconcile); the observation agrees with the journal | engine |
| `ReconcileTruth` | `absent` is true when concluded and stays true | engine |
| `AtMostOnce`, `NoAutoRerun` | deduplicated and non-repeatable effects change the world at most once; non-repeatable are invoked at most once | engine |
| `LateResultRecorded` | every current-epoch result received is journaled, also after cancellation | engine |
| `NoForgottenInvocation`, `UnknownTraceable` | cancellation never erases a launched non-repeatable invocation; an Unknown record changes only by learning the outcome | engine |
| `UnknownSemantics` | observing: no agent waits on an Unknown; blocking: no agent sees unknown | engine |
| `BindingStability`, `LinkPinned` | every launch uses the version pinned at run start | engine |

**Liveness** (`LiveSpec`). *Assumptions*: weak fairness for the engine's steps (it eventually takes
each enabled step and recovers from a crash), live workers eventually run their current task, timers
fire, and — where `OperatorReconciles` — Unknown invocations are eventually reconciled. Zombie tasks
and the environment get no fairness; faults are bounded, so every behaviour has a last fault.
*Guarantees*: a runnable agent eventually commits its step (`RunnableRuns`); a committed invocation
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

**The Rust code in `crates/` today implements protocol 2, not this model.** `crates/kernel` has
`apply_transition`, `apply_outcome`, `apply_signal`, `resolve_wait` over a record with an embedded
lease; `crates/engine` keeps invocations in `invoke.rs` with a different status set. Nothing in this
directory verifies that code. The target mapping for the protocol-3 implementation:

| TLA+ | Rust responsibility |
|---|---|
| `Graph.tla` (`WellFormed`, `DefB`) | compiler: definition → graph, definite binding |
| `Ready`, `Consumable` | kernel: readiness evaluation (pure) |
| AgentTransition | kernel: `reduce(graph, record, HandlerResult) → (record, intents)` |
| ResolvePromise | kernel: `reduce(…, PromiseSettled)` |
| DeliverSignal, ApplySignal | kernel: `reduce(…, Signal)` |
| TerminateAgent | kernel: `reduce(…, ChildEnded)` / termination check |
| FreezeSnapshot | engine: durable snapshot write |
| AcquireLease, TimeoutLease | engine scheduler: leases, epochs |
| CommitTransition, RejectReport | engine: one store transaction (kernel record + journal + receipt); step CAS and epoch check |
| DispatchEffect, RetryInvocation | engine invocation manager (pinned version from the linker) |
| ReceiveEffectResult | engine journal |
| RecoverInvocation, ReconcileInvocation | engine recovery; provider reconcile with fencing |
| CrashEngine, RecoverEngine | store durability; runtime reconstruction from the store |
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

**Conformance plan.**

1. *Kernel vectors.* With `reduce` a pure function, TLC enumerates the reachable
   (record, event) pairs of the kernel models and exports each with the kernel's result; a Rust test
   replays every vector through `crates/kernel::reduce` and requires identical output.
2. *Engine traces.* Integration tests run the engine under injected faults (killed workers, dropped
   and duplicated reports, restarts, zombie effect workers) and record the trace above. Each trace is
   checked against `Engine.tla` with TLC trace validation: the spec is constrained to follow the
   trace, and every logged step must be an engine action or a stuttering step.
3. *Runtime assertions.* `CommitBeforeLaunch`, `ValidTransition`, `ObservationFinal`,
   `LateResultRecorded` and `AtMostOnce` (against a test provider) as checks in test builds.

Until these exist, a passing TLC run says nothing about the Rust code.

## 10. Verification results and limitations

Reproduce (Java 11+, Python 3; TLC is downloaded once and checked by SHA-256):

```sh
cd formal
export TMPDIR=<a disk with a few GB free>   # TLC state files
make check       # every model in models/
make reach       # every witness in models/reach.txt is reachable
make mutations   # every planted bug in mutations.txt is caught; every checked property has one
```

RESULTS_PLACEHOLDER

**Limitations.**

* Bounded instances: at most 3 agents, 2–3 steps per agent, 3 effects per step, 2 faults, 4 signals.
  No claim for larger sizes or unbounded recursion.
* The model is the design, written by hand; it is not extracted from code.
* Handlers are abstract (any outcome, any context); time is abstract (timers fire at any moment);
  agents are pre-allocated slots; effect targets (files, APIs) are not modelled.
* Refinement covers $K$; worker and effect internals are not part of the kernel's meaning.
* The store's transaction contract is assumed, not checked against SQLite or PostgreSQL.
* Witnesses (`reach`) show situations are reachable; they do not prove every interleaving of them is
  covered beyond the model's bounds.
