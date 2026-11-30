# Architecture

entelia is one engine, workers in any language, and an app (the UI). The engine holds every piece of
durable state and makes every decision. Workers carry out what it decides: they run agent states
and effects, pulling tasks. The app (entelia-app, a separate repository: a desktop app or a server
pod) is a client of the engine's management API.

```
            entelia-app (desktop or pod, /api only)    clients (SDK Client, CLI)
                          \                                  /
                           +---------- /api (management) ---+
                                            |
   +------------------------- entelia-engine (Rust) ----------------------------+
   |  definitions   publish and compile agents (state graphs) and effects;       |
   |                link a run's imports to versions when it starts              |
   |  kernel        core/kernel exec: one pure reducer for every transition,     |
   |                promise, label, join, signal and message                     |
   |  engine        core/engine exec: snapshots, activation (seq / handled),     |
   |                leases and epochs, receipts, the invocation journal and its  |
   |                policies, reconcile, operator decisions, timers, recovery    |
   |  service       runs as store documents (one transaction per change),        |
   |                sessions, task queues, events, grants                        |
   |  store         SQLite or PostgreSQL provider                                |
   +----------------------------------------------------------------------------+
            | /v3 (sessions, poll, complete, report): workers pull, never listen
   +--------+---------+               +-----------------+
   | worker           |               | worker          |
   | (Python/TS/Rust) |               | (any SDK)       |
   +------------------+               +-----------------+
             results, values and workspaces: objects in storage, by grant
```

## A step

1. A worker opens a **session**: it may publish definitions and lists the ones it serves, by digest.
2. A run starts: the engine links the root agent's imports (and its children's) to published
   versions and fixes that binding for the run. The root agent enters its start state, which is an
   event: the agent is now runnable.
3. The engine freezes a **snapshot** of the agent (its labelled promises, inbox and event number)
   and hands a **step task** to a worker that serves the agent, under a lease with an epoch and a
   credential. The worker reads the snapshot's values by grant, then runs the state's handler.
4. The handler returns one **transition** (go, emit, spawn, join, cancel, signal, drop, finish or
   fail, with the next context and target) or **pending**. The engine validates the transition
   against the state's declaration and the snapshot and commits it in one store transaction: the
   next state, the context, the new promises and their journal records. Effects and children start
   only after that commit. Pending commits nothing in the agent; it records that the snapshot's
   events were handled.
5. A worker that dies loses its lease; the step runs again elsewhere, under the next epoch, on the
   same snapshot. A report under an old epoch is refused.

## An effect

1. An `emit` commits a promise per effect call, with its arguments, and a `queued` journal record.
2. A worker serving that effect polls and gets an **invoke task**: the committed arguments, a
   grant to write one result object for this epoch, and a workspace grant if the effect declares one.
3. The worker runs the effect, writes the result through the grant and **reports** `{ref, sha256}`.
   The engine checks the credential, epoch and object, and resolves the promise; the owner agent
   gets an event and runs again.
4. When the worker is lost, the effect's policy decides: a repeatable effect is retried under a new
   epoch with the same key; a non-repeatable one becomes `unknown` and is never re-sent. The
   effect's provider reconciles it (`reconcile: true`) or an operator decides it.

## The runtime manager

`entelia runtime` supervises the engine and worker processes on one machine, restarting them when
they exit. It attaches to the engine (`POST /api/runtime`), and the engine then offers
`process_management` among its capabilities and forwards `/api/runtime/processes`. The app shows
process controls only then. On Kubernetes, the cluster is the process manager instead.

## Code

| Path | What |
|---|---|
| `formal/` | the TLA+ specification (Graph, Kernel, Engine, Properties), its models and results |
| `core/kernel` | `exec`: the pure reducer, checked state by state against `Kernel.tla` |
| `core/engine` | `exec`: the engine logic, checked against `Engine.tla`; `service`: the service and HTTP API |
| `core/store`, `core/extensions/store-*` | the store trait and its providers |
| `core/workspace`, `core/extensions/workspace-*` | the workspace trait, grants, and its providers |
| `core/bin` | the binary: links providers by feature (`standalone`, `server`); service tests |
| `sdk/python` | the Python SDK (`entelia` on PyPI): CLI, runtime manager and extensions |
| `sdk/typescript`, `sdk/rust` | the TypeScript and Rust SDKs |
| `deploy/` | images, Compose and the Helm chart |
