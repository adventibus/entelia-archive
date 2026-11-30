# entelia protocol 3 — plan

Status: **proposed, not built.** The semantics are specified in `execution-model.md` (normative; it wins where the
two differ). This document is the engineering plan: what changes where, in what order, and how it is checked.
Decisions already taken are in §2; decisions awaiting approval are in §19. Sources are in §20.

**entelia becomes a compiled, transactional state machine runtime with asynchronous effects and explicit
synchronisation.** Every agent is a compiled graph of states; each state has a handler, a join condition and
outcome-keyed transitions; transitions carry actions that create external work (effects, child agents, timers,
questions, signals) as **promises**. A state transition is the only commit boundary of an agent's context, and
**external work launches only after the transition that created it has committed.** The kernel is one pure
function, `reduce(graph, execution, event) → decision`. Protocol 2 compatibility is dropped on purpose.

---

## 1. Principles

The seven axioms of the execution model, plus the rules the engineering must keep:

1. **Single state** — one current state per running agent.
2. **Atomic transition** — the context changes only through state transitions.
3. **Pure state** — handlers return an outcome and a value; they never change the outside world. (Not necessarily
   deterministic: checkpointing, not replay.)
4. **Declared transition** — every transition and every place external work starts is in the graph.
5. **Durable effect** — external work is created by transitions and has its own lifecycle.
6. **Explicit synchronisation** — results reach an agent only through declared joins or event conditions.
7. **Engine authority** — workers compute; only the engine commits.
8. **Commit before launch, no exceptions** — `Commit(T) ≺ Launch(E_T)` for effects, spawns, signals, timers and
   questions alike.
9. **One language-independent definition protocol**; SDKs differ only in syntax. Everything is defined in code.
10. **The engine is the single scheduler** of compute tasks (agent workers) and effect tasks (effect workers).

---

## 2. Decisions taken

| # | Decision | Where it lands in the model |
| --- | --- | --- |
| 1 | Effects are explicit in the graph | effects are **actions on transitions**, never calls inside handlers |
| 2 | Eager linking at the first step | the linker pins every import before the first transition (§8) |
| 3 | No recursion analysis for now | spawns are independent agent records; only run-time limits (§19, item 12) |
| 4 | Typed payloads | a handler's value `x` feeds its transition's actions; shapes checked against linked schemas |
| 5 | Native parallelism | a transition may emit many promises at once; a later state's **join** waits on any set of them, with a deadline |
| 6 | Effect workers pull effect tasks | committed intents become queued effect tasks; no agent-worker hop, no engine outbound calls |
| 7 | The engine is the single scheduler | one queue, one poll/lease/fence/heartbeat mechanism |
| 8 | Compute is atomic and side-effect free | axiom 3 |
| 9 | Started work is a durable reference | promise references live in the context; any later join may observe them; **joins never consume or cancel** |
| 10 | The formal execution model | adopted as the specification (`execution-model.md`) |
| 11 | Commit before launch | axiom 8; invariant "commit before launch" |

---

## 3. Architecture

```
 SDK (Py/TS/Rust) ── definitions ──▶ Compiler ──▶ Registry (immutable graphs, by content id)
        │                                              │ run start
        │ handlers / effect impls                      ▼
        │                                           Linker ── binding table (pinned per run)
        ▼                                              │
 Agent workers ◀── compute tasks ──┐                   ▼
 Effect workers ◀── effect tasks ──┤   Engine ┌────────────────────────────────────────────┐
        │  results by reference    └──────────│ Queue (single scheduler)                   │
        └──────── report ────────────────────▶│ Kernel: reduce(graph, execution, event)    │
                                              │ Commit (one transaction: state, context,   │
                                              │   promises, intents, receipt)              │
                                              │ Dispatcher: committed intents → launch     │
                                              │ Invocation journal · Workspace manager     │
                                              └────────────────────────────────────────────┘
```

| Component | Owns | Never knows |
| --- | --- | --- |
| SDK | declaring agents and effects in code, serialising definitions, running handlers | graph analysis |
| Compiler | definition → immutable graph; validation; analysis; static plan; subgraph flattening | workers, other agents' versions |
| Registry | definitions and graphs (durable); worker sessions (transient) | — |
| Linker | resolving imports to pinned versions per run | — |
| Kernel | `reduce()`: pure rules over one execution and one event | effect names, versions, paths, workers |
| Commit | the outbox transaction: execution record, promises, intents, join snapshots, receipt | — |
| Dispatcher | launching committed intents (effects → queue, spawns → records, timers, questions, signals) | — |
| Queue | handing out compute and effect tasks under limits, leases, fencing | — |
| Invocation journal | effect invocations, keys, policies, results by reference | — |
| Workspace manager | grants and the permission chain | — |

Kept from protocol 2: sessions, heartbeats, polling, leases and fencing, the journal, signed tokens and grants,
results by reference, workspace providers, the STOP/CONT/TERM/KILL/USR signals.

---

## 4. The agent model

```
Agent      = { name, version, start, imports, workspace, on_finish, states }
State      = { handler, join, transitions: { Outcome: Transition } }
Transition = { actions: [Action], target: StateId | finish }
Action     = emit(effect_import, from, bind)        # one or many effects (map over the value)
           | spawn(agent_import, from, bind)        # child agents; binds AgentRef + completion promise
           | timer(seconds | from, bind)            # a deadline promise
           | ask(from, bind)                        # a question to a person; response promise
           | signal(target, kind, from)             # STOP/CONT/TERM/KILL/USR to another agent
           | cancel(promises)                       # request cancellation of named promises
Join       = Ready | All(names) | Any(names) | FirstSuccess(names) | Quorum(n, names)
           | Deadline(name) | Message(filter) | combinations (e.g. All(jobs) or Deadline(t))
```

- **Every state runs a handler** once its join is ready. The handler receives the context and the **join
  snapshot** `v` (the frozen results of the promises it waited on, including failures, timeouts, cancellations and
  unknowns) and returns an outcome `o`, a new context `c′` and a value `x`. The handler decides what failures mean.
- **The transition** for `o` is looked up (undeclared → the step faults). Its actions take their arguments from `x`
  (`from`) and bind the new promise references into the context under declared names (`bind`).
- **Joins** wait on promise names bound in the context. They never consume or cancel: a later state may observe
  the same promise again. Cancelling is an explicit `cancel` action.
- **Subgraphs** are a compiler construct flattened into ordinary states; the kernel never sees them.
- **No special node kinds.** "Call an agent" is a transition that spawns and a next state with `join All(child)`;
  "fan out" is an `emit` over a list plus a join; "wait for a person" is `ask` plus a join; "sleep" is `timer` plus
  a join; "deadline" is a timer promise inside the join.

**Values and payload shapes** (decision 4):

| Action | Its input from `x` | Checked against |
| --- | --- | --- |
| `emit` | arguments, or a list of arguments for a map; inline up to 64 KiB each, else an artifact `$ref` | the linked effect's input schema |
| `spawn` | the child's input, or a list | the linked agent's input schema |
| `ask` | question, schema, default, timeout | the schema in the definition wins |
| `timer` | seconds (or a static value) | number |
| `signal` | message for USR | — |
| `finish` | the result | the agent's output schema, if declared |

A value that does not match faults the step with a precise message, for example
`outcome 'review' of state draft: spawn reviewer input does not match reviewer@1.3.0 input_schema: <why>`.
Cap: 1 MiB per value.

**Promise ids are deterministic**: `id(agent, step, action, index)`, stable across retries.

---

## 5. Concurrency, joins and termination

**Starting many things at once.** One transition may emit a list of effects, spawn several children, start a timer
and ask a question together; all of them commit with the transition and launch after it. The agent moves on at
once; its next state runs when its own join is ready (a state with join `Ready` runs immediately — the agent keeps
working while the external work proceeds).

**Joins.**

| Join | Ready when |
| --- | --- |
| `All(B)` | every promise in B is settled (`All([])` is ready at once) |
| `Any(B)` | at least one is settled (`Any([])` is invalid) |
| `FirstSuccess(B)` | one succeeded, or success is no longer possible |
| `Quorum(n, B)` | n succeeded, or that is no longer possible |
| `Deadline(t)` | the timer promise t fired |
| `Message(filter)` | a matching USR message is in the inbox |
| `X or Y` | either becomes ready (e.g. `All(jobs) or Deadline(turn)`) |

When a join becomes ready its target set and observed results are frozen in a **join snapshot**, persisted as
engine metadata before the handler runs. A retried handler sees exactly the same snapshot; a later state that waits
on the same promises takes a new snapshot of their then-current status.

**Late results are ordinary observations.** A promise not yet settled when a snapshot was taken keeps running; a
later state that observes it (by joining on it, or because the handler reads its status in a later snapshot) sees
its result. No separate "pending events" machinery is needed: the LLM agent library records in `data` which results
it has already shown to the model.

**Termination** (open point 2 of the model; recommendation in §19): an agent declares `on_finish` for promises it
created that are still running when it reaches `finish` — `cancel` (default), `await`, `handoff` to the parent, or
`abandon`. Results that settle after their agent ended are journalled as `orphaned`; effects that complete after a
cancel request as `completed_after_cancel`. Neither changes any committed context.

**Ownership.** A promise belongs to the agent whose transition created it; its reference can be copied freely
(observation is reading), but only the owner can cancel it or must account for it at finish.

---

## 6. Effects and the single scheduler

**An effect's life, in commit-before-launch order.**
1. A transition with an `emit` action commits (the outbox transaction): the new state, the context with the
   promise references, the promises (`pending`), and one invocation intent per effect with its deterministic key.
2. The dispatcher turns each committed intent into a queued effect task: pinned version and digest from the
   binding table, policy, workspace chain (§10).
3. An effect worker long-polls; it is offered the task only if it registered the pinned `effect@version` with the
   same digest. Handing it out marks the invocation `sent` and signs the token and grants.
4. The worker runs the effect, writes the result object through its grant, and reports with its session id (which
   must match).
5. The journal settles the promise (an external transition: it changes promises, never the agent's context); if
   the promise is in a waiting state's join, the join is re-evaluated.

Journal statuses: `queued`, `sent`, `completed`, `failed`, `indeterminate`, `cancel_requested`, `cancelled`,
`completed_after_cancel`, `orphaned`. Promise statuses: `Pending`, `Running`, `Succeeded`, `Failed`, `Unknown`,
`Cancelled`.

**Loss and deadlines.** A worker lost mid-task or a task past its deadline makes the invocation `indeterminate`.
The policy decides: `read_only`, `idempotent` and `deduplicated` effects are re-queued under the same key; a
`non_repeatable` effect settles its promise as `Unknown`, which the waiting handler sees; an operator, or a
reconcile query by the same call id, may later settle it (open point 1). `progress` reports renew the deadline.
With no live worker for the pinned version the task stays queued and the run shows `waiting` with the reason.

**Cancel is a request.** Queued tasks are withdrawn; a sent task learns of the request on its worker's next poll
or heartbeat (the handler sees a cancelled flag); a side effect already under way cannot be undone.

**Execution mode** (effect definition, modelled on MCP task support): `sync` (the agent's join should wait for it;
`hard_timeout` fails it), `auto` (expected short; `soft_deadline` hints the join's deadline), `background`
(expected long; libraries such as the LLM agent never include it in a turn's join). Child agents started from tool
calls are background. External MCP tools with task support are polled through `tasks/get`.

**The queue** (`crates/engine/src/queue.rs`) holds compute tasks (one per runnable agent: current state's join
ready, not stopped) and effect tasks. A task is handed out only when every limit has room: per-transition
`max_concurrency` for an emitted list; per `effect@version`; keyed groups and rates (`scheduling: {group,
concurrency, rate, key}` hints on effect definitions, operator overrides); engine-wide caps. Order: priority
(0–9), then weighted round-robin across runs. Work that cannot be admitted stays queued with its reason
(`queued: group "openai" at 4/4`), never failed. Waiting agents hold no slot. `GET /api/queue`,
`GET`/`PUT /api/scheduler`. Rate buckets in memory for now.

---

## 7. Compiler

Pipeline: parse and normalise → flatten subgraphs → validate → analyse → emit. The graph id is the hash of the
canonical compiled graph.

**Errors** (the definition is refused; all reported at once):
- `start state "s" is not a state`
- `state "s": outcome "o" goes to unknown state "t"`
- `state "s": outcome "o" emits import "a", which is not declared` / `… "a" is an agent; emit needs an effect`
- `state "s": join waits on "jobs", which is not bound on every path into "s"` (definite-binding analysis)
- `state "s": join Any over an empty set`
- `state "s": two actions bind "jobs"` within one transition
- `state "s": workspace "write" exceeds the agent's "read"`
- `digest does not match the declaration (sdk computed X, engine Y)`

**Warnings** (stored): unreachable states; states that cannot reach `finish`; imports never used; a promise bound
but never joined and still possibly running at `finish` (covered only by `on_finish`); an effect whose policy is
non-repeatable whose waiting handler has no outcome for `Unknown` results (checked when the SDK declares outcome
coverage).

**Analysis stored as the static plan** (served at `GET /api/agents/{name}/{version}/graph`): reachability, loops
(strongly connected components), fewest steps to finish, for each transition the effects and agents it launches
(`launches`) and transitively from each state, and each join's targets and kind. Not used by the scheduler yet;
later it feeds capacity reservation, pre-warming, prefetching and placement.

---

## 8. Linker

At run start the engine resolves the whole closure of imports reachable from the root graph, recursively through
spawned agents (cycles fine, visited by graph id): the newest version matching each range among `active` and
`deprecated`, preferring one with a live worker; plus the static workspace chain. Failure refuses the start:
`409 cannot link run: research@1.0.0 import reviewer → reviewer ^1: no version matches`. The **binding table** is
written before the first transition and never changes (axiom: version stability). A missing live worker does not
block the start (`waiting`). `POST /api/check` is the dry run.

---

## 9. Kernel, commit and events

```
fn reduce(graph: &Agent, execution: &Execution, event: Event) -> Result<Decision, KernelError>;
```

Events: `HandlerResult{attempt, outcome, context, value}`, `PromiseSettled{promise, status, result_ref}`,
`TimerFired`, `MessageArrived`, `Signal{kind, id}`, `LeaseExpired`, `RunStarted`.

A `Decision` is one of: commit a transition (new state, step + 1, context, new promises, intents, receipt);
record a join snapshot and mark the agent runnable; record a control change (stopped, terminated); refuse (stale
epoch, undeclared outcome, invalid value → fault).

**The commit is one transaction** (outbox): validate lease and epoch; update the context; create promises;
persist intents; advance the state; increment the step; persist the commit receipt. `complete` waits for that
commit (up to 30 s) and answers `committed: true` with the receipt, or `committed: false` with the reason; a
repeated `complete` after a lost reply returns the stored receipt. **Nothing is launched before the commit.**

**Signals** arrive as events and change only the inbox or control metadata. They are serialised with commits per
agent: if the commit wins, the agent reaches the next state and then stops; if STOP wins, the lease epoch is
invalidated and the old worker's result is discarded. STOP does not stop started effects or children unless a
propagation policy says so (open point 3). Signals to other agents are `signal` actions, launched after commit and
de-duplicated by signal id.

Records: one current state, one lease and epoch, the context (input, data, promise references, child references),
the step, the status. Promises, the inbox, join snapshots and leases live outside the context. Caps: 10,000
promises per agent, 1 MiB value, results above 1 MiB by reference.

Stores: a fresh data folder is required ("this data folder holds protocol-2 runs; entelia 0.1 needs a fresh data
folder"). Graphs, bindings, records, promises, intents, snapshots and receipts live in the existing document tables
of SQLite and Postgres.

---

## 10. Workspaces

Orthogonal to the execution model: the graph declares needs, the engine checks them, and file changes are never
part of an agent's commit.

- Access `none < read < write`; every effect must satisfy
  `effect's need ≤ transition's allowance ≤ agent's allowance ≤ run's access`.
- The compiler checks transition against agent; the linker checks each pinned effect's need and refuses the start
  on a mismatch (`import save links workspace:write@1.0.0, which needs write; transition save allows read`); the
  dispatcher re-checks before launching and refuses rather than narrowing.
- Default deny: a run's own workspace gives write; any other needs an explicit grant or operator-given access;
  ownerless no longer means write.
- A spawned agent's workspace is explicit: the parent's, narrowed to the smallest of the parent's access, the
  child's allowance and the action's limit. No walking up the run name.
- Concurrent effect writes: last-writer-wins at file level now; optional per-promise sub-paths
  (`files/promises/<id>/`); a conflict policy with per-file leases later.
- Kept distinct: mutable files, immutable artifacts, immutable effect results. Agent recovery never rolls back
  files; the effect journal and policies cover them.

---

## 11. Protocol routes

Transport prefix `/v2`, protocol string `"3"`; protocol-2 workers are refused ("upgrade the SDK to 0.1").

| Worker route | Purpose |
| --- | --- |
| `POST /v2/sessions` | register: `protocol: ["3"]`, agents, effects; `connectivity` refused |
| `POST /v2/sessions/{s}/definitions` | more definitions |
| `POST /v2/sessions/{s}/beat` | heartbeat; the answer may carry cancel requests |
| `POST /v2/sessions/{s}/poll` | compute tasks (state, handler, context, join snapshot) or effect tasks, up to `max` |
| `DELETE /v2/sessions/{s}` | leave |
| `POST /v2/attempts/{a}/complete` | outcome, context, value; answers committed (with receipt) or not |
| `POST /v2/attempts/{a}/artifacts`, `GET /v2/attempts/{a}/artifacts/{kind}` | artifacts |
| `POST /v2/invocations/{i}/report` | effect result; session-checked |
| `POST /v2/invocations/{i}/progress` | progress; renews the deadline; session-checked |

Removed: attempt `/invocations`, `/children`, `/unreachable`, agent-side `GET /v2/invocations/{i}`, `/invoke`.

| New management route | Purpose |
| --- | --- |
| `GET /api/agents/{name}/{version}/graph` | compiled graph, analysis, problems |
| `GET /api/graphs/{id}` | a graph by content id |
| `GET /api/runs/{id}/bindings` | binding table |
| `GET /api/runs/{id}/promises` | promises, their status and owner |
| `GET /api/runs/{id}/snapshots` | join snapshots per step |
| `POST /api/runs/{id}/promises/{p}/cancel` | cancel request |
| `GET /api/queue`, `GET`/`PUT /api/scheduler` | queue and limits |
| `POST /api/check` | link dry run |
| `POST /api/invocations/{i}/resolve` | settle an unknown outcome |

The app reads graphs (states, handlers, joins, transitions with their actions and outcome labels), runs (current
state, promises, snapshots, receipts) and history (each commit: from, outcome, to, actions launched).

---

## 12. SDKs

The three SDKs bind the same model; they declare, serialise and run handlers.

```python
class Research(Agent):
    name = "research"
    version = "1.0.0"
    web = EffectRef("search:web", "^1")
    reviewer = AgentRef("reviewer", "^1")
    workspace = WorkspaceRequirement("write", required=True)
    on_finish = "cancel"

    @state(
        start=True,
        transitions={
            "search": Go(
                "gathered",
                emit=web.map(bind="jobs", max_concurrency=8),
                timer=Timer(120, bind="limit"),
            ),
            "skip": Finish(),
        },
    )
    async def plan(self, ctx, data):
        return Outcome("search", [{"q": q} for q in data["queries"]])

    @state(
        join=All("jobs") | Deadline("limit"),
        transitions={
            "review": Go("reviewed", spawn=reviewer.call(bind="review")),
            "give_up": Finish(),
        },
    )
    async def gathered(self, ctx, data):
        hits = [r.value for r in ctx.snapshot["jobs"] if r.succeeded]
        return Outcome("review", {"hits": hits}) if hits else "give_up"

    @state(join=All("review"), transitions={"done": Finish()})
    async def reviewed(self, ctx, data):
        return Outcome("done", ctx.snapshot["review"][0].value)
```

```ts
defineAgent({
  name: "research", version: "1.0.0", start: "plan",
  imports: { web: effectRef("search:web", "^1"), reviewer: agentRef("reviewer", "^1") },
  states: {
    plan: state(planHandler, {
      search: go("gathered", { emit: emit("web", { bind: "jobs", maxConcurrency: 8 }), timer: timer(120, "limit") }),
      skip: finish() }),
    gathered: state(gatheredHandler, { review: go("reviewed", { spawn: spawn("reviewer", { bind: "review" }) }),
                                       give_up: finish() },
                    { join: or(all("jobs"), deadline("limit")) }),
    reviewed: state(reviewedHandler, { done: finish() }, { join: all("review") }),
  },
});
```

```rust
Agent::new("research", "1.0.0")
    .import_effect("web", "search:web", "^1")
    .import_agent("reviewer", "reviewer", "^1")
    .state("plan", plan, Transitions::new()
        .go("search", "gathered", Actions::new().emit_map("web", "jobs").max_concurrency(8).timer(120, "limit"))
        .finish("skip"))
    .state_with_join("gathered", Join::all("jobs").or(Join::deadline("limit")), gathered, Transitions::new()
        .go("review", "reviewed", Actions::new().spawn("reviewer", "review"))
        .finish("give_up"))
    .state_with_join("reviewed", Join::all("review"), reviewed, Transitions::new().finish("done"))
```

Handler context: `input`, `data`, `promises` and `children` (references), `snapshot` (the join snapshot),
`inbox` (messages, for message joins), `imports` (read-only specs), artifact `publish`/`read`, `note` — nothing that
reaches outside. Workers run one poll loop for compute and effect tasks (effect tasks in a pool of
`effect_slots`); effect workers no longer serve HTTP or sockets. The effect author's API (`@effect`,
`EffectContext` with grant, progress, cancelled) is unchanged.

Migrated: quickstart, assistant, survey (three languages), test agents, extension tests, the LLM agent base class,
TypeScript SDK tests, conformance helpers; shared definition fixtures prove the SDKs serialise identically.

---

## 13. Worked example: the LLM agent

```
 think ──"ask"/emit llm(bind=reply)──▶ reply [join All(reply)]
   ▲                                       │ handler: parse reply
   │                     ┌─────────────────┼───────────────────┬──────────────────────┐
   │                 "tools"            "wait_for"           "cancel"            "answer"
   │   emit tools.map(bind=turn_k),  timer(bind=wait_k)   cancel(jobs)          finish
   │   timer(T, bind=turn_deadline)         │                  │            (on_finish: cancel)
   │                     ▼                   ▼                  │
   │     turn [join All(turn_k) or     jobs [join All(named) or │
   │           Deadline(turn_deadline)]       Deadline(wait_k)] │
   │                     │ handler: one tool result per call;   │
   │                     │ placeholders for unsettled calls     │
   └─────────────────────┴──────────────────────────────────────┘
```

- **One model turn's tool calls are emitted together** by one transition (a map over the tool calls, at most 8 in
  flight), with a turn timer. The `turn` state waits for `All(turn_k) or Deadline(turn_deadline)`; `T` is the
  smallest `soft_deadline` of `auto` tools, else the class's `turn_deadline`; `background` tools are emitted but
  left out of the join.
- **The `turn` handler** writes one tool result per call (model APIs require it right after the call): real results
  for settled calls, and a fixed placeholder for the rest —
  `Tool <name> (job <promise>) is still running in the background. Its result is NOT known yet; do not assume or
  invent it. It will arrive in a later message. You can call wait_for or cancel with this job id.`
  (the MCP `immediate_response` text when present).
- **Late results:** each `think` handler checks its snapshot for promises it has not yet reported (tracked in
  `data`) and renders newly settled ones as one new message marked as tool data (`Background job <promise>
  (<tool>) completed: …`). The original placeholder is never rewritten. An idle conversational agent waits in a
  state with join `Any(background) or Message(*)`, with batching.
- **`wait_for(jobs, seconds)`** is a transition to the `jobs` state with a timer; **`cancel(jobs)`** is a `cancel`
  action. At most 16 background jobs per agent; a `summarize` step can join jobs from several turns.
- Placeholder and late-result wording live in the LLM agent library; the engine stays provider-neutral.

---

## 14. Problems found in today's code

| Problem | Verdict | Where | Fixed by |
| --- | --- | --- | --- |
| Workspace access falls back to write without a grant | confirmed | `workspaces.rs:14-15`, `:22`; `scheduler.rs:53-57` | default deny (§10) |
| An effect needing write can get a read grant and fail later | confirmed | `invoke.rs:239` | refuse before launch |
| Children find parents' workspaces by walking up the run name; the explicit spawn workspace is discarded | confirmed | `core.rs:260-274`; `kernel/lib.rs:366-368`; `scheduler.rs:365-373` | explicit child workspaces |
| `complete()` answers "accepted" before the commit | confirmed | `scheduler.rs:599-611`, `:459-474` | committed receipts (§9) |
| Effect reports are not tied to the session that took the call | partly | `http.rs:564`; `invoke.rs:289`, `:328`, `:355` | mandatory matching session |
| A non-ASCII run name never starts its children | confirmed: SQLite compares characters with bytes | `store-sqlite/src/lib.rs:171-198` | byte-exact prefix ranges in both stores |
| `#`, `?`, `%2F` in a run name: accepted, never run | attempt ids unescaped in URLs in all SDKs | `worker.py:231`, `context.py:75`, TS and Rust | name grammar + URL escaping |
| `..` / `.` as a run name: results written outside the run folder (path traversal) | confirmed | result paths, `workspace_for_run` | name grammar |
| No length limit on run or child names | confirmed | run start, spawn names | 128 per name, 1,024 per full id |

Name grammar (build step 0): `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` per name, at most 1,024 characters per full id;
checked at run start (`400 run id "a#b" is not valid: use 1 to 128 of A-Z a-z 0-9 . _ - starting with a letter or
digit`) and for spawn names (the step faults); SDKs check locally and percent-encode URL segments.

---

## 15. Formal foundations and verification

`execution-model.md` gives the axioms, the two transition systems, join semantics, signal semantics, 13 safety
invariants (single current state, context atomicity, unique commit, lease fencing, no phantom effect, commit before
launch, no lost intent, promise integrity, join stability, signal consistency, no lost message, version
stability, resource safety), the scope of exactly-once, and liveness conditions.

**Why this shape is sound** (from the theory study):
- Each agent graph is a sequential extended state machine; soundness reduces to "every reachable state can reach
  finish", checked in linear time. Concurrency lives in promises, not in graph joins, which avoids the OR-join
  problem and the undecidable soundness of cancellation regions in workflow nets.
- Joins over promises are the futures model: observation is reading; failure is a settled value; frozen snapshots
  give replay-free recovery.
- The commit is a transactional outbox; commit before launch gives the output-commit rule.
- At-least-once delivery + idempotence or deduplication = effectively-once; a non-repeatable effect with an unknown
  outcome cannot be exactly-once (two generals), so `Unknown` is a first-class promise status.
- Spawn trees cannot deadlock; unbounded recursion is a resource problem (limits, not analysis).

**Verification before building** (build step R): a small **reference interpreter** of `reduce()` (pure, in Rust,
the future kernel crate's core) and a **TLA+ model**, both exercising the six situations — transition commit,
effect dispatch, effect resolution, join, signal, crash recovery — and checking the invariants above plus liveness
under fairness. Model size: 2 workers, 2–3 promises, epochs up to 3, one spawn of depth 2 (about 10⁵–10⁷ states
with symmetry in TLC; Apalache for larger). Six known bugs are seeded first to show the checks catch them; later,
traces from the engine's commit log are validated against the model.

---

## 16. Tests

Conformance v3, on SQLite and Postgres:
- registration: every compiler error, stored warnings, stable graph id, protocol 2 refused;
- linking: refused start with the missing imports, binding table pinned across a restart and a newer version, dry
  run;
- commit: undeclared outcome faults, invalid value faults, `committed: false` after a lost lease, the stored
  receipt returned on a repeated `complete`, **no intent launched before its commit** (crash injected between
  commit and launch, and before commit);
- effects: tasks only for the pinned version and digest, a repeated poll returns the same task, wrong or missing
  session refused, loss and deadline → `Unknown` per policy, progress renews, unknown settled later by resolve;
- joins: `All`, `Any`, `FirstSuccess`, `Quorum`, `Deadline`, `Message`, `or` combinations, `All([])` ready,
  `Any([])` refused, frozen snapshot reused by a retried handler (FirstSuccess keeps its choice), a later state
  re-observing a promise, a map of five with concurrency two;
- signals: commit-vs-STOP races both ways, CONT, TERM path, KILL fencing, USR to the inbox, a signal action to
  another agent de-duplicated;
- termination: `on_finish` cancel, await, handoff, abandon; `orphaned` and `completed_after_cancel` journalled;
- scheduler: shared poll and fencing, group concurrency and rate, priority, round-robin, backpressure reasons,
  waiting agents hold no slot;
- workspaces: default deny, link-time refusal, child narrowed, no walk to the parent;
- names: the run-ID cases of §14;
- the LLM agent: parallel tool calls, one slow tool reported later.

Unit tests: `reduce()` rules, compiler analysis (definite binding, reachability, loops), linker, queue, per-SDK
serialisation against shared fixtures.

---

## 17. Build sequence

| # | Step | Check | Size |
| --- | --- | --- | --- |
| 0 | Run-name grammar, byte-exact store prefixes, SDK URL escaping (today's bugs) | `cargo test -p entelia-store-sqlite`; `pytest tests/conformance/test_ids.py` | S |
| R | Reference interpreter of `reduce()` + TLA+ model; the six situations; invariants; seeded bugs caught | `cargo test -p entelia-kernel reference`; TLC | M |
| A1 | Kernel: `reduce()` over the compiled graph, events, decisions, join snapshots, signals | `cargo test -p entelia-kernel` | L |
| A2 | Commit (outbox transaction, receipts) and the dispatcher (launch after commit) in both stores | `cargo test -p entelia-engine commit`; crash-injection tests | M |
| A3 | Compiler: flattening, validation, definite binding, analysis, static plan | `cargo test -p entelia-engine compiler` | L |
| A4 | Linker and binding table, dry run | `cargo test -p entelia-engine linker` | M |
| A5 | Queue: single scheduler, keyed limits, priority, fairness, backpressure | `cargo test -p entelia-engine queue`; `pytest -k queue` | L |
| A6 | Effect tasks by poll, journal statuses, cancel requests, progress, unknown resolution | `pytest tests/conformance -k "effect or cancel"` | M |
| A7 | Workspace chain, default deny | `pytest -k workspace` | M |
| A8 | Conformance v3 (all of §16) on both stores | `pytest tests/conformance` | L |
| A9 | Python SDK (states, joins, transitions with actions; one poll loop with an effect pool; MCP task polling), LLM agent, examples, tests | `pytest tests/sdk tests/extensions examples` | L |
| B1 | TypeScript SDK and survey inspector | `cd sdk/typescript && npm test` | M |
| B2 | Rust SDK, survey inspector, three-language survey | `cargo test`; `pytest tests/cross` | M |
| B3 | Docs (protocol v3 from the execution model), schemas, release notes, version | `mkdocs build --strict`; `scripts/openapi.py --check` | M |
| C | App API fields, then the app's graph views (states with joins; transitions labelled with outcomes and their actions; promises and snapshots on runs) | `pytest -k "graph or promises"`; app end-to-end | S + app round |

Sizes: S ≈ a day, M two to four days, L ≈ a week. R must pass before A1; phase A green before B; nothing ships
until B3 (protocol-2 workers are refused).

---

## 18. Risks

| Risk | Mitigation |
| --- | --- |
| The model is a draft, not proved | Step R (reference interpreter + TLA+) before any engine work |
| Big-bang break between engine and SDKs | Phase A green before B; nothing ships before B3 |
| Every external action waits for a commit (latency) | Commit is one local transaction; launch is immediate after it; long polls wake on enqueue |
| The engine holds effect arguments | 64 KiB inline cap, artifact `$ref` above, arguments kept out of history listings |
| Handlers must interpret failures themselves | Typed snapshot results (`succeeded`, `failed`, `timed out`, `unknown`, `cancelled`) and SDK helpers; compiler warnings for unhandled unknowns |
| Promise growth in long-lived agents | 10,000 cap; results by reference |
| Cancel cannot recall a running side effect | Cancel is a request; `completed_after_cancel` journalled |
| Rate state lost on restart | Accepted now |
| SDKs serialise differently | Shared fixtures |
| Weak models invent results from placeholders | Fixed, tested wording |
| Compute purity not enforceable | Nothing outside exposed to handlers; documented |
| OpenAI background mode keeps data under zero data retention | Effects using it must say so |
| Protocol-2 data folders | Fresh data folder required |

---

## 19. Decisions awaiting approval

- [ ] 1. **Adopt `execution-model.md` as the specification** (states = handler + join + transitions; actions on
      transitions; promises; frozen join snapshots; `reduce()`; commit before launch).
- [ ] 2. Step R (reference interpreter + TLA+ of `reduce()` and the six situations) before any engine work.
- [ ] 3. Open point 1 — correcting `Unknown` later: a settled-later promise changes only the promise; snapshots
      already taken stay as they were; a later state observing it sees the corrected result. *Recommended.*
- [ ] 4. Open point 2 — unfinished promises at termination: `on_finish` per agent, `cancel` by default (`await`,
      `handoff` to the parent, `abandon` allowed); late results journalled as `orphaned`. *Recommended.*
- [ ] 5. Open point 3 — STOP propagation: STOP affects the agent only by default; a declared `propagate:
      children | effects | all` option. *Recommended.*
- [ ] 6. Typed values for actions, checked against linked schemas.
- [ ] 7. Effect execution modes `sync`, `auto`, `background`; child agents from tool calls are background.
- [ ] 8. Placeholder and late-result wording in the LLM agent library.
- [ ] 9. Ownership: only the creating agent cancels or accounts for a promise; references are freely copyable;
      handoff only to the parent at finish.
- [ ] 10. Arguments inline up to 64 KiB, larger ones as artifact references.
- [ ] 11. Concurrent workspace writes last-writer-wins at file level now; optional per-promise sub-paths.
- [ ] 12. Run-time limits now (spawn depth, fan-out, deadlines on joins; waiting agents hold no slot); no static
      recursion analysis.
- [ ] 13. Rate-limit buckets in memory for now.
- [ ] 14. Optional imports dropped in v3.
- [ ] 15. Version: **0.1.0** (first PyPI release) or **0.0.4** (GitHub only); a fresh data folder either way.

---

## 20. Sources

Systems (official documentation):
[Temporal limits](https://docs.temporal.io/workflow-execution/limits) ·
[Temporal deterministic constraints](https://docs.temporal.io/workflow-definition#deterministic-constraints) ·
[Temporal child workflows](https://docs.temporal.io/develop/python/child-workflows) ·
[Temporal cancellation](https://docs.temporal.io/develop/python/cancellation) ·
[Step Functions Parallel](https://docs.aws.amazon.com/step-functions/latest/dg/state-parallel.html) ·
[Step Functions Distributed Map](https://docs.aws.amazon.com/step-functions/latest/dg/state-map-distributed.html) ·
[Durable Task orchestrations](https://learn.microsoft.com/en-us/azure/durable-task/common/durable-task-orchestrations) ·
[Durable Functions fan-out/fan-in](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-cloud-backup) ·
[Durable Functions timers](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-timers) ·
[Restate concurrent tasks](https://docs.restate.dev/develop/ts/concurrent-tasks) ·
[LangGraph graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) ·
[LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) ·
[Conductor fork/join](https://orkes.io/content/reference-docs/operators/fork-join) ·
[Conductor join](https://orkes.io/content/reference-docs/operators/join) ·
[Inngest step parallelism](https://www.inngest.com/docs/guides/step-parallelism) ·
[Inngest concurrency](https://www.inngest.com/docs/guides/concurrency) ·
[Hatchet concurrency](https://docs.hatchet.run/home/concurrency) ·
[BPMN 2.0.2](https://www.omg.org/spec/BPMN/2.0.2/) ·
[Workflow patterns](http://www.workflowpatterns.com/patterns/control/).

LLM tool calls:
[Anthropic: handling tool calls](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) ·
[Anthropic: parallel tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use) ·
[OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling) ·
[OpenAI background mode](https://developers.openai.com/api/docs/guides/background) ·
[MCP tasks (2025-11-25)](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/tasks) ·
[OpenAI Agents SDK tools](https://openai.github.io/openai-agents-python/tools/) ·
[Claude Code tools reference](https://code.claude.com/docs/en/tools-reference).

Theory:
[Soundness of workflow nets (FAC 2011)](https://doi.org/10.1007/s00165-010-0161-4) ·
[Workflow nets (JCSC 1998)](https://doi.org/10.1142/S0218126698000043) ·
[Durable Functions semantics (OOPSLA 2021)](https://doi.org/10.1145/3485510) ·
[Beldi (OSDI 2020)](https://www.usenix.org/conference/osdi20/presentation/zhang-haoran) ·
[Boki (SOSP 2021)](https://doi.org/10.1145/3477132.3483541) ·
[Formal semantics of serverless (OOPSLA 2019)](https://doi.org/10.1145/3360575) ·
[How Amazon uses formal methods (CACM 2015)](https://doi.org/10.1145/2699417) ·
[TLA+ tools (2022)](https://arxiv.org/abs/2211.07216) ·
Harel, *Statecharts* (1987) · Hewitt and Agha, actors · Baker & Hewitt (1977) and Liskov & Shrira (1988), futures
and promises · Plotkin & Pretnar, algebraic effects and handlers · Garcia-Molina & Salem, *Sagas* (1987) ·
transactional outbox · JEP 453, structured concurrency.
