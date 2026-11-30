# Architecture

entelia is one engine, workers in any language, and an app (the UI). The engine holds every piece of
durable state and makes every decision. Workers carry out what it decides: they run one agent
state at a time and serve effects. The app (entelia-app, a separate repository: a desktop app or a server pod)
is a client of the engine's management API.

```
            entelia-app (desktop or pod, /api only)    clients (SDK Client, CLI)
                          \                                  /
                           +---------- /api (management) ---+
                                            |
   +------------------------- entelia-engine (Rust) ----------------------------+
   |  registry      definitions by (name, version, digest), lifecycle, live      |
   |                sessions; agents declare the effects they require            |
   |  scheduler     records and transitions (crates/kernel), leases, waits,      |
   |                signals, questions; resolves requirements into pins          |
   |  invocations   intents, policies, signed tokens, the journal, grants,       |
   |                results by reference                                         |
   |  workspaces    per-run workspaces and result objects (fs or S3 provider)    |
   |  identity      tokens with scopes and run prefixes, worker tokens           |
   |  store         SQLite or PostgreSQL provider (format 4)                     |
   +----------------------------------------------------------------------------+
            | /v2 control plane (sessions, polls, tasks, intents, reports)
   +--------+---------+-------------------------+
   | agent worker     |  data plane: POST /invoke {token, arguments}  | effect worker |
   | (Python/TS/Rust) | ---------------------------------------------> | (any SDK)     |
   +------------------+   HTTP, or a Unix socket on one host           +---------------+
                                  results and workspaces: objects, by grant
```

## A step

1. A worker opens a **session** and registers definitions: agents (states, the effects they
   require by version range, the agents they spawn) and effects (schema, policy, workspace need,
   and where to reach them).
2. A run starts with its agent's requirements **resolved** to pinned effect versions. If an
   effect is missing, the run is `unrunnable` until a worker registers one. Children inherit
   their parent's pins.
3. The worker **polls** and gets a task: the record's state, data, input, wake reason, mailbox,
   children, pinned effects with their specs, and the run's workspace. The task is fenced by a
   lease epoch and a credential.
4. The state runs. It returns an outcome (`goto`, `finish`, `wait` for children, a person or
   time, or `fault`), with spawns, signals and notes. The engine applies the kernel's pure
   transition rules and commits the step atomically, with its published artifacts and events.
5. A worker that dies loses its session at heartbeat expiry. The step's lease is released and
   the step runs again elsewhere. Nothing it did is committed except its effects' journal.

## An effect

1. **Intent.** The state asks the engine (`POST /v2/attempts/{a}/invocations`) with the effect's
   name and the digest of its arguments. A request key comes from the state's call name, an
   explicit key, or a per-state count, so a rerun names the same request.
2. **Decision.** The journal answers from the policy and earlier invocations under that key:
   `recorded` (a committed result: read it, do not send), `invoke`, `pending`, `blocked`
   (non-repeatable and maybe sent: an operator settles it), `unavailable` or `refused`.
3. **Authorization.** For `invoke`, the engine chooses a live effect worker the agent can
   reach. It grants the run's workspace when the effect needs it, grants one write-once result
   object, and signs a token: invocation, effect, version, digest, run, key, grants, expiry and
   policy.
4. **Data plane.** The agent worker sends `{token, arguments}` straight to the effect worker. The
   effect worker checks the signature, expiry and digest, does the work, and writes the result
   object.
5. **Commit order.** The effect worker reports to the engine first. The engine commits the
   result reference and its SHA-256, then the effect worker answers the agent. The agent confirms
   the commit (`GET /v2/invocations/{id}`) before the state sees the result. An answer that never
   arrives is recovered from the journal; a report that never arrives makes the invocation
   `indeterminate` after its expiry.

## The Runtime Manager

`entelia runtime` supervises the engine and worker processes on one machine, restarting them when
they exit. It attaches to the engine (`POST /api/runtime`), and the engine then offers
`process_management` among its capabilities and forwards `/api/runtime/processes`. The app
shows process controls only then. The desktop app supervises its own process group and answers
`/api/runtime/processes` itself. On Kubernetes, the cluster is the process manager instead.

## Code

| Path | What |
|---|---|
| `crates/kernel` | the pure transition rules (records, waits, signals, answers) |
| `crates/store`, `store-sqlite`, `store-postgres` | the store trait and its providers |
| `crates/workspace`, `workspace-fs`, `workspace-s3` | the workspace trait, grants, and its providers |
| `crates/engine` | the engine: registry, scheduler, invocations, workspaces, identity, HTTP |
| `crates/entelia-engine` | the binary: links providers by feature (`standalone`, `server`) |
| `sdk/python/` | the Python SDK (`entelia` on PyPI): CLI, Runtime Manager and extensions |
| `sdk/typescript`, `sdk/rust` | the TypeScript and Rust SDKs |
| `deploy/` | images, Compose and the Helm chart |
