# entelia protocol, version 3

The contract between the entelia engine, its workers and its clients. The engine is the control
plane: it owns every run's state, validates and commits every transition, journals every effect
invocation and grants storage. Agent code and effect code run in workers, which pull tasks. Data
(results, large values, files) moves between workers and storage by reference, never through the
engine.

The execution model is specified in TLA+ (`formal/specs/Kernel.tla`, `Engine.tla`) and checked by
TLC; `formal/README.md` maps each part below to the specification. The Rust kernel
(`core/kernel/src/exec.rs`) and engine (`core/engine/src/exec.rs`) are checked against the same
models state by state.

## 1. Roles

| Role | Does | Talks to |
|---|---|---|
| Engine | Definitions and linking, scheduling, leases, activation, the invocation journal, timers, grants, the management API | Store, workspace provider (metadata and grants only) |
| Worker | Runs agent states (step tasks) and effects (invoke and reconcile tasks) | Engine (`/v3`), objects and workspaces (by grant), outside services |
| Client | Publishes definitions; starts, reads and controls runs; answers tasks | Engine (`/api`) |
| Runtime manager | Starts and stops processes (standalone) | The processes it manages; attaches to the engine |

## 2. The model

An **agent** is a graph of states. A **state** declares what it *may* do (static), and its handler
decides what it *does* (dynamic):

```
State      = { to: [state | "finish" | "fail"], uses: { import alias: max per transition } }
handler(context, snapshot) -> Transition | pending | fault
Transition = { to, action, ctx, consume }               one commit, exactly one action
action     = go | emit(items, label) | spawn(children, label) | join(cond)
           | cancel(sel) | signal(sel, sig) | drop(sel) | finish(result) | fail(error)
```

- A **transition** commits the next context (`ctx`), the next state and its one action in one store
  transaction. Promises exist from that commit; effects, children and timers start only after it.
- **Pending** is not a transition: nothing in the agent changes. The engine runs the agent again
  after its next event (below).
- A **fault** (the handler raised, or returned a transition its declaration or the snapshot does not
  allow) stops the agent in its state; CONT runs it again, TERM or KILL ends it.

**Promises.** Every item of `emit` and `spawn` is a promise owned by the agent, with an id issued at
commit: `<agent>/<step>.<n>` (the n-th item of that step's action). A child agent's id is its spawn
promise's id (`run-7/0.2`, its own promises `run-7/0.2/1.1`). A promise has three independent axes:

| Axis | Values | Changed by |
|---|---|---|
| resolution | `pending`, `ok` (value), `fail` (error), `unknown`, `cancelled` | the engine, once, final |
| joined | not joined, joined at step k | a `join` transition, once |
| membership | in its label, dropped | `emit`/`spawn` add, `drop` removes |

A child's resolution is its end: `ok(result)` after `finish`, `fail(error)` after `fail`,
`cancelled` after TERM or KILL; it stays pending while the child is faulted. `rs` is the agent's
event number at which the promise resolved; "earliest" means smallest `rs`, then smallest id.

**Labels** are engine-managed collections: `emit`/`spawn` file their promises under a label, and a
label accumulates across transitions until `drop` removes members (the agent still owns them).

**Selections** pick promises: `{label: null|label, kind: null|effect|child|timer, joined:
any|unjoined|joined, ids: null|[ids]}`. Without a label, the ids select across the agent's labels.
Every id named must be one of the agent's own promises, still in its label (in the named label,
with one): an unknown, foreign or dropped id refuses the transition (`invalid`), it never empties a
selection unseen.

**Joins** record which promises the agent took into its execution. A condition is rules combined
with one operator (`{comb: and|or, rules: [...]}`); "resolved" is any final resolution:

| Rule | Holds when (on the selection S) | The promises the join records |
|---|---|---|
| `{op: all, sel}` | every promise in S is resolved | all of S |
| `{op: any, sel}` | at least one promise in S is resolved | the resolved ones |
| `{op: first, sel}` | at least one promise in S is resolved ok | the ok one resolved earliest |
| `{op: quorum, n, sel}` | at least n promises in S are resolved ok | the n ok ones resolved earliest |

A join records only promises not joined before; a join whose condition does not hold on the
snapshot is refused (the step faults with `invalid`). A condition combines its rules with one
operator: `(A & B) | C` is not a condition; a body tests the parts with `joinable` and joins the
one that holds. The SDKs evaluate the same rules so that a
handler checks `joinable` first.

**Activation.** Every event that concerns an agent — it enters a state (start, a commit, CONT), one
of its promises resolves, a message arrives — gets the next number in the agent's event sequence
(`seq`). The engine runs an agent whose `seq` is above its `handled` number, on a **snapshot**
frozen at scheduling: the agent's labelled promises with resolution, value and joined flag, its
inbox, and `seq`. A commit or a pending report sets `handled` to the snapshot's `seq`; an event
that arrives meanwhile has a larger number, so the agent runs again (no lost wake), and an old
event never runs it again (no spinning). A retry after a lost worker gets the same snapshot.

**Messages.** `USR` signals with a message go to the agent's inbox (and are events). Reading is not
consuming: a transition consumes the messages it lists in `consume`; pending consumes nothing.

**Ending.** `finish` and `fail` wait for every promise the agent owns except its timers, which they
cancel; TERM cancels every owned promise; KILL ends the agent's whole subtree at once.

## 3. Definitions

Definitions are canonical JSON (RFC 8785, JCS): no whitespace, UTF-8, object keys sorted by
their UTF-16 code units, numbers as ECMAScript writes them (`2.0` → `2`, `1e-6` → `0.000001`,
`1e-7`, `1e+21`). The digest is `sha256:` + the hex SHA-256 of that form without its `digest`
field. The engine and all three SDKs produce the same bytes (`sdk/fixtures/canonical.json`,
`sdk/fixtures/definitions.json`).

### 3.1 Agent

```json
{"kind": "agent", "name": "research", "version": "1.0.0", "description": "",
 "workspace": "none" | "read" | "write", "input_schema": null,
 "imports": {"web":    {"effect": "search:web", "range": "^1"},
             "review": {"agent": "reviewer", "range": "^1"}},
 "start": "plan",
 "states": {"plan":   {"to": ["gather", "finish"], "uses": {"web": 8}},
            "gather": {"to": ["review"], "uses": {}},
            "review": {"to": ["finish", "fail"], "uses": {"review": 1}}}}
```

Names match `[A-Za-z0-9._:-]{1,128}`; `finish` and `fail` are reserved. Versions are SemVer;
ranges `^1.2`, `~1.2`, `>=1.2,<2`, `==1.0.0`, `*`.

### 3.2 Effect

```json
{"kind": "effect", "name": "math:add", "version": "1.0.0", "description": "",
 "input_schema": {}, "output_schema": null,
 "policy": "read_only" | "idempotent" | "deduplicated" | "non_repeatable",
 "reconcile": false, "timeout": 60, "workspace": "none" | "read" | "write"}
```

`timeout` is declared for operators and apps; in 0.0.5 nothing enforces it (the bound on a lost
worker is the invocation lease). `human:ask@1.0.0` is built in and served by the engine: input `{question, schema?, default?}`,
the answer comes from `POST /api/runs/{run}/answer`.

### 3.3 Publishing, serving, linking

- **Publish** (`POST /api/definitions`, or `publish` in a worker's hello) compiles a definition and
  stores it, immutable per `(kind, name, version)`; the same version with another digest is refused
  (409). `POST /api/compile` is the same dry run, answering `{ok, problems, digest, graph, analysis}`.
- **Serve**: a worker session lists what it serves by digest; a digest that differs from the
  published one is refused.
- **Link**: a run start resolves the closure of imports from the root agent to the highest
  published version in each range; the binding is fixed for the run. A definition nobody serves
  yet does not refuse the start: its tasks wait for a worker.

## 4. Worker protocol (`/v3`)

All bodies are JSON. Workers pull; no worker accepts connections. Requests that change state are
safe to repeat: a repeated poll (same `operation`, within the engine process and its last 8
polls) gets the same tasks; a repeated `complete`, `report` or `reconciled` gets the first answer.

| Route | Body → answer |
|---|---|
| `POST /v3/sessions` | `{protocol: ["3"], worker_id, language, sdk, publish?: [definitions], serves: [{kind, name, version, digest}], resume?: session}` → `{session, heartbeat, published, accepted, refused}` |
| `POST /v3/sessions/{s}/beat` | `{running: [{run, agent, ep, credential} \| {run, invocation, ep, credential}]}` → `{cancel: [...], drop: [...]}` |
| `POST /v3/sessions/{s}/poll` | `{operation, wait (≤ 60 s), max, kinds?: [step, invoke, reconcile]}` → `{tasks: [...]}` |
| `DELETE /v3/sessions/{s}` | close the session |
| `POST /v3/runs/{run}/complete` | `{agent, step, ep, credential, outcome}` → `{receipt, ids, reason}` |
| `POST /v3/runs/{run}/report` | `{invocation, ep, credential, outcome: ok\|fail, result?: {ref, sha256}, error?}` → `{recorded, status}` |
| `POST /v3/runs/{run}/progress` | `{invocation, credential, message, fraction?}` (renews the lease) |
| `POST /v3/runs/{run}/reconciled` | `{invocation, credential, answer: {applied: {outcome, result?}} \| {absent: true}}` |

A session that misses its beats ends; its leases expire and their tasks return to the queue.
Lease lengths are `ENTELIA_STEP_TTL` (60 s), `ENTELIA_INVOCATION_TTL` (300 s) and
`ENTELIA_BEAT_TTL` (30 s; the heartbeat is a third of it), set in the engine's environment. After
an engine restart, leases stay held for one beat period so that reconnecting workers keep them. An
unknown session answers 404 and the worker opens a new one (`resume` keeps the old id across an
engine restart). `beat` renews the leases it lists and moves them to the beating session; `cancel`
lists invocations the agent cancelled (stop if you can), `drop` the work the session no longer
holds (do not report it).

### 4.1 Step task

```json
{"kind": "step", "run": "run-7", "agent": "run-7", "ep": 1, "step": 1, "credential": "…",
 "definition": {"name": "research", "version": "1.0.0"}, "state": "gather",
 "input": {}, "data": {},
 "snapshot": {"seq": 4, "handled": 2,
              "events": [{"kind": "resolved", "promise": "run-7/0.1", "status": "ok", "seq": 3}],
              "labels": {"search": ["run-7/0.1", "run-7/0.2"]},
              "promises": {"run-7/0.1": {"id": "run-7/0.1", "kind": "effect", "owner": "run-7", "label": "search",
                                         "import": "web", "effect": "search:web", "child": null, "args": {"q": "…"},
                                         "status": "ok", "rs": 3, "joined": null,
                                         "created": {"step": 0, "state": "plan", "n": 1},
                                         "value": {"ref": "…", "sha256": "…", "read": {"method": "path", "path": "…"}},
                                         "error": null}},
              "messages": [{"id": "run-7#1", "body": "…"}]},
 "imports": {"web": {"kind": "effect", "effect": "search:web", "version": "1.2.0", "description": "…",
                     "input_schema": {}, "policy": "read_only"}},
 "workspace": "ws-run-7", "declaration": {"to": ["review"], "uses": {}}, "lease": 60}
```

`events` are the resolutions of the promises this run sees (its labels) since the agent's last
handled run (`handled`), in order. They are what woke it, with two exceptions: the agent's own
outcomes (a promise it cancelled, a refused spawn) appear without having woken it, and a
promise dropped from its label wakes it without appearing. With none, it entered its state, a
message arrived, or CONT. A value is
`{inline: v}` (small values, timers, child results) or `{ref, sha256, read}` (an
effect's result object with a read grant); the worker reads values before the handler runs (a
handler does no I/O). A pending promise has no value.

**Outcome** (`complete`):

```json
{"kind": "transition", "transition": {"to": "review", "ctx": {…}, "consume": ["run-7#1"],
  "action": {"kind": "go"}
          | {"kind": "emit", "label": "search", "items": [{"kind": "effect", "import": "web", "args": {}},
                                                          {"kind": "timer", "seconds": 30}]}
          | {"kind": "spawn", "label": "reviews", "children": [{"import": "review", "input": {}}]}
          | {"kind": "join", "cond": {"comb": "and", "rules": [{"op": "all", "sel": {…}}]}}
          | {"kind": "cancel", "sel": {…}} | {"kind": "signal", "sel": {…}, "sig": "STOP|CONT|TERM|KILL"}
          | {"kind": "drop", "sel": {…}} | {"kind": "finish", "result": …} | {"kind": "fail", "error": …}}}
{"kind": "pending"}
{"kind": "fault", "message": "…"}
```

**Receipt**: `committed` (with the ids of the promises the commit issued), `pending`, `faulted`,
`invalid` (refused against the declaration or the snapshot, or above the inline limit of 64 KiB
for the context, an argument, a child's input or a result, with `reason`; the agent is faulted),
or `rejected` (stale: another epoch holds the step). The engine checks the transition: the target
is in `to`; one action; each item's import is in `uses` within its maximum; a join's condition
holds on the snapshot; selections name the agent's own promises; messages consumed were in the
snapshot.

### 4.2 Invoke task

```json
{"kind": "invoke", "run": "run-7", "invocation": "run-7/0.1", "ep": 1, "effect": "search:web",
 "version": "1.2.0", "key": "run-7/0.1", "args": {"q": "…"}, "credential": "…",
 "result": {"ref": "results/run-7/run-7_0_1/1.json", "grant": {"method": "path", "path": "…"}},
 "workspace": {"workspace": "ws-run-7", "method": "path", "path": "…", "access": "write"} | null,
 "lease": 300}
```

Handed out only after the commit that created the promise, with the committed arguments on every
epoch. The worker writes the result (canonical JSON) through the grant, one object per epoch, and
reports `{ref, sha256}`; a failure reports `error: {class, message, details}`. A report is accepted
only with the epoch's credential and its own object; an older epoch's report is answered
`{recorded: false, status: "stale"}`. The workspace grant carries the access the effect declares.

**The workspace chain.** Access is ordered `none < read < write`; a run's own workspace is
`write`. At run start the engine checks every import edge of the linked closure: an effect's need
is at most the access of the agent that imports it, and a child agent's access at most its
parent's. A start that would widen access is refused (409 `workspace`, naming the edge).

### 4.3 Reconcile task

For an `unknown` invocation of an effect that declares `reconcile: true`: `{kind: "reconcile",
run, invocation, ep, effect, version, key, args, credential, result: {ref, grant}}`. The provider
answers what became of the key: `applied` with that execution's outcome (and result), or `absent`
(it never ran, and the provider now refuses the key).

## 5. Journal and policies

Each effect promise has one journal record: `queued → running → done_ok | done_fail`, with
`retry`, `unknown`, `absent`, `decided` and the cancellation states (`cancel_req`, `cancelled`,
`after_cancel`) on the way, an epoch per attempt, the source of its outcome (`src`: `report` or
`reconcile`) and an operator's decision (`dec`: `ok` or `fail`, with `st: decided`). When a worker is lost (its lease expires):

| Policy | Lost while running |
|---|---|
| `read_only`, `idempotent`, `deduplicated` | retried under a new epoch with the same key and arguments |
| `non_repeatable` | `unknown`: never re-sent; reconciled by the provider, or decided by an operator |

**Observe or block** (`observe_unknown` at run start; default `true`, observe). *Observe*: the
promise of a lost non-repeatable invocation resolves `unknown` at once and the agent decides what
to do; a later reconcile answer or operator decision changes only the journal. *Block*
(`observe_unknown: false`): the promise stays pending until the provider reconciles it (the
agent then sees that execution's outcome) or an operator decides it (`POST
/api/runs/{run}/decide`; the agent sees the decided outcome). A decision is recorded as a
decision, never as a fact: a later real report is still journaled.

## 6. Workspaces and objects

A run has a workspace (`ws-<run>` unless the start names one). An effect gets a grant to it with
the access it declares; agents never get grants. Objects are create-only:

| Area | Path |
|---|---|
| Working files | `workspaces/<id>/files/…` (mutable, never rolled back) |
| Effect results | `objects/results/<run>/<invocation>/<epoch>.json` |

A grant names its method (`path`, `s3-presigned`, `s3-credentials`) and expires; an unsupported
method is an explicit error, never a fallback.

## 7. Management API (`/api`, `api_version: "2"`)

Lists answer `{items, next}` (`?cursor=`); errors answer `{"error": {"code", "message", "details"}}`.

| Route | Purpose |
|---|---|
| `GET /api/health`, `GET /api/capabilities` | liveness; versions, protocol `["3"]`, store, workspace provider, feature flags |
| `POST /api/definitions`, `POST /api/compile` | publish `{definitions: [...]}` (or one); dry-run compile |
| `GET /api/agents`, `GET /api/effects`, `GET /api/definitions/{kind}/{name}/{version}` | definitions with digest, lifecycle, who serves them; one definition with its compiled graph and analysis |
| `POST /api/runs`, `GET /api/runs?status=&agent=` | start `{agent, version?, input, run?, workspace?, observe_unknown?}` (idempotent by run id); list |
| `GET /api/runs/{run}` | the run and its agents: life, state, step, data, input, result, `pending`, `seq`/`handled`, labels, open promises, children, inbox size |
| `GET /api/runs/{run}/promises?agent=&label=` | promises with origin, resolution, joined, value reference, journal record |
| `GET /api/runs/{run}/steps?cursor=` | the run's events (the timeline) |
| `POST /api/runs/{run}/signals` | `{agent?, signal: STOP\|CONT\|TERM\|KILL\|USR, message?, operation?}` |
| `POST /api/runs/{run}/decide` | `{invocation, outcome: ok\|fail, value?, operation?}` for an `unknown` invocation |
| `POST /api/runs/{run}/answer` | `{invocation, answer, operation?}` for an open `human:ask` task |
| `GET /api/invocations?run=&status=`, `GET /api/tasks` | journal records across runs; open tasks for people |
| `GET /api/workers` | sessions: what they serve, last beat |
| `GET /api/events?since=&run=&wait=` | the event stream: server-sent events (`Accept: text/event-stream`, `Last-Event-ID`) or long-poll JSON; `since=latest` starts at the newest event (`{items: [], next: <head>}` without waiting), so a client loads its pages, then follows from there |
| `GET /api/objects?ref=` | an object's content, for operators |
| `POST /api/runtime`, `GET /api/runtime/processes…`, `POST /api/runtime/processes/{name}/{start\|stop\|restart}` | a runtime manager attaches (every 10 s; lapses after 30 s); its process API through the engine |

Run statuses: `running`, `stopped`, `attention` (a faulted agent, an `unknown` invocation or an open
task), and the ends `done` (the root finished), `failed` (it failed), `ended` (terminated or
killed).

Events (`GET /api/events`; each `{seq, kind, run, at, time, detail}`, `seq` global and increasing):

| Kind | Detail | When |
|---|---|---|
| `run.started`, `run.ended` | `agent` / `status` | a run starts; its root ends |
| `step.committed` | `agent, step, from, to, life, action, ids` | a transition committed (`ids`: the promises it issued) |
| `step.pending` | `agent, step` | a run reported pending |
| `step.fault`, `step.invalid` | `agent, step, reason` | the handler faulted; the engine refused its transition |
| `agent.activated`, `agent.changed`, `agent.ended` | `agent`, … | an agent becomes runnable; its life changes (STOP, CONT, TERM); it ends (a child's end settles its spawn promise) |
| `lease.step`, `lease.invoke`, `lease.reconcile` | `agent` or `invocation`, `session` | a task was handed to a worker session |
| `invocation.reported`, `.progress`, `.lost`, `.reconciled`, `.decided` | `invocation`, … | an effect's outcome, progress, lost worker, provider answer, operator decision |
| `promise.settled` | `promise, status, kind: timer` | a timer fired (effects settle with `invocation.*`, children with `agent.ended`) |
| `task.opened`, `task.answered` | `invocation` | a `human:ask` task opened; answered |
| `signal.received`, `run.lease_lost` | … | a signal arrived; a lease expired |
| `definition.published` | `id` | a definition was published |

## 8. Identity and trust

With a token configured, every route but `/`, `/api/health` and `/api/capabilities` needs
`Authorization: Bearer <token>`; each step and each
invocation epoch also carries its own credential, valid for that epoch's routes only. Workers are
trusted processes: grant scopes are enforced by the SDK and by how storage is exposed; isolation
from hostile code comes from the deployment.

## 9. Conformance

- `core/engine/tests/exec_conformance.rs` and `core/kernel/tests/exec_conformance.rs`: the engine
  logic and the kernel against the TLA+ models, state by state.
- `core/bin/tests/service.rs`: the service (in process, without HTTP): the commit flow, invalid
  transitions, lost workers per policy, restarts, timers, messages, children, stale reports,
  credentials and result objects.
- `tests/test_api_http.py`: the HTTP layer with raw requests: the token, the error shape, poll
  replay, the event stream (long poll and server-sent events with `Last-Event-ID`).
- The SDK suites (`sdk/python/tests`, `sdk/typescript/test`, `sdk/rust/tests`) run the model
  through each SDK against the engine binary; `examples/tests` run the demos end to end.
