# The entelia execution protocol

Status: **draft 1** (phase 0 of the plan). This document is the contract between an entelia
engine and the processes that run agent code. It is written so that a second engine (Rust) and
SDKs in other languages can be built and checked against it; the current Python engine is its
reference implementation. Where this document and the code disagree, the disagreement is a bug
in one of them and is settled here first.

The keywords MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119.

## 1. Roles

| Role | Is | Holds |
|---|---|---|
| **engine** | the one authority on execution | the store, the registry, the kernel's rules, leases, the effect journal, the workspace service, the API |
| **worker** | a process running agent code through an SDK | the code of agent types; nothing durable |
| **client** | an application, a person's console, the CLI | nothing durable; it asks the engine to start, signal, answer, read |
| **tool server** | an MCP server (or another effect target) | its own state, outside entelia |

**The rule of the protocol: the agent decides *what* to do; the engine decides *whether and how
that is applied safely*.** An SDK MUST NOT implement transition rules, replay decisions, lease
handling or effect policy; it only expresses agent code and speaks this protocol.

| The agent (through its SDK) | The engine |
|---|---|
| requests the next state | validates and applies the transition |
| requests a child spawn | creates and persists the child |
| requests a join or a wait | keeps the waiting conditions and wakes the agent |
| requests the end (done, fault) | settles the final status |
| states an effect intent | authorizes it, answers it from the journal, or refuses it |
| reports an effect's outcome | journals it, or records the outcome as unknown |

### Three primitives

entelia has three primitives, and the protocol adds no others:

| Primitive | Is | Guarantee |
|---|---|---|
| **Execution** | agents, their states, leases, signals, spawns, joins, answers | durable: committed steps are final, transactions are ACID |
| **Workspace** | the shared working environment of a tree: files that agents, tools and sandboxes use directly | native file-system semantics; published artifacts are committed with their step (section 9) |
| **Effect** | every interaction with the world outside the engine: tools, MCP servers, models, shells, APIs | journaled, repeated only by policy |

Shells, browsers and sandboxes are not primitives: they are effect providers. A shell provider
creates, keeps and ends its sandboxes; the engine sees only the effect calls and their outcomes.

## 2. What entelia guarantees

These hold on every engine, every store and every SDK; the conformance suite (section 15) tests
each one.

1. **One owner per step.** At any time at most one lease epoch may commit an agent's step; a
   commit under an older epoch is refused (fencing).
2. **A committed step is final.** It is never run again; its transition, data, published
   artifacts and events become visible together or not at all.
3. **At-least-once states.** A state whose step did not commit runs again, with the same input,
   data and wake reason.
4. **Effects follow their policy.** A repeated state repeats an effect only where the policy
   says a repeat is safe (section 8.2); a recorded outcome is answered from the journal instead
   of being requested again.
5. **Unknown is never guessed.** An effect whose outcome cannot be established is recorded as
   `indeterminate`, blocks its agent, and is repeated only when the provider reconciles it or an
   operator decides.
6. **Control operations are durable.** Spawn, wait, join, signal and answer are applied once,
   in order per agent, whatever the retries of the requests that carry them.
7. **Runs keep their versions.** An agent runs the agent type version and effect bindings it
   started with until it ends.

The protocol does **not** guarantee exactly-once side effects in the outside world: only
`deduplicated` effects with a key, against a service that honours the key, are applied once.

## 3. Data model

| Value | Rule |
|---|---|
| everything on the wire and in the store | JSON (RFC 8259). Engines MUST refuse anything else; there is no language-specific serialization |
| integers | within ±(2^53 − 1); larger numbers travel as strings |
| times | RFC 3339 strings in UTC (`2026-11-29T09:07:16Z`); durations as seconds (number) |
| binary data | never inline: written to the workspace and referred to by path or object reference |
| agent input, output, artifacts | described by JSON Schema (draft 2020-12) in the agent type's registration |
| schema evolution | a schema changes only with a new agent type version; a run keeps the schema of its version |

## 4. Identifiers

Every request that changes something carries identifiers that make a repeat of it harmless.

| Identifier | Assigned by | Unique within | Meaning |
|---|---|---|---|
| `root_id` | client (or engine) | the engine | a run: a root agent and its tree |
| `agent_id` | engine (`<parent>/<name>`) | the engine | one agent instance |
| `step` | engine | the agent | the logical step number; increases by one per commit |
| `attempt` | engine | the step | one try of a step; a step may take several attempts |
| `lease_epoch` | engine | the agent | the ownership generation; increases on every new lease |
| `session_id` | engine | the engine | one worker connection (hello to close or expiry) |
| `worker_id` | worker | the engine | a stable name of a worker process across reconnects |
| `operation_id` | the requester | the requester's session | makes a changing request idempotent (section 11) |
| `effect_key` | engine (`effect_key(...)`) or agent (named key) | the agent | the identity of one effect call across attempts |

`step` and `attempt` are different on purpose: one logical step can be executed by several
attempts after crashes, and the journal and diagnostics are kept per attempt.

## 5. Sessions

A worker opens a session before it receives work.

```
hello   → {worker_id, language, sdk, sdk_version, protocol: ["1"], serves: [{type, version, digest}]}
        ← {session_id, protocol: "1", heartbeat: seconds, refused: [{type, version, why}]}
beat    → {session_id}                     ← {ok, leases: [{agent_id, lease_epoch}]}
close   → {session_id}                     ← {ok}
```

- The engine and the worker agree on one protocol version; with none in common the hello is
  refused and says which versions the engine speaks.
- **Capability is not permission.** `serves` is what the worker says it can run (capability
  *C*). What it may run is granted by an operator to its token (permission *P*). Each served type
  must match a registered agent type version and digest (compatibility *V*). The engine hands a
  session only tasks of types in **C ∩ P ∩ V**; the rest are listed in `refused`.
- A session that misses its heartbeats past `heartbeat × 3` expires. Its leases are not revoked
  early: they expire by their own time, after which another session may take the steps. A
  reconnecting worker opens a new session; the old session's leases remain the old session's
  until they expire or are given up.

Trust boundary: a worker is trusted to call outside systems only through its SDK; the engine
cannot prevent a worker from bypassing it. Workers are authenticated by token, scoped to the
agent types they may run; untrusted agent code belongs in a sandbox.

## 6. Tasks

```
poll    → {session_id, operation_id, wait: seconds}
        ← {task} | {none}
```

A task is one leased step:

```
{agent_id, root_id, type, version, state, step, attempt, lease_epoch, lease_expires,
 input, data, wake, workspace: {id, mode, areas}, bindings: {effect name: binding}}
```

- `wake` says why the state runs: the first run, an answer, joined children's results, faults to
  decide, a signal, a timer.
- The lease lasts until `lease_expires`; the worker extends it with `beat` (leases are listed
  there) or loses it.
- **Lost task response.** A poll repeated with the same `operation_id` returns the same task while
  the lease is the session's and valid; once the lease has expired the task may have gone to
  another session, and the repeat returns `none`.

## 7. Outcome

```
commit  → {session_id, operation_id, agent_id, step, attempt, lease_epoch,
           request: {next: state} | {spawn: {name: {type, input}}, then} | {wait: {...}, then}
                    | {done} | {fault: {error}},
           data, publish: [{artifact_type, object}], notes}
        ← {committed: {step}} | {fenced} | {invalid: why}
```

- The engine validates the request against the agent type (declared states, spawns, writes) and
  the kernel's rules, then commits it under the lease in one transaction.
- `fenced`: the lease epoch is no longer current; nothing was applied. The worker MUST stop the
  attempt and drop its results.
- `invalid`: the request breaks a rule; the step is recorded as a fault of the agent (its parent
  decides, as for any fault).
- **Lost commit response.** A commit repeated with the same `operation_id` returns the recorded
  result (`committed` with the step it made), never a second commit. Engines keep the outcome of
  each operation id at least until the agent's next step commits.
- Published artifacts are written by the worker to the attempt's staging area first; the commit
  makes them visible (create-only objects; a commit that loses never shows them).

## 8. Effects

### 8.1 The exchange

```
intent  → {session_id, operation_id, agent_id, step, attempt, lease_epoch,
           effect: name, arguments, key?}
        ← {execute: {effect_key, call_id, deadline}}
          | {recorded: {outcome, result | error}}       (a replay: do not call)
          | {refused: {class, why}}
          | {blocked: {why}}                            (indeterminate: the agent stops)
report  → {session_id, operation_id, call_id, outcome: completed | failed | unknown,
           result? , error?}
        ← {journaled}
```

- The engine decides from the effect's policy, the binding pinned for the agent and the journal
  entry for `effect_key`. The worker calls the tool only after `execute`.
- **Lost intent response.** The same `operation_id` returns the same decision; a second intent for
  the same `effect_key` and attempt while a call is `started` returns that call again, never a
  second authorization.
- **Lost report.** A report repeated with the same `call_id` and the same outcome is accepted
  once; a different outcome for a journaled call is refused.
- **The worker dies after the tool acted and before the report.** The engine cannot know whether
  the outside system changed. The call stays `started`; when the lease expires the engine resolves
  it as in 8.2 before any new attempt may call it again.

### 8.2 The journal

```
          intent                     report: completed        operator: completed
 (none) ─────────► started ──────────────────────────► completed ◄──────────────┐
                     │  report: failed (provably not applied)                  │
                     ├──────────────────────────────► failed                   │
                     │  report: unknown, or the attempt ended while started    │
                     └──────────────────────────────► indeterminate ───────────┤
                                                        │ reconcile (provider)  │
                                                        │ or operator: failed / replay
```

| Policy | A new attempt finds the call `started` or `indeterminate` | Finds `completed` | Finds `failed` |
|---|---|---|---|
| `read_only` | execute again | answer `recorded` | execute again (within `max_attempts`) |
| `idempotent` | execute again | answer `recorded` | execute again (within `max_attempts`) |
| `deduplicated` | execute again **with the same key** | answer `recorded` | execute again with the same key |
| `non_repeatable` | **blocked**: `indeterminate`, cleared only by the provider's reconciliation or an operator | answer `recorded` | refused unless an operator allows a replay |

- `indeterminate` blocks the agent (its view says so), survives restarts, and is never replayed
  without reconciliation or an operator's decision (`resolve key completed | failed | replay`).
- A provider that can find out what happened (capability `reconcile`) is asked first; its answer
  (`completed`, `failed`, `absent`, `running`) settles the entry.

## 9. Workspaces

A workspace is the shared working environment of a tree. Agents, tool servers and sandboxes use
it directly, with their own language's file functions; data moves between them as files, and
calls carry references, not contents.

### 9.1 Logical identity

The protocol never carries a physical path. A file is named by a workspace id and a relative,
clean path (no `..`, `/` separated):

```json
{"workspace_id": "survey-7", "path": "shared/sites/north.json"}
```

Each party maps the id to its own mount: a Python worker at `/mnt/workspaces/survey-7`, a
sandbox at `/workspace`, a tool server at `/data/survey-7`, a Windows worker at
`D:\workspaces\survey-7`. Tasks carry `workspace: {id, mode, areas}`; effect arguments refer to
files by `{workspace_id, path}`.

### 9.2 Two zones

| Zone | Paths | Semantics |
|---|---|---|
| **working tree** | `shared/` (the tree), `home/<agent>/private/` | native file-system semantics, no transactions: a change stays even if the step that made it does not commit; concurrent writers are the application's concern (locks, permissions, separate folders) |
| **objects** | `home/<agent>/staging/<step>/<attempt>/`, `home/<agent>/objects/` | published artifacts: written to the attempt's staging, made create-only and content-addressed, visible only through the step's commit. An artifact and its step appear together or not at all |

Fencing stops a stale attempt from committing; it does not stop a stale worker writing to the
working tree. That is the price of a non-transactional working tree, and it is stated as a limit,
not hidden.

### 9.3 Access

Access is decided by what is mounted, not by an engine proxy on every read and write. For an
agent the engine grants a scope; the provider mounts accordingly:

| Area | Mounted at (convention) | Mode |
|---|---|---|
| `shared/` | `/workspace` | the agent's grant: read-write, or read-only for an attached run |
| the agent's own `private/` | `/home/agent` | read-write |
| other agents' private and staging, the runtime's own folders | never mounted | none |

A party that cannot mount the workspace uses the engine's file API instead (the same paths and
rules, slower); the console uses it to show files.

### 9.4 Workspace providers

A workspace provider creates workspaces, identifies them, attaches or mounts them for the parties
that need them, checks that a party can reach them, and ends them. It does not mediate every file
operation, make file changes transactional, roll them back, or manage the processes inside a
sandbox.

| Deployment | Working tree | Objects |
|---|---|---|
| one machine | a local folder | the same folder (create-only files) |
| Compose | a shared volume mounted by workers, tool servers and sandboxes | the volume, or S3 |
| Kubernetes | a ReadWriteMany volume (a CSI driver) mounted by the same pods | the volume, or S3 |
| object storage only | not native (S3 is not POSIX): an S3-backed file system mount, or the engine's file API | S3 with conditional writes |

### 9.5 Tools and the workspace

An MCP server or other effect provider that reads or writes files declares it at registration:

```yaml
mcp:
  geo:
    url: http://geo-mcp:8080/mcp
    version: 1.0.0
    workspace: {required: true, access: read-write}
  search:
    url: http://search-mcp:8080/mcp
    version: 1.0.0
    workspace: {required: false}
```

A call to such a tool carries the calling agent's `workspace_id` (and, over HTTP, a header the
provider reads); the provider maps it to its own mount. The check of section 13 verifies that a
tool declaring `required: true` can actually reach the workspaces of its callers (a probe file
written by the engine and read back by the tool).

### 9.6 What survives what

| Failure | Handled by |
|---|---|
| a worker dies | the engine: the step runs again; files it wrote stay |
| the engine restarts | the store: everything committed survives |
| a shell call's outcome is lost | the effect policy (section 8.2) |
| a sandbox ends | its provider; the workspace stays and is mounted into a new sandbox. Processes, memory and shell state inside a sandbox are not recovered |
| a step fails after changing files | the files keep the changes; only published artifacts are tied to the commit |
| the workspace storage fails | the storage's own recovery |
| several tools change one file at once | file-system semantics and the application |

## 10. Client operations

Clients use the same API, each changing request with an `operation_id`:

| Operation | Effect |
|---|---|
| `spawn {type, input, root_id?, version?}` | a new run, pinned to the agent type version (the newest active one by default) |
| `signal {agent_id, STOP \| CONT \| TERM \| KILL \| USR, message?}` | applied in order per agent, once |
| `answer {question_id, value}` | validated against the question's schema; applied once |
| `resolve {effect_key, completed \| failed \| replay, result?}` | an operator settles an indeterminate call |
| reads | runs, trees, records, history, events (resumable by sequence), artifacts, files, questions |

## 11. Failure contract

| Situation | Guarantee |
|---|---|
| a task response is lost | the same `operation_id` returns the same task while the lease is valid; afterwards the step is someone else's |
| an intent response is lost | the same decision is returned; one `started` call per key and attempt |
| a report is lost | the report is accepted once on repeat; the call stays `started` until then |
| a commit response is lost | the recorded result is returned; never a second commit |
| a worker reconnects | a new session; old leases run out on their own time; the old session can no longer commit (fenced) |
| a lease expires mid-attempt | the attempt's later requests are `fenced`; its staged artifacts are discarded; its `started` calls are resolved by policy before the step is leased again |
| the engine restarts | everything committed survives; sessions reconnect; leases expire and are taken again |
| two engines share a store | fencing is checked in the commit's own transaction (one epoch wins) |
| a stale worker writes files after losing its lease | its writes to the working tree stay (no transactions there); its staged artifacts are never published |

Every changing request carries an `operation_id`; the engine keeps each operation's result long
enough for its repeats (at least until the agent's next commit, and at least the session's
heartbeat window).

## 12. The registry

| Record | Fields |
|---|---|
| agent type | name, version (SemVer), digest (of code and declaration), language, input and output schema, states, spawns, reads, writes, effects used, lifecycle |
| MCP server | name, version, transport and URL, tools (name, schema, hints, the policy set by configuration), digest of the tool list, workspace contract (`required`, `access`), health, lifecycle |
| worker | worker_id, sessions, language, SDK and protocol versions, types served, permission grants |

Lifecycle of agent type versions and MCP server versions:

| State | New runs | Existing runs |
|---|---|---|
| `active` | allowed | allowed |
| `deprecated` | allowed, with a warning in checks | allowed |
| `draining` | refused | allowed |
| `retired` | refused | none may continue (the record stays as a tombstone) |

A version that any run references is never deleted; retiring it keeps a tombstone so that the
record of what ran stays readable. A changed digest under the same version is refused at
registration.

## 13. Manifest and check

An application states what it needs; the engine checks it.

```yaml
# entelia-app.yaml
protocol: "1"
agents:
  analysis:battlefield: ">=1.2,<2"
mcp:
  geo: ">=0.4"
```

`check` reports per entry: `missing`, `version` (outside the range), `contract` (incompatible
schema change, or digest change without a version), `unreachable` (an MCP server does not answer
or its tool list changed), `unrunnable` (no live session serves the type in C ∩ P ∩ V), `lifecycle`
(deprecated, draining or retired), `workspace` (a tool that requires the workspace cannot reach it).

## 14. Embedded use

Embedded use runs the same protocol in one process: the Python engine and the Python SDK talk
over an in-memory transport, so there is one execution path. With the Rust engine, embedded use
starts a local engine process and connects to it (localhost or a Unix socket / named pipe); a
native binding (PyO3) is a later option, never a requirement.

## 15. Conformance and migration

**Conformance suite** (`tests/conformance/`): language-neutral cases (JSON in, JSON out) for each
guarantee of section 2 and each row of section 11, run against an engine through the protocol.
An SDK suite checks that an SDK follows the exchange and decides nothing itself. A second engine
is also checked by **differential runs**: the same scripted inputs on both engines must give the
same records, events and journal.

The kernel's rules are pure functions of a record and a command (`apply_transition`,
`apply_signal`, `apply_answer`, `resolve_wait` in the Python kernel); the Rust kernel keeps that
shape (`decide(state, command, context) -> decision`, no store, network or clock inside) and the
engine applies decisions with conditional updates in one transaction.

**Migration from the Python engine to the Rust engine.**

| What | Policy |
|---|---|
| store data | the Rust engine reads the store format the Python engine writes (format 3 and its successors); a format change comes with `entelia store migrate`, which backs the store up first |
| runs in progress | continue: a run's records, leases and journal are engine-independent. Recommended operation: drain workers, stop the old engine, start the new one on the same store, reconnect workers |
| both engines on one store | not supported; one engine kind per store at a time |
| SDK | unchanged: the SDK speaks the protocol, not an engine |

## 16. Open points (to settle in phase 1)

- The exact HTTP paths and the OpenAPI document (`docs/protocol.openapi.yaml`).
- Batching several effect intents of one state in one request.
- How long operation results are kept on a busy engine (a size bound).
- The header and argument names that carry `workspace_id` to tool servers.
- Workspace lifecycle operations (create, attach, end, retain) in the API.
