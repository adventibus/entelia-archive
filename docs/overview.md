# Entelia — project definition

**Status:** direction approved in principle (2026-12-07); document approval pending (Phase 1). Source of truth for purpose, scope, terminology and what
Milestone 1 delivers. Architecture: [`architecture.md`](architecture.md). Plan:
[`plans/milestone-1.md`](plans/milestone-1.md).

## 1. Purpose

Entelia lets developers define arbitrary programs and run them in a safe distributed execution
environment, under one common execution contract (`entelia-formal` `overview.md` §1). It is not a
programming language, a workflow engine or an agent framework.

The execution semantics are already specified and proved: **`adventibus/entelia-formal`
`v0.1.0`** (`9d3b2d1961050fed9f38212e7747b9137a05636b`) — Foundations, EM, DEM, SEM, CEM and
Entelia-Core. This project **implements** that contract. It does not redesign it, extend it or
re-derive it. Where the formal specification decides something, the implementation follows it.
Where it leaves a physical choice open (data representation, transport, storage, scheduling
policy), the implementation takes the simplest reliable choice, recorded in
[`architecture.md`](architecture.md).

Three design criteria hold together (`architecture.md` §0): **faithfulness** to the formal
specification, **independence** from external products, and **simplicity and efficiency** of the
implementation. Entelia uses products — SQLite, an HTTP stack, a CBOR library — but none of them
becomes part of its specification: the Engine depends on contracts it defines, and adapters bind
them to products. Entelia requires no particular cloud or proprietary service.

The question that defines success for Milestone 1:

> Can a developer write a new program with the SDK, run it on Workers connected to an unchanged
> Engine, and get safe, durable, recoverable distributed execution?

## 2. What Entelia guarantees (from the formal specification)

1. **Structural safety, unconditional.** Whatever Workers propose, every committed state is valid:
   no executor reads or changes another's private data, uses an endpoint it does not own, or sees a
   half-applied execution (Foundations, EM, DEM).
2. **Program guarantees, under conformance.** Type stability, typed creation and the Core
   composition guarantees hold for the executors whose commits conform to their programs (SEM,
   Core).

The implementation must realize (1) by checking every proposal; it cannot assume (2). Neither
liveness nor exactly-once external effects is claimed (DEM D7, CEM K4).

## 3. The three areas

| Area | What it is | Formal source | In this repository |
|---|---|---|---|
| **Execution infrastructure** | The physical system that realizes the execution contract: Engine, Store, Engine API, External API, Worker SDK | EM, DEM, SEM, CEM | **Milestone 1** |
| **Entelia-Core** | Ordinary programs and shared protocols that make executors interoperable: Standard Program Model, User, Generic Registry (Root), Generic Provider, environments, bootstrap | Core (`core.md`) | Standard Program Model in Milestone 1 (it is SDK); the Core programs in Milestone 2 |
| **Entelia-SEL** | Standard executors: Session, Agent, Tool, Workspace, Model, Sandbox | `sel.md` (draft, not in `v0.1.0`) | Not planned until its formal contracts are approved |

The areas are separated the same way the formal models separate the CEM from Core: the Engine
knows no program. Core programs and SEL executors are Workers' programs like any developer's, with
no privilege, private operation or Engine support (CEM K4, Core C7).

## 4. Logical and physical

| Logical (formal) | Physical (this implementation) |
|---|---|
| **Executor**: a persistent subject of computation with private data and endpoints | a row of durable state in the Store |
| **Channel, endpoint, payload**: linear capabilities carrying multisets of messages | rows of the Store; payloads as multisets of byte strings |
| **Execution**: a legal sequence of one executor's local steps, committed atomically | one commit request, applied in one Store transaction |
| **Execution right, local view** (DEM) | a right issued by the Engine to a Worker, with the view sent at acquire |
| **Executable** (EM E12.3) | derived from the journal and maintained by the Engine; decides what may be offered |
| **Journal, generation, restore** (EM) | the Store's append-only journal, checkpoints and restore procedure |
| **Worker** (EM E12): observes, computes, proposes, may fail | any process using the API, typically built with the SDK; replaceable at any time |

A Worker is not bound to an executor. Executors persist; Workers come, go, fail and are replaced.
The Engine keeps the semantics intact across all of it.

## 5. Terminology

Terms keep their formal meaning; one term per concept (formal `CLAUDE.md`).

| Term | Meaning | Formal |
|---|---|---|
| executor | logical subject of computation, identified by `Cre` | EM E4 |
| identity (`Cre`) | `gen(a)` or `at(η, i, n)`: position in the history; control plane only, never seen by programs | EM E4.1 |
| channel, endpoint | a channel has two endpoints `e⁺`, `e⁻`; each is owned by one live executor | M4, M5 |
| payload | finite multiset of messages; no order | CEM K2.1 |
| local step, local execution | `comp`, `write`, `read`, `spawn`, `dup`, `xfer`, `close`, `term`; a legal sequence of them | DEM D3 |
| right | `(w, x, n, Λ, j)`: Worker, right identity, commit number, view, observation position | DEM D1 |
| view | `(d, O, h)`: data, owned endpoints, their incoming payloads | DEM D2 |
| commit, empty commit | apply a local execution under a right; `[]` declares "nothing to do on this context" | DEM D6, D12 |
| activation | acquire, then commits, ended by release, `term`, revoke or restore | DEM D6 |
| executable | may be offered to a Worker: live, and not declared done on its current context | EM E12.3 |
| generation, restore | `η`; `restore(i)` replays a journal prefix, `η + 1`, ends every right | EM E6 |
| allocation name | `(x, n, i)`: step `i` of commit `n` under right `x` | CEM K3.1 |
| canonical names | a local execution that allocates with `(x, n, i)` itself | CEM K3.2 |
| type, program | `⟨τ, s⟩` in an executor's data; the program relation `B_τ` | SEM |
| exposure | which executors the External API addresses; configuration | CEM K4 |

Implementation-only terms (offer, lease, inbox, receipt) are defined in
[`architecture.md`](architecture.md) and never used for formal concepts.

## 6. Milestone 1 deliverables

**Entelia execution infrastructure:**

- **Engine** — the DEM transitions (acquire, commit including empty commit, release, revoke,
  restore) with CEM allocation names, Executable, journal and restore, over a Store contract, with
  no dependency on a database, network stack or framework.
- **Store** — the Store contract's SQLite implementation, and a conformance suite any future
  backend must pass.
- **Server** — one process serving the Engine API, the External API and the admin plane over HTTP.
- **API specification** — OpenAPI 3.1 plus the semantic contract of each operation.
- **Python SDK** — Level 1 (local executions with canonical names), Level 2 (Standard Program
  Model, Core C9), and the Worker runtime (K3 execution contract).
- **Verification** — formal-run conformance, an independent test oracle compared on logical
  state, store conformance, property, concurrency, durability and recovery tests.
- **Reference Workers** — small programs that exercise the contract end to end (not Core programs).
- **Developer documentation** — install, run a server, write and run a Worker.

**Excluded from Milestone 1:** the Core system programs (User, Generic Registry, Generic Provider,
environments, Core bootstrap — Milestone 2); all of SEL (Session, Agent, Tool, Model, Workspace,
Sandbox, MCP, LLM integration, user authentication); PostgreSQL; in-process Python (PyO3); a Rust
or TypeScript Worker SDK; Engine clustering or replication; container images, Compose, Helm;
formal verification of the Rust implementation (a long-term research goal, not planned).

## 7. Developer experience (target for Milestone 1)

```bash
entelia-server init --state ./state.db --initial m0.json   # a store with any valid M0
entelia-server serve --state ./state.db                     # Engine, External API, admin
python -m my_workers --engine http://localhost:7400         # any number of Worker processes
```

```python
from entelia.program import StandardProgram, handler, transition
from entelia.worker import Worker

class Counter(StandardProgram):          # Level 2; Level 1 builds raw local executions
    type = "example.counter"
    ...

Worker(engine="http://localhost:7400", programs=[Counter]).run()
```

Adding a program never changes the Engine: the Worker decodes the type from the executor's data
and runs its program (CEM K3 step 3).
