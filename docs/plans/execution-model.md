# entelia — formal execution model

Status: **draft specification, not proved.** It is normative for the protocol-3 plan (`protocol-3.md`); where they
differ, this document wins. Open points are listed in §12.

**entelia is a compiled, transactional state machine runtime with asynchronous effects and explicit
synchronisation.** The agent graph is pure control flow; a **state transition is the only commit boundary** of an
agent's context. Effects and child agents start from committed transitions, run independently, and come back into
an agent's execution only through declared joins (promises) and signals.

Three things are kept apart:

| Area | Meaning |
| --- | --- |
| Agent graph | the immutable definition of the possible execution paths |
| Agent execution | a sequence of atomic state transitions |
| External execution | effects and child agents, progressing independently |

When effects run, in what order they finish and what they return may be non-deterministic, but **an agent's
committed execution history never changes.** Putting effects on transitions is what lets recovery decide exactly
what ran and what must be resumed: recovery resumes committed execution intents; it never recomputes them.

---

## 1. Axioms

1. **Single state.** Every running agent has exactly one current state.
2. **Atomic transition.** An agent's logical context changes only through state transitions.
3. **Pure state.** A state handler takes the context and returns an outcome and a value; it never changes the
   outside world directly.
4. **Declared transition.** Every possible transition, and every place an external operation is started, is
   declared in the graph.
5. **Durable effect.** External operations are created by transitions and have their own lifecycle.
6. **Explicit synchronisation.** Results of external operations reach an agent's execution only through declared
   join or event conditions.
7. **Engine authority.** Workers compute; only the engine commits results.

"Pure" does not mean deterministic: a re-run handler may compute a different value, and checkpoint-based recovery
still works as long as it has no external side effects and only one result is committed.

---

## 2. Static agent graph

An agent definition is

  G = (S, s₀, Σ, H, J, T)

| Symbol | Meaning |
| --- | --- |
| S | a finite set of states |
| s₀ | the initial state |
| Σ | symbols of external agents and effects (imports) |
| H | state handlers |
| J | each state's join condition |
| T | the declared transitions |

Every state has the same shape:

```
struct State {
    handler: HandlerId,
    join: JoinCondition,              // when the state may run; Ready by default
    transitions: Map<Outcome, Transition>,
}

struct Transition {
    actions: Vec<Action>,             // emit effect, spawn agent, start timer, ask a person,
                                      // send a signal, cancel promises
    target: Target,                   // a state, or finish
}
```

Effect, start, await and wait are **not** state types. A **subgraph** is a compiler-level construct, flattened into
ordinary states and transitions; it adds nothing to the kernel.

---

## 3. Runtime configuration

The whole system is

  M = (A, P, Q, L)

| Symbol | Meaning |
| --- | --- |
| A | agent execution records |
| P | durable promises |
| Q | durable events and execution intents |
| L | leases and fencing information |

One agent's execution is A_i = (g, s, k, c, σ): g its fixed graph id, s its current state, k its committed step,
c its context, σ its execution status.

```
struct Context {
    input: Value,
    data: Value,
    promises: Map<Name, PromiseRef>,
    children: Map<Name, AgentRef>,
}
```

A promise's actual status, the signal inbox and leases live **outside** the context. An effect finishing or a
signal arriving never changes an agent's context directly.

---

## 4. Two independent transition systems

### Agent transition

A handler is the relation

  H_s(c, v) ⇝ (o, c′, x)

where v is the snapshot of external events and promise results fixed when the handler runs, o the outcome, c′ the
candidate next context, and x the value passed to the transition's actions. The engine selects the declared
transition T(s, o) = (s′, actions) and commits, as **one atomic step**,

  (s, k, c) —commit→ (s′, k+1, c″)

where c″ is the final context including the references of newly created promises. **Creating effects, registering
promise references, changing the context and moving the state commit together.**

### External transition

An effect completing is a separate transition:

  (p, running) —report(r)→ (p, resolved(r))

It changes P and never A_i.c. Agent execution and effect execution can therefore run at different speeds and stay
logically consistent.

---

## 5. Effect emission and failure recovery

An effect is emitted by a transition, for example

```python
@transition("search", to="collect", emit=search.map(bind="jobs"))
```

Before any effect runs, the engine persists:

```
BEGIN TRANSACTION
  validate lease and epoch
  update agent context
  create promises
  persist invocation intents
  advance current state
  increment step
  persist commit receipt
COMMIT
```

Effects run only after that commit. Work before the commit may be discarded; intents after the commit must never
be lost. The logical id of each effect is deterministic and does not change across retries (unlike an attempt id):

  p = id(agent, step, action, index)

| Failure point | Recovery rule |
| --- | --- |
| during the handler | re-run the same state |
| before the transition commits | discard every change |
| after the commit, reply lost | return the stored commit receipt |
| after the commit, effect not yet run | resume from the persisted intent |
| worker dies while the effect runs | invocation journal and the effect's recovery policy |
| after the effect's result is committed | recover by the stored result reference |
| handler fails after a join | re-run with the same join snapshot |

### 5.1 Commit before launch (no exceptions)

**A state transition is the cause of external execution; external execution is the result of a committed state
transition.** Declaring an operation and launching it are separate events, ordered:

  Commit(T) ≺ Launch(E_T)        Launched(E_T) ⟹ Committed(T)

where E_T is the external work created by transition T. The converse need not hold at once: a committed intent may
wait for resources or a worker before it launches. The rule applies to **every** kind of external work a transition
creates: effects, agent spawns, signals sent to other agents, timer registrations and questions to people.

After the commit the agent and its external work progress independently, except that if the target state has a
join, the state does not run until the join is ready.

| Failure point | Recovery |
| --- | --- |
| before T commits | re-run state A; nothing was launched |
| after T commits, before launch | the agent stays in state B; the persisted intent is launched |
| while the external work runs | recovery by the invocation journal (or the child agent's own record) |
| after the external work completed | the promise's result is recovered; state A is never re-run |

A transition is identified by its committed step, not by a change of state id: a self-loop committed as a new
step is a new transition, with its own intents and promise ids.

Enforcing this causality separates an agent's failure recovery completely from its effects' failure recovery.
Exactly-once execution of an external effect itself still depends on its idempotence and invocation policy.

---

## 6. Join semantics

A join is the condition under which a state may run:

  J_s(c, P, Q) → Pending | Ready(v)

v may hold successes, failures, timeouts, cancellations and unknown results; the **handler** decides what they mean
and returns its outcome.

```
enum PromiseStatus { Pending, Running, Succeeded(ResultRef), Failed(Error), Unknown, Cancelled }
```

With B = select(c) the target promises and j the completion condition, ready = j(B, P):

| Join | Ready when |
| --- | --- |
| All | every target's observed result is settled |
| Any | at least one target's result is settled |
| FirstSuccess | one target succeeded, or success is no longer possible |
| Quorum(n) | n targets succeeded, or that is no longer possible |
| Deadline | the deadline event is recorded |
| Message | a matching signal has arrived |

Edge cases are explicit: `All([])` is ready at once; `Any([])` is an invalid join (rejected by the compiler where
static, a fault at run time otherwise).

**The join invariant: when a join becomes ready, its target set and observed results are frozen.**

```
struct JoinSnapshot {
    step: StepId,
    promises: Vec<PromiseId>,
    results: Vec<ObservedResult>,
    event_cursor: EventCursor,
}
```

The snapshot is persisted as engine execution metadata before the handler runs; it is not part of the context. If
`FirstSuccess` chose effect A, a re-run after a worker failure still sees A even if B is observed first later.
**A join neither consumes nor cancels promises**: a later state may observe the same promise again, and a snapshot
fixed at an earlier step never changes.

---

## 7. Signal semantics

The existing STOP, CONT, TERM, KILL and USR signals stay; arrival and processing are separated. Arrival adds an
event (Q′ = Q ∪ {event}) and changes only the inbox or control metadata, never the user context.

| Signal | Meaning |
| --- | --- |
| USR | add a message to the durable inbox |
| STOP | no new state runs; commits of the current attempt are blocked |
| CONT | resume; the context is unchanged |
| TERM | take the declared termination path as a system transition |
| KILL | end logically at once; fence the lease |

**Signals race with commits, and both are serialised per agent.** If the state commit wins, the agent reaches the
next state and then stops. If STOP wins, the lease epoch is invalidated and the old worker's result is discarded.
Effects and child agents already started keep running during STOP unless a propagation policy says otherwise.
Sending a signal to another agent is a transition action: delivered through a committed intent, de-duplicated by
its signal id.

---

## 8. Spawn, other promise sources, and workspaces

  emit(effect, args) → PromiseRef
  spawn(agent, input) → (AgentRef, PromiseRef)

| Source | Creates |
| --- | --- |
| effect | an invocation and a promise |
| spawn | an agent record and a completion promise |
| timer | a deadline event and a promise |
| human input | a question and a response promise |
| subgraph | no new execution unit |

A spawned agent has its own record and context. Workspaces are orthogonal: the graph declares access needs and
the engine checks permissions. Workspace file changes are **not** part of an agent's commit; a file written by an
effect is not rolled back if the agent later fails. The effect journal and recovery policies handle that.

---

## 9. Safety invariants

| Invariant | Guarantee |
| --- | --- |
| Single current state | one execution position per agent |
| Context atomicity | the context changes only at state transitions |
| Unique commit | each agent step commits at most once |
| Lease fencing | an expired attempt cannot commit |
| No phantom effect | an uncommitted intent never runs |
| Commit before launch | any external work (effect, spawn, signal, timer, question) launches only after the transition that created it committed |
| No lost intent | a committed intent survives recovery |
| Promise integrity | every promise reference corresponds to a real execution record |
| Join stability | a fixed join snapshot never changes |
| Signal consistency | the order of signals and state commits is fixed |
| No lost message | consuming a message commits with the handler's result |
| Version stability | the graph and external bindings do not change during a run |
| Resource safety | effects and child agents never exceed their allowed permissions |

The two central ones:

  c_{t+1} ≠ c_t ⟹ AgentCommit(t)        Dispatch(p) ⟹ CommittedIntent(p)

**Scope of exactly-once.**

| Target | Guarantee |
| --- | --- |
| agent state commit | at most once; exactly once when progress conditions hold |
| effect intent creation | once per logical call |
| effect delivery | may repeat, per the retry policy |
| change in the outside world | depends on the effect's idempotence or deduplication contract |
| signal application | de-duplicated by event id |

If an external system already acted but the worker died before reporting, the engine alone cannot tell; the
outcome stays `indeterminate`, surfaced as `Unknown` to the join, or settled by an operator.

---

## 10. Liveness

  □(Runnable(a) ⇒ ◇Progress(a))

Under fair scheduling and available workers, a continuously runnable agent eventually progresses.

| Condition | Requirement |
| --- | --- |
| scheduling | runnable agents and effects do not starve |
| recovery | runnable work is reassigned after worker failure |
| wake-up | a satisfied join makes its agent runnable |
| suspension | waiting agents hold no worker slot |
| cancellation | cancel requests are never lost |
| termination | unfinished work of an ended agent is cancelled or tracked |

Termination of every agent cannot be guaranteed (effects may never answer; spawns may recurse without bound):
timeouts, call-depth limits and resource limits manage it.

---

## 11. The kernel

The kernel is one pure reduction function:

  δ_G(M, event) = (M′, intents)

```
fn reduce(graph: &Agent, execution: &Execution, event: Event) -> Result<Decision, KernelError>;
```

The engine stores the decision atomically and then carries out its intents.

```
SDK definition → compiler → immutable agent graph
                                   │
            durable events ──────▶ kernel (reduce)
                                   │
                            atomic commit
                                   │
                      external execution intents
```

| Theory | In entelia |
| --- | --- |
| Extended finite state machine | state + context + transitions |
| Labelled transition system | semantics of agent and external transitions |
| Actor model | independent agents and signals |
| Futures and promises | asynchronous work and joins |
| Transactional outbox | atomicity of the commit and the execution intents |
| Hierarchical graph | subgraphs, flattened by the compiler |

---

## 12. Decisions (from the bounded verification, `formal/report/report.pdf`)

| # | Question | Decision |
|---|---|---|
| F1 | May reconcile conclude that an Unknown non-repeatable invocation did not run? | Only with provider fencing (the provider refuses the key afterwards). Otherwise it stays Unknown until it is learned to have run or an operator records a decision. |
| F2 | How far does STOP propagate? | To the target agent only. Stopping a subtree is a separate, explicit control, not STOP. A parent joined on a stopped child is shown as blocked by it. |
| F3 | What does cancellation mean for an effect? | A request. It settles the promise as cancelled and asks the provider to stop; it never undoes an outside change, and a running invocation may still complete. |
| F4 | Which commit guard? | Both: the step compare-and-set and the lease epoch. |
| F5 | When is First or Quorum ready if it cannot succeed? | As soon as success has become impossible (released, not stranded). |

## 13. Second round (normative text: `formal/README.md`)

The formal specification is now the reference for these semantics; where this plan and
`formal/README.md` differ, the specification wins.

| Topic | Decision |
|---|---|
| Effect records | An effect has an observation (what the agent sees; final once settled) and a journal record (the real invocation; it outlives cancellation and the agent's end). |
| Unknown | Observed by default: a lost non-repeatable invocation settles the promise as `unknown` and the agent decides; the journal stays Unknown until reconciled. Blocking until reconciled remains an option. |
| Reconcile | Records the applied execution's actual result (having run is not having succeeded), or `absent` with the provider key fenced. |
| FIN | Waits for everything the agent owns to settle; it cancels nothing. A transition that wants stragglers dropped says so with a cancel action. TERM and KILL cancel. |
| Cancellation | A request, never a rollback. A result that arrives later is journaled (`after_cancel`); an Unknown record is never erased. |
| Receipts | A duplicate of a committed report is answered "committed" again. |
| Scope | Workspace files are an ordinary resource changed by effects (each effect's contract); subgraphs are SDK-level definition composition; neither is part of the kernel. Workspace authority is an engine access-control contract, outside the kernel. |
| Layers | Kernel defines correct execution; the store guarantees it durably (a transaction contract); effects change the outside world. |
