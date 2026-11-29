# The entelia execution protocol

Status: **draft 2** (phase 0 of the plan). This document is the contract between an entelia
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
Identity and access (section 10) are not a fourth primitive: they are the engine's rules over the
three.

## 2. What entelia guarantees

**The guarantee is the agent's state, and only that.** entelia makes an agent's execution
durable: its states, transitions, data, children, waits and published artifacts. What a tool does
in the outside world is the tool's: the engine controls *whether and how often it asks*, never
what happens on the other side. Most tool servers (plain MCP servers among them) are not safe to
retry or recover; entelia does not make them so, it only refuses to pretend they are.

These hold on every engine, every store and every SDK; the conformance suite (section 16) tests
each one.

Guaranteed, about the agent:

1. **One owner per step.** At any time at most one lease epoch may commit an agent's step; a
   commit under an older epoch is refused (fencing).
2. **A committed step is final.** It is never run again; its transition, data, published
   artifacts and events become visible together or not at all.
3. **At-least-once states.** A state whose step did not commit runs again, with the same input,
   data and wake reason. Agent code must therefore treat a state as something that may run more
   than once.
4. **Control operations are durable.** Spawn, wait, join, signal and answer are applied once,
   in order per agent, whatever the retries of the requests that carry them.
5. **Runs keep their versions.** An agent runs the agent type version and effect bindings it
   started with until it ends.

Guaranteed, about how the engine asks tools (not about what they do):

6. **A call is repeated only where its policy declares it safe** (section 8.2): a `read_only` or
   `idempotent` call may be sent again, a `deduplicated` one only with the same key, a
   `non_repeatable` one never from a state that may run again. The policy is a declaration by the
   operator or the tool; the engine enforces it, it cannot verify it.
7. **Unknown is never guessed.** A call whose outcome cannot be established is recorded as
   `indeterminate`, blocks its agent, and is sent again only when the tool reconciles it
   (section 8.3) or an operator decides.

Not guaranteed:

- **Exactly-once effects in the outside world.** A call is applied once only when it is
  `deduplicated` with a key *and* the tool really applies each key once. A plain MCP server makes
  no such promise, so by default its tools are `non_repeatable` (refused from states that may run
  again) until the operator, who knows the server, sets a policy.
- **Undoing effects.** A step that does not commit does not roll back what its calls did: files a
  sandbox wrote into the working tree, messages a tool sent, money it moved. Only the agent's own
  state and its staged artifacts are discarded.
- **The behaviour of a tool on retries, timeouts or crashes** beyond what it declares (section
  8.3).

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
| `operation_id` | the requester | the requester's session | makes a changing request idempotent (section 12) |
| `effect_key` | engine (`effect_key(...)`) or agent (named key) | the agent | the identity of one effect call across attempts |

`step` and `attempt` are different on purpose: one logical step can be executed by several
attempts after crashes, and the journal and diagnostics are kept per attempt.

## 5. Sessions

A worker opens a session before it receives work.

```
hello   → {worker_id, language, sdk, sdk_version, protocol: ["1"], serves: [{type, version, digest}],
           workspaces: {mounted: [workspace_id or "*granted"], file_api: true | false}}
        ← {session_id, protocol: "1", heartbeat: seconds, refused: [{type, version, why}]}
beat    → {session_id}                     ← {ok, leases: [{agent_id, lease_epoch}]}
close   → {session_id}                     ← {ok}
```

- The engine and the worker agree on one protocol version; with none in common the hello is
  refused and says which versions the engine speaks.
- **Capability is not permission.** `serves` is what the worker says it can run (capability
  *C*). What it may run is granted by an operator to its token (permission *P*). Each served type
  must match a registered agent type version and digest (compatibility *V*), and the worker must
  reach the task's workspaces (*W*). The engine hands a session only tasks in **C ∩ P ∩ V ∩ W**
  (section 10.3); types outside C ∩ P ∩ V are listed in `refused`.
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
 input, data, wake, workspace: {id, mode, areas}, bindings: {effect name: binding},
 credential, workspace_grants, allowed_effects}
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

### 8.3 Tool servers: plain MCP and the entelia profile

The engine's guarantees for a call (section 8.2) need more from a tool server than MCP
gives. A **plain MCP server** is usable, under the strictest rules; a server that follows the
**entelia profile** (MCP plus the `_meta` keys and the method below) earns the rest.

| What the engine needs | Plain MCP | The entelia profile |
|---|---|---|
| a policy it can rely on | annotations are hints: honoured only from a `trusted` server; otherwise `non_repeatable` (refused) until the operator sets one | the tool's `_meta` `io.entelia/policy` (`read_only`, `idempotent`, `deduplicated`, `non_repeatable`), still overridable by the operator |
| one application per call | none: a `deduplicated` policy is refused | every attempt carries `_meta` `io.entelia/idempotencyKey` (the same on retries and reruns); the tool declares `io.entelia/deduplicates: true` and applies a key once, answering the first result again |
| what became of a call whose outcome is unknown | nothing to ask: the step blocks until an operator resolves it | `entelia/reconcile` `{key}` → `{status: completed, result} \| {status: failed, error} \| {status: absent} \| {status: running}`; the engine settles the journal from it |
| the run's files | none | the call's `_meta` `io.entelia/workspace` (`{id, mode, mounts}`): the workspace id and the mount plan the engine granted (shared with its mode, the agent's private folder, the step's staging); the server reaches nothing else |
| a stable contract | the tool list, read at registration | the server's version and a digest of its tool list; the same version with another list is refused (409) |
| cost | none | the result's `_meta` `io.entelia/usage` (`{unit: amount}`), counted against the run's budget |
| cancellation | the request is abandoned | `notifications/cancelled` for the request; a server that cannot stop work it started says `running` to reconcile until it ended |

**Workspace-bound effects** (a sandbox running commands, a filesystem tool) are where this
matters most: they act on the files the engine guards. Such a server:

- runs a call only inside the mount plan of that call (`io.entelia/workspace`), never on a
  workspace it was not granted, and never on another agent's private folder;
- keeps **receipts** of its own, outside every workspace and every sandbox: the key, the request
  digest, its own execution id and state, written before the work is submitted, so a retry, a
  rerun or a second engine process never starts the same call twice, and `entelia/reconcile`
  answers from them (the `effect-opensandbox` provider does this today, in process);
- makes writes that must commit with the step go through the step's staging folder or the
  engine's artifacts; files written straight into `shared/` are the working tree (section 9.2),
  visible at once and not rolled back with a step;
- declares `workspace: {required: true, access: read-only | read-write}` at registration, which
  `check` probes (section 14).

The engine treats every server by the profile it shows: a plain MCP server is never assumed to
deduplicate, reconcile or stay inside a workspace. Even the profile is the server's promise, not
the engine's: the engine asks according to it, and the guarantee of section 2 stays with the
agent's state.

## 9. Workspaces

A workspace is a persistent, selectively shareable working environment. By default a root run
gets a new workspace that its whole tree shares; a workspace may also outlive its run and be
shared with other runs by an explicit grant (section 10). Agents, tool servers and sandboxes use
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
| the attempt's own staging (`staging/<step>/<attempt>/`) | through the SDK | write, for that attempt only |
| published objects | through the SDK | read-only: no agent changes a published object |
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
  files:
    url: http://files-mcp:8080/mcp
    version: 1.0.0
    workspace: {required: true, access: read-write}
  search:
    url: http://search-mcp:8080/mcp
    version: 1.0.0
    workspace: {required: false}
```

A call to such a tool carries the calling agent's `workspace_id` (and, over HTTP, a header the
provider reads); the provider maps it to its own mount. The check of section 14 verifies that a
tool declaring `required: true` can actually reach the workspaces of its callers (a probe file
written by the engine and read back by the tool). The probe shows reachability, not isolation:
whether the tool can reach workspaces it should not is a matter of its mounts (section 10.4).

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

## 10. Identity and access

The engine decides who may do what; the execution environment and the providers enforce it. This
is a minimal contract for one administrative trust domain, not an identity platform.

### 10.1 Identities and credentials

| Identity | Credential | May |
|---|---|---|
| application (or person) | an operator-issued token, scoped `read` or `control` and to root prefixes | spawn, read, signal, answer, resolve, within its scope |
| worker | an operator-issued worker token, granted agent types and workspaces | open sessions, receive tasks in **C ∩ P ∩ V ∩ W**, renew its leases |
| agent execution | an **execution credential** the engine issues with each task, bound to the agent, the attempt and the lease epoch; it expires with the lease | report effects, commit, use the file API, within the task's grants |
| effect invocation | the invocation scope the engine passes with an authorized intent | the workspace areas that call needs, and nothing else |

Nobody creates credentials per run by hand: the engine issues the execution credential and the
invocation scope itself. Credentials are opaque tokens the engine issues and checks; an engine
MAY use signed tokens, the protocol does not require them. A credential is never placed in
records, events, artifacts or logs.

### 10.2 Grants and scope

A task carries the grants its credential allows:

```json
{"agent_id": "survey-7/site2", "root_id": "survey-7", "lease_epoch": 7,
 "workspace_grants": [{"workspace_id": "survey-7", "areas": ["shared", "private"],
                        "access": "read-write"}],
 "allowed_effects": ["survey.measure", "files.read_file"]}
```

- **Knowing a workspace id grants nothing.** Without a grant, access is refused (default deny).
- A root run is granted the workspace it creates. A child is granted at most what its parent
  holds; a spawn that asks for more is refused. Nobody expands their own grants.
- Sharing a workspace with another run is explicit: an operator or an application with `control`
  grants it (read-only by default, read-write only when granted so), and the grant is recorded in
  the event log of both runs.
- An agent may call only the effects its agent type declares and its binding pins.
- The agent cannot change its grants: the engine checks every request against the grants of the
  credential it carries, not against what the request says.

### 10.3 Eligible tasks

A session receives a task only when all four hold: the worker serves the type (**C**apability),
its token is granted the type (**P**ermission), the registered version and digest match
(**V**ersion), and the worker can reach every workspace the task needs (**W**orkspace). Each worker
declares the workspaces it has mounted (or that it uses the file API) at hello.

### 10.4 Enforcement by environment

A worker process is the unit of physical isolation: what it has mounted, its agents can reach,
whatever an SDK checks. Agent code calling ordinary file functions cannot be stopped by an SDK.

| Environment | Isolation |
|---|---|
| embedded, local worker | trusted code, one operating-system user: the SDK checks paths against the grants; this is not isolation and is documented as such |
| Docker | the worker's container bind-mounts only the workspaces it is granted |
| Kubernetes | the worker's pod mounts only the granted volume or sub-paths; no pod gets the parent volume or the right to mount arbitrary volumes |
| shell sandbox | the provider mounts only the invocation scope's areas; it builds the mounts from the scope, never from the agent's request |
| MCP server | a trusted server with limited mounts, or an entelia adapter that applies the invocation scope |
| file API | the engine checks the execution credential and its grants on every request |

Strong isolation between agents of different trust runs them in different workers, or inside a
sandboxing effect provider.

### 10.5 Out of scope for now

Role- or attribute-based access control, OAuth / OIDC / SSO, mutual TLS between services, workload
identity systems, external secret managers, a separate policy engine, hostile multi-tenant
isolation, network policy. The initial model assumes trusted workers, trusted providers and one
administrative domain; a malicious worker or host administrator is not defended against.

## 11. Client operations

Clients use the same API, each changing request with an `operation_id`:

| Operation | Effect |
|---|---|
| `spawn {type, input, root_id?, version?}` | a new run, pinned to the agent type version (the newest active one by default) |
| `signal {agent_id, STOP \| CONT \| TERM \| KILL \| USR, message?}` | applied in order per agent, once |
| `answer {question_id, value}` | validated against the question's schema; applied once |
| `resolve {effect_key, completed \| failed \| replay, result?}` | an operator settles an indeterminate call |
| reads | runs, trees, records, history, events (resumable by sequence), artifacts, files, questions |

## 12. Failure contract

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
| an execution credential is used after its lease ended | refused by the engine (effects, commits, the file API); native mounts are the worker's and are not revoked per task (section 10.4) |

Every changing request carries an `operation_id`; the engine keeps each operation's result long
enough for its repeats (at least until the agent's next commit, and at least the session's
heartbeat window).

## 13. The registry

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

`POST /v1/registry/agents/{type}/lifecycle` `{"state", "version"?}` (admin; CLI `entelia
lifecycle TYPE STATE`) sets it; the registry lists each type's `lifecycle`. A refused new run is a
400; a child spawn of a closed version faults the parent's step; a step of an instance pinned to a
retired version is not leased (setting it active again lets the run go on).

`POST /v1/mcp` `{"name", "url", "version"?, "trusted"?, "session_header"?, "policies"?,
"workspace"?}` (admin) registers an MCP server: the engine connects, lists its tools as
`<name>.<tool>` with the operator's policies (unset and untrusted: `non_repeatable`), and keeps the
registration in the store (opened again at start; an unreachable server is a warning). Agents bind
its tools like any other and the engine executes them, so a worker's call reaches the server
through the engine's policy and journal. An unreachable server is 502; a stated version the server
contradicts, or the same version with another tool list, is 409. `GET /v1/registry` lists the
servers under `mcp`. Both engines serve it; neither names the MCP provider: it is an effect
provider kind (`effect-mcp`) an installation offers, and an engine without it answers 501.

A version that any run references is never deleted; retiring it keeps a tombstone so that the
record of what ran stays readable. A changed digest under the same version is refused at
registration.

## 14. Manifest and check

An application states what it needs; the engine checks it.

```yaml
# entelia-app.yaml
protocol: "1"
agents:
  research:survey: ">=1.2,<2"
mcp:
  search: ">=0.4"
```

`POST /v1/check` with the manifest (CLI: `entelia check entelia-app.yaml --url URL`, exit 1 when
not ok). Version ranges: comma-separated clauses `>=`, `<=`, `>`, `<`, `==`, `!=`, a bare version,
`^1.2`, `~1.2`; empty or `*` is any; a pre-release sorts before its release. The report is
`{"ok", "entries": [{"kind", "name", "want", "version", "problems": [{"kind", "severity",
"detail"}]}]}`; `ok` is false when a problem has severity `error` (`deprecated` is a `warning`).

`check` reports per entry: `missing`, `version` (outside the range), `contract` (incompatible
schema change, or digest change without a version), `unreachable` (an MCP server does not answer
or its tool list changed), `unrunnable` (no live session serves the type in C ∩ P ∩ V), `lifecycle`
(deprecated, draining or retired), `workspace` (a tool that requires the workspace cannot reach it).

## 15. Embedded use

Embedded use runs the same protocol in one process: the Python engine and the Python SDK talk
over an in-memory transport, so there is one execution path. With the Rust engine, embedded use
starts a local engine process and connects to it (localhost or a Unix socket / named pipe); a
native binding (PyO3) is a later option, never a requirement.

## 16. Conformance and migration

**Conformance suite** (`tests/protocol/`): the same tests run against every engine through the
protocol, as processes (`engine_stack.Stack`, parametrized over `python` and `rust`; the Rust
engine is skipped when it is not built). Today they cover: a run in a worker; a worker that dies
mid-state and another that takes over; an engine killed and restarted under running workers; a
Python parent joining TypeScript children (one of which crashes); registry lifecycle and `check`;
a run that one engine starts and the other finishes on the same store and workspace folder
(both directions); and access with no SDK at all (`test_access.py`: an attempt route without its
credential or with another is 403, an ended attempt is 410, the worker's file requests keep the
workspace rules, a token guards every route but `/health`). Shared cases (`tests/protocol/cases/*.json`) are read by both
implementations' unit tests (version ranges). Still to add: workspace grants (a workspace
without a grant is refused, an explicitly shared one is reachable with its mode, a child cannot
widen its grants; the Rust engine does not take `attach` yet), an effect gets only its invocation
scope, an SDK suite (an SDK follows the exchange and decides
nothing itself), and differential runs (the same scripted inputs give the same records, events
and journal on both engines).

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

## 17. Open points

- The OpenAPI document is generated from the Python engine's route table
  (`entelia/server/openapi.py`, served at `/openapi.json`, `/v1` included); the Rust engine
  serves the same `/v1` routes and the client routes the conformance suite uses.
- Batching several effect intents of one state in one request.
- How long operation results are kept on a busy engine (a size bound).
- The header and argument names that carry `workspace_id` to tool servers.
- Workspace lifecycle operations (create, attach, end, retain) in the API.
- MCP over stdio and per-run sessions (`session_header`) on the Rust engine (it speaks
  streamable HTTP with one session per server).
- Lifecycle states for MCP server versions (agent types have them).
