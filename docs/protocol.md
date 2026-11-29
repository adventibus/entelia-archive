# entelia protocol, version 2

The contract between the entelia engine, its workers and its clients. The engine is the control
plane: it decides what may run, records what happened and keeps execution state durable. Agent
code and effect code run in workers. Effect data (requests, results, streams, files) moves on the
data plane between workers and storage, never through the engine.

```
Runtime manages processes. Engine governs execution. Agents decide. Effects act.
Workspaces persist. Data flows directly.
```

## 1. Roles

| Role | Does | Talks to |
|---|---|---|
| Engine | Registry and resolution, scheduling, leases, the invocation journal, workspace grants, identity, the management API | Store, workspace provider (metadata and grants only) |
| Agent worker | Runs agent states | Engine (worker protocol), effect workers (data plane), result objects (read grants) |
| Effect worker | Registers and executes effects; writes results | Engine (worker protocol), storage, outside services |
| Client | Starts, reads and controls runs; manages the system | Engine (management API) |
| Runtime Manager | Starts and stops processes (standalone) | The processes it manages |

One process may hold several roles (a standalone program is an agent worker and an effect worker).

## 2. Guarantee

Guaranteed, about execution state:

1. One owner per step: a step runs under a lease (owner, epoch, expiry); a commit under an older
   epoch is refused.
2. A committed step is final; its data, outcome, published artifacts and events commit together.
3. A step that did not commit runs again with the same input, data and wake reason.
4. Spawn, join, wait, signal and answer apply once, in order per agent.
5. A run keeps the agent and effect versions it resolved when it started.
6. An effect is invoked again only where its policy allows (section 9); an unknown outcome stops
   the agent; a committed result is answered from its reference instead of invoking again.

Not guaranteed: exactly-once effects in the outside world (except a keyed invocation of an
effect that applies each key once), undoing effects (workspace files, messages, payments), an
effect's behaviour beyond its declaration, and isolation of trusted worker code (section 12).

## 3. Definitions

### 3.1 Agent

```json
{"kind": "agent", "name": "research", "version": "1.0.0", "digest": "sha256:…",
 "states": ["plan", "search", "write"], "start": "plan",
 "requires": {"llm:generate": "^1.0.0", "workspace:read": "^1.0.0"},
 "optional": {"search:query": "^2"},
 "spawns": ["summarize"], "workspace": "required" | "optional" | "none",
 "input_schema": {}, "description": "…"}
```

### 3.2 Effect

```json
{"kind": "effect", "name": "llm:generate", "version": "1.2.0", "digest": "sha256:…",
 "input_schema": {}, "output_schema": {},
 "policy": {"kind": "read_only" | "idempotent" | "deduplicated" | "non_repeatable",
            "timeout": 120, "max_attempts": 3},
 "workspace": "none" | "read" | "write", "stream": false, "reconcile": false,
 "description": "…"}
```

Names are `<namespace>:<operation>`. Versions are SemVer. The digest covers the definition (and,
for code an SDK can hash, the code). Ranges: `>=1.2,<2`, `^1.2`, `~1.2`, `==1.0.0`, `*`; a
pre-release sorts before its release.

## 4. Registry

- **Definitions** are durable per `(kind, name, version)`. The same version with another digest is
  refused. Lifecycle: `active`, `deprecated` (allowed, warned), `draining` (no new runs),
  `retired` (no steps).
- **Sessions** are live worker connections with heartbeats; a session that misses three beats ends.
- **Implementations** link a session to the definitions it serves. A session ending removes
  availability, never a definition.
- Registering needs a worker token allowed to register that name (section 11).

## 5. Resolution

When a run starts, every `requires` entry of its agent resolves to the highest `active` (or
`deprecated`) version that matches the range and has a live implementation; `optional` entries
resolve when they can; effects in the start request's `allow` list are added. The result is the
run's **pins**: `{effect name: {version, digest, policy, workspace}}`. Children resolve their own
requirements against the run's pins first, then the registry, and add them to the run's pins.

A run whose required effects do not resolve is created as `unrunnable` with the reasons; it
becomes runnable when a matching implementation appears. `check` answers the same question
without starting anything.

## 6. Worker protocol (`/v2`)

Every changing request carries an `operation` id; repeating it returns the first answer.
Authentication: `Authorization: Bearer <worker token>`; attempt routes also need the attempt's
credential (`X-Entelia-Credential`).

| Route | Body → answer |
|---|---|
| `POST /v2/sessions` | `{worker_id, language, sdk, sdk_version, protocol: ["2"], agents, effects, connectivity?}` → `{session_id, heartbeat, accepted, refused, invocation_key?}` |
| `POST /v2/sessions/{s}/definitions` | `{operation, add: [...], withdraw: [{kind, name, version}]}` → `{accepted, refused}` |
| `POST /v2/sessions/{s}/beat` | → `{ok}` (404: open a new session) |
| `DELETE /v2/sessions/{s}` | close |
| `POST /v2/sessions/{s}/poll` | `{operation, wait}` → an agent task, or 204 |
| `POST /v2/attempts/{a}/invocations` | effect intent (section 7) |
| `GET /v2/invocations/{i}` | `{status, result_ref?, sha256?, read?, error?}` (agent: confirm or recover) |
| `POST /v2/invocations/{i}/unreachable` | the agent could not reach the effect worker |
| `POST /v2/invocations/{i}/report` | effect worker: `{operation, outcome, result_ref?, sha256?, error?}` |
| `POST /v2/invocations/{i}/progress` | effect worker: `{message, fraction?}` |
| `POST /v2/attempts/{a}/artifacts` | `{operation, kind, sha256}` without `ref`: the address `artifacts/<sha256>` and a create-only write grant; then `{operation, kind, ref, sha256, summary}` stages it (published at commit) |
| `GET /v2/attempts/{a}/artifacts/{kind}` | `?by=` a published artifact reference with a read grant |
| `GET /v2/attempts/{a}/children` | the agent's children |
| `POST /v2/attempts/{a}/complete` | `{operation, data, outcome, spawns, signals, notes}` |

`connectivity`: `{"kind": "http", "url": "http://host:port"}` or
`{"kind": "ipc", "path": "/run/entelia/w1.sock", "host": "<host id>"}`; required for workers that
serve effects.

### 6.1 Agent task

```json
{"kind": "agent", "attempt_id": "run-7/research@3", "credential": "…",
 "run_id": "run-7", "agent_id": "run-7/research", "type": "research", "version": "1.0.0",
 "state": "search", "step": 2, "input": {}, "data": {}, "wake": {}, "mailbox": [],
 "children": {}, "effects": {"llm:generate": "1.2.0"},
 "specs": {"llm:generate": {"version": "1.2.0", "description": "…", "input_schema": {},
                            "policy": {"kind": "idempotent", "timeout": 300}}},
 "workspace": {"id": "ws-run-7", "access": "write"}}
```

`specs` describes each pinned effect (description, input schema, policy) so a model-driven agent
can offer its effects as tools.

### 6.2 Outcome

`outcome` is one of `{"goto": "state"}`, `{"finish": result}`,
`{"wait": {"join": [names], "on_fault": state?} | {"sleep": seconds} | {"answer": {name, question,
schema?, default?}}, "then": "state"}`, `{"fault": "message"}`. `spawns` maps a child name to
`{agent, input, allow?}`. The engine checks the outcome (states exist, spawns declared, no live
children at `finish`) and commits it under the lease.

## 7. Invocations

```
1. agent worker → engine   POST /v2/attempts/{a}/invocations
                            {operation, effect, digest, call_name?, key?}
2. engine                   pinned? allowed? journal? policy?
   → {decision: "invoke", invocation_id, connectivity, token, expires}
   | {decision: "recorded", invocation_id, result_ref, sha256, read}
   | {decision: "pending", invocation_id}
   | {decision: "blocked" | "refused" | "unavailable", reason}
3. agent worker → effect worker   (data plane) POST {url}/invoke {token, arguments}
4. effect worker            verifies the token; does the work; writes the immutable result object
5. effect worker → engine   POST /v2/invocations/{i}/report {completed, result_ref, sha256}
6. engine                   commits the reference in the journal; answers the report
7. effect worker → agent    final {result, result_ref, sha256} (streams may come earlier)
8. agent worker → engine    GET /v2/invocations/{i}: committed with the same sha256 → accept
```

- `digest` is SHA-256 over the canonical JSON of the arguments (keys sorted, `,` and `:`
  separators, UTF-8).
- **Token**: `base64url(claims) "." base64url(HMAC-SHA256(invocation_key, base64url(claims)))`.
  Claims: `{inv, effect, version, digest, run, agent, grant, result, exp}`; `grant` is the
  workspace grant (section 10) or null; `result` is the result object's write grant. The effect
  worker refuses a bad signature, an expired token, another effect or a different argument
  digest, and runs one token once.
- **Commit order**: execute, persist, report, commit, then the agent accepts. Stream chunks are
  provisional; the agent's state moves on only with a committed result whose SHA-256 matches.
- **Lost final answer**: the agent asks `GET /v2/invocations/{i}`; `completed` gives the
  reference and a read grant. An effect worker that dies after committing loses nothing.
- **Unreachable**: the agent reports it; the engine authorizes another live implementation of the
  same version (a new invocation), or answers `unavailable`.
- **No report** before `exp` plus a grace period: the invocation becomes `indeterminate`.
- **The effect worker's session ends** (heartbeat expiry or close) with invocations it was sent
  and did not report: they become `indeterminate` at once. An SDK waiting on one asks again, and
  the journal decides by policy (send again, or block).

## 8. Data plane

HTTP (`POST {url}/invoke`) or local IPC (the same request over a Unix socket at `path`, only for
an agent on the same `host`). One direction: agent workers never accept connections. The response
is JSON `{result, result_ref, sha256}`, or NDJSON lines `{"chunk": …}` ending with that object.
The engine never relays; a data relay, if ever needed for workers behind NAT, is a separate service.

## 9. Journal and policies

Key: the caller's `key`, else `<agent>/<step>/<state>/call/<call_name>`, else
`<agent>/<step>/<state>/<effect>#<n>` (the n-th invocation of that effect in the state). The same
key with another digest is refused.

| Policy | Intent again (retry or rerun) finds | Answer |
|---|---|---|
| `read_only` | anything | invoke |
| `idempotent` | completed / other | recorded / invoke |
| `deduplicated` | completed / other | recorded / invoke with the same key |
| `non_repeatable` | completed / sent or indeterminate / failed | recorded / blocked / invoke |

Statuses: `sent`, `completed`, `failed`, `indeterminate`, `replay`. An operator settles an
indeterminate invocation with `completed` (and a result object), `failed`, or `replay` (one new
invocation with the next key generation). Within one invocation the effect worker may retry
`transient` failures up to `max_attempts`; it reports one outcome.

## 10. Workspaces and objects

A workspace is a record (`id`, owner run, provider). A run gets `ws-<run>` unless its start
request names a workspace its caller may use. Grants: the owner run writes; another run reads (or
writes) only through an explicit grant; a child gets at most its parent's.

Areas on one physical storage, each with its own permissions:

| Area | Path | Mutability |
|---|---|---|
| Working files | `workspaces/<id>/files/…` | mutable, never rolled back |
| Artifacts | `objects/artifacts/<sha256>` | immutable, create-only |
| Effect results | `objects/results/<run>/<invocation>.json` | immutable, create-only |

**Provider contract.** A workspace provider creates and keeps workspaces, issues access to an
authorized effect (scoped to a prefix, read or write, with an expiry), revokes it, and declares the
methods it supports: `path` (a filesystem root on the worker's host), `mount`, `s3-presigned`,
`s3-credentials`. A grant names its method; an unsupported one is an explicit error.

```json
{"workspace": "ws-run-7", "access": "write", "method": "path",
 "path": "/data/workspaces/ws-run-7/files"}
{"workspace": "ws-run-7", "access": "read", "method": "s3-credentials",
 "endpoint": "http://seaweedfs:8333", "bucket": "entelia", "prefix": "workspaces/ws-run-7/files/"}
```

Agents never receive grants; they hold `{id, access}` only. The console browses files through a
read-only management route.

## 11. Identity

| Who | Credential | Scope |
|---|---|---|
| Operator, console, application | named token | `read`, `control`, `admin`; optional run prefix |
| Worker | worker token | register (all or listed names), take tasks |
| Agent attempt | per-attempt credential | that attempt's routes until it ends |
| Effect invocation | signed token | one invocation |

Without any token configured the engine serves loopback callers only.

## 12. Trust

Workers are trusted processes: grant scopes are enforced by the SDK and by how storage is
exposed. Isolation from hostile code comes from the deployment (separate effect workers per scope,
sandboxes with only the granted mount). The effect-only rule is a contract, not a sandbox.

## 13. Management API (`/api`)

| Route | Purpose |
|---|---|
| `GET /api/capabilities`, `/api/health`, `/api/metrics` | versions and features; liveness; counters |
| `GET /api/agents`, `/api/agents/{name}` | definitions, requirements, runnable now |
| `GET /api/effects`, `/api/effects/{name}` | definitions, policies, implementations |
| `POST /api/definitions/{kind}/{name}/{version}/lifecycle` | lifecycle |
| `GET /api/workers`, `DELETE /api/workers/{id}` | sessions; disconnect |
| `POST /api/check` | resolution for `{agent, version?, allow?}` or a manifest |
| `POST /api/runs`, `GET /api/runs`, `GET /api/runs/{id}` | start, list, one run with its tree |
| `POST /api/runs/{id}/signals` | `{agent?, signal, message?}` |
| `GET /api/runs/{id}/invocations`, `/history`, `/events` | calls; changes; server-sent events |
| `GET /api/questions`, `POST /api/questions/{id}/answer` | people's answers |
| `GET /api/invocations?status=&run=&limit=` | invocations across runs (`indeterminate`: to settle) |
| `POST /api/invocations/{id}/resolve`, `GET /api/invocations/{id}/result` | settle an unknown outcome; a committed result |
| `/api/workspaces`, `/{id}/grants`, `/{id}/files`, `/{id}/file` | create, share, browse |
| `GET /api/artifacts?run=`, `GET /api/artifacts/{sha256}` | published artifacts; an artifact's bytes |
| `/api/auth/tokens`, `/api/maintenance` | tokens; maintenance mode |
| `POST /api/runtime` | a Runtime Manager attaches (admin) |
| `GET /api/runtime/processes`, `GET /api/runtime/processes/{name}/logs`, `POST /api/runtime/processes/{name}/{action}` (start, stop, restart) | the attached Runtime Manager's processes, through the engine (read; actions need admin) |

`GET /api/capabilities`:

```json
{"engine": "entelia-engine", "engine_version": "0.0.3", "api_version": "v1", "protocol": ["2"],
 "store": "sqlite", "workspace": {"provider": "local", "methods": ["path"]},
 "runtime": null,
 "capabilities": {"process_management": false, "worker_registration": true,
                  "workspace_management": true, "tokens": true}}
```

`process_management` is true while a Runtime Manager is attached (it attaches again every 10 s;
an attachment lapses after 30 s). `runtime` then carries its URL, and the engine forwards
`/api/runtime/processes…` to it, so the console talks to one origin under the engine's tokens.

## 14. Conformance

`tests/conformance` exercises this document against the engine with raw HTTP workers (no SDK),
on SQLite and PostgreSQL, local and S3 storage. Every route above has a case; `docs/openapi.json`
lists exactly the routes the engine serves.
