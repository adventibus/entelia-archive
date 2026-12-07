# Entelia — architecture

**Status:** approved in principle (2026-12-07), revised with the review's clarifications and the
product-independence requirement; document-level approval pending. Source of truth for component
boundaries and every implementation decision the formal specification leaves open. Project
definition: [`overview.md`](overview.md). Formal baseline: `entelia-formal` `v0.1.0` (`9d3b2d1`).

## 0. Design criteria

Three criteria, satisfied together:

1. **Faithfulness to the formal specification.** It is the single source of truth for execution
   semantics. Where it decides, the implementation follows; nothing is added to the logical model:
   no new logical state, transition, execution condition or management mechanism.
2. **Independence from external products.** Using a product is fine; a product never becomes part
   of Entelia's specification.
3. **Simplicity and efficiency.** One concrete, reliable configuration first; an abstraction only
   where it marks a real dependency boundary.

Mathematical models are not mapped onto software modules: there is no EM, DEM or SEM module.
Decisions below are marked **(formal)** when the specification fixes them and **(choice)** when it
leaves them open; every choice names its alternatives.

### 0.1 Product independence (principles)

- **Semantic independence.** Execution semantics are decided only by the formal specification.
- **Product independence.** No feature or data structure of an external product enters the
  Engine's semantics.
- **Dependency inversion.** The Engine depends on contracts it defines; concrete implementations
  are chosen and wired outside it (the composition root is the server binary).
- **Replaceability.** Replacing a product needs no change to the Engine's semantics, and the same
  conformance tests apply to the replacement.
- **Interoperability.** A Worker needs only the API specification, not the Engine's language or
  internals.
- **Minimality.** Only boundaries that separate a replaceable concern; no plugin framework, no
  second implementation before it is needed.

| Concern | The Engine depends on | Milestone 1 implementation | Replaceable by (examples, not planned) |
|---|---|---|---|
| Storage | **Store contract** (§2.2) | SQLite (`entelia-store-sqlite`) | PostgreSQL, other ACID stores |
| Transport | nothing: the Engine is a library with a Rust API | HTTP server (`entelia-server`) | gRPC or another adapter |
| Time | **Clock** contract (leases, idle offers) | system clock; a manual clock in tests | — |
| Wake-ups | **Notifier** contract (offers and inputs became available) | the server's async waiters | — |
| Logging, metrics | the `tracing` facade (vendor-neutral) | stderr logs | OpenTelemetry or other exporters, configured in the server |
| Access control | nothing | bearer tokens in the server | mTLS, external identity |
| API representation | — | OpenAPI 3.1 + JSON (`api/openapi.yaml`) | other bindings of the same contract |
| Program data encoding | nothing (messages are opaque bytes) | deterministic CBOR in the SDK | any encoding programs agree on |
| Worker language | nothing | Python SDK | any language speaking the API |
| Deployment | a filesystem path for the store | one binary and a file | containers, any cloud; no proprietary service required |

## 1. Runtime picture

```
 outside world ──HTTP──┐                                   ┌── Worker process (Python SDK)
                       ▼                                   │
           ┌──────────────── entelia-server (composition root) ───────────────┐
           │  External API    Engine API    Admin API     tokens · long-poll     │◄─ Worker process
           │        └─────────────┬─────────────┘         lease reaper           │
           │              entelia-engine (library)                               │◄─ any Worker
           │   rights · legality · realization · Executable · journal ·          │   speaking the API
           │   restore · offer policy        ── Store contract ──┐               │
           │                                                     ▼               │
           │                                   entelia-store-sqlite (file)       │
           └─────────────────────────────────────────────────────────────────────┘
```

One Engine process, one durable store, any number of Worker processes. Milestone 1 distributes the
execution of executors (DEM), not the Engine.

## 2. Components and crates

```
entelia-server ──► entelia-engine ◄── entelia-store-sqlite
      └──────────────────────────────────────►┘            (server wires the store into the engine)
entelia-test-oracle            (no dependency on the others; test-only, never a production dependency)
```

`entelia-engine` depends on no database, network, async runtime or framework crate. This is checked
in CI (`cargo tree -p entelia-engine` must not contain `rusqlite`, `axum`, `hyper`, `tokio`).

### 2.1 Engine (`crates/entelia-engine`)

| | |
|---|---|
| Purpose | Realize the DEM transitions over the CEM instance, exactly. |
| Public interface | `Engine::{init, open, acquire, commit, release, revoke, restore, outcome, inspect}` over a `Store`; the data types of the wire model; the Store, Clock and Notifier contracts; the Store conformance suite (feature `store-conformance`). |
| Internal structure | decided in Phase 3; responsibilities: types, local legality, realization, Executable, journal and identities, restore, offer policy. |
| Formal correspondence | D1, D2, D3, D5, D6, D7, D12; E4, E6, E12.3; K2.1, K3.1. |
| Must | apply every legal `LExec_n` under a held right (D-T at the DEM); reject only on the premises of D6; keep `Issued` across restores. |
| Must not | interpret messages or types; contain programs, roles, type routing, management operations, view refresh, optimistic-concurrency checks; depend on a concrete product. |
| Tests | unit tests per premise; formal runs; differential tests against the oracle; property tests. |

### 2.2 Store contract (in the Engine) and SQLite store (`crates/entelia-store-sqlite`)

The store holds the DEM state `e = (k, Right, Issued)` (D7) and the physical metadata of §3.12.
**The Engine owns all semantics; the store owns atomicity, isolation and durability.** The
contract is therefore not a set of transitions (which would put semantics in each backend) but:

- **Serializable transactions.** `transaction(f)`: everything `f` reads and writes is one atomic,
  isolated, durable unit, or nothing. Each Engine transition is exactly one transaction (D7).
- **Typed state access** inside a transaction: executors (data, declared context, Executable
  index), endpoints (owner, payload), rights, meta (`generation`, `next_right`, `M0`).
- **Journal**: append, read a range, truncate to a prefix.
- **Checkpoints**: write, find the latest at or before an index, drop after an index.
- **Physical metadata**: receipts, inbox, outbox.
- **Offer queries**: executable executors without a right, ordered by `executable_since`, with the
  fields the offer policy needs.

Backends keep values opaque: the Engine passes encoded payloads, views and steps as bytes plus the
few indexed columns it queries. A backend adds no rule.

**Store conformance suite** (in `entelia-engine`, feature `store-conformance`), run by every
backend's tests: atomicity under injected failure inside a transaction, serializable behaviour of
concurrent transactions, durability across reopen, journal truncation and checkpoint lookup, offer
ordering, receipts and inbox surviving restore. Then the Engine-level differential tests against
the oracle run once per backend.

**SQLite (choice).** WAL mode, `synchronous=FULL`, one writer. One writer serializes transitions,
which is the DEM's model; it does not serialize Workers' computation. *Alternatives:* PostgreSQL
(needed for a replicated or multi-node Engine, outside Milestone 1; it plugs into the same
contract); an embedded key-value store (more code for indexes, no SQL for inspection).

**State representation (choice).** Materialized current state plus the append-only journal, with
checkpoints. Journal only would make every view a replay; state only cannot restore. Tests check
`state = Replay(M0, J)` (E-D1).

### 2.3 Server (`crates/entelia-server`)

| | |
|---|---|
| Purpose | Composition root and transport adapter: wires the SQLite store, clock and notifier into the Engine; serves the Engine API, External API and admin plane. |
| Interface | [`../api/openapi.yaml`](../api/openapi.yaml), semantics in [`spec/api.md`](spec/api.md). CLI `init`, `serve`. |
| Internal | HTTP framework, async runtime, long-poll, lease reaper, tokens, log exporters: all here, none in the Engine. |
| Must not | implement semantics: each request is one Engine call or a read of physical metadata. |
| Tests | every response conforms to the OpenAPI document and is a legal transition per the oracle; fault tests. |

### 2.4 Worker SDK (`sdk/python`)

| Level | Content | Formal |
|---|---|---|
| 0 | API client and wire types; program data encoding | K4; K2.1, K2.3 |
| 1 | local executions: view tracking, step builder, local legality, canonical names `(x, n, i)` | D2, D3, K3.2 |
| 2 | Standard Program Model and its translation | Core C9 |
| — | Worker runtime: the K3 loop, leases, capacity, outcome of lost commits | K3, E12 |
| 3 | Core protocol and programs — Milestone 2 | Core C3–C6 |

Each level composes the one below and adds no semantics. The SDK checks local legality before
sending; the Engine checks again. Python is the first SDK, not a requirement: the API document and
the normative encoding vectors are all another language needs.

### 2.5 Test oracle (`crates/entelia-test-oracle`)

A literal transcription of the formal definitions with free-multiset payloads: `Replay`, `Arr`,
`Rel`, the D5 realization walk with `ρ` and `α`, `Executable` from the journal (E12.3), restore
(E6). It has its **own** types and shares no code with the Engine. Engine and oracle are compared
through a **logical snapshot** (executors, data, endpoints, owners, payloads, rights, `Issued`,
generation, journal, Executable; defined in Phase 3), never through internal representations.
It is a dev-dependency only. It verifies the current implementation; it is not a refinement proof
(see `overview.md` §6).

### 2.6 Reference Workers (`examples/`)

Programs, written with the SDK, that exercise the contract: a counter that rests; ping-pong over a
channel; a spawner that allocates with canonical names and hands endpoints over in one commit; a
two-phase ender (`xfer e e`, then `term` at `n = 0`); an exposed echo using the External API; a
non-conforming Worker proposing illegal and stale commits; a Worker that crashes mid-activation.
They are tests and examples, not Core programs.

## 3. Decisions

### 3.1 Realization by subtraction (formal consequence) and what remains necessary

D5 realizes `read(p, u, v)` with actual residual `u + α(p)`. The CEM payload monoid is free (K2.1),
hence cancellative, and `Rel` gives the actual payload `(u + v) + α(p)`; so the residual equals the
actual payload minus `v`. The Engine realizes a commit by first checking `LExec_n` on the right's
view, step by step on the evolving local view (D3), and only then applying the renamed steps to the
actual state in order, removing `v` from the actual payload. Subtraction is a realization
technique after validation, never a legality check against the actual state. The oracle computes
the residual literally with `Arr`, so the equivalence is tested.

What the Engine still needs, item by item:

| Information | Needed by the Engine? | Why |
|---|---|---|
| the right's view `Λ` | yes | legality of every step (D3); the updated view; the empty commit's declared context (`Rep`, D12) |
| commit number `n`, right `x` | yes | basis of the commit (D-3); allocation names (K3.1); `term` only at `n = 0` (D3) |
| observation position `j` | no decision uses it | part of the right (D1); kept for the API (`observed_at`) and for comparison with the oracle |
| arrivals `Arr`, `α` | no | replaced by subtraction (above) |
| renaming `ρ` | yes | local allocation names that are not canonical (D5) |
| `q̄ ∈ O^Λ` (view) and the current owner of `q̄` (state) | both | the view update follows the view; the actual target is the current owner (D3, D5) |
| `TermSide`, zero payloads at `close` | guaranteed (D-I; `Rel` clause 4) | checked defensively; a failure is `realization_failed`, an Engine defect |
| the view returned after a commit | `Upd^ρ` of the **local** result | never read from the actual state, so no arrival or hidden endpoint enters it (D-V2) |

### 3.2 Executable maintenance (formal definition, physical index)

`executable ⇔ declared_ctx = ⊥ ∨ current_ctx ≠ declared_ctx` (E12.3). The executor's empty commit
sets `declared_ctx` to the right's view (`Rep`); its non-empty commit clears it. A commit changes
the context only of its actor, the owners of endpoints written toward, the targets of `dup`/`xfer`
and its children; only those executors are recomputed, by digest with an exact comparison on equal
digests. After a restore it is recomputed from the replayed state. The index is derived data,
checked against the oracle; it is a premise of acquire only, never of commit.

### 3.3 Dispatch and offers (choice, under E12's contracts)

**Pull with long-poll.** A Worker calls `acquire` without naming an executor; the Engine selects
from `Executable_DEM` (executable, no right held) and acquires in the same transaction, or waits.
Naming an executor is also allowed. *Alternatives:* push (the Engine must know Workers and their
capacity; needs callbacks); streaming (more transport code). Pull keeps the Engine unaware of which
Workers exist.

**What the policy is, and is not.** Structural safety and the legality of every transition do not
depend on the policy: any order of offers gives valid states. The policy concerns progress, under
E12's contracts on selection, which are contracts on the physical execution, not transition
premises:

- *selection* (E12.3): only executable executors are offered;
- *opportunity fairness* (E12.5): an executor executable from some point on is eventually offered
  — provided Workers keep asking for work. With no Worker available, nothing is offered and nothing
  is claimed.

Policy: oldest `executable_since` first, so no continuously executable executor is passed over
indefinitely. An **exposed** executor waits for external input and never declares `[]` (K4), so it
is always executable; offering it continuously would make Workers spin. It is offered when it has
pending inputs, when its context changed since its own last record, or once per
`idle_offer_interval`, which keeps opportunity fairness. Release, revoke and Worker failure never
change Executable (E-X2). The policy reads physical data and changes neither `Executable` nor the
premises of acquire. No scheduler state machine is added.

**Capability.** The Worker decodes the type (K3 step 3); a Worker without the program releases
without committing. In Milestone 1 every Worker of a deployment hosts the same programs.

**Backpressure.** A Worker asks for work only when below its own `max_activations`.

### 3.4 Failure and leases (choice realizing revoke)

`acquire` takes `lease_ms`; `heartbeat` renews; on expiry the reaper performs `revoke` (D6). A
revoked Worker's later commit is refused (D-2). Leases are physical: losing them loses nothing
committed (D7).

### 3.5 Transport and wire format (choice)

HTTP/1.1, JSON bodies, message bytes as base64. *Alternatives:* gRPC; CBOR bodies. The API contract
is the OpenAPI document plus `spec/api.md`, independent of the server's language and framework.

### 3.6 Messages are opaque bytes (formal consequence)

The Engine compares messages by bytes and never decodes them (K4, C7). It does not check that a
message is CBOR or any other format: no encoding rule is a condition of commit legality.

### 3.7 Program data encoding (choice; SDK and protocol, not Engine)

Programs that share messages need byte-identical encodings of equal values in every language.
Choice for the SDK and the Core protocol: **deterministic CBOR** (RFC 8949 §4.2.1) over a
restricted data model — integers, byte strings, UTF-8 text (not normalized), arrays, maps with
**text keys only**, `true`, `false`, `null`; no floats, tags or indefinite lengths. Typed state
`⟨τ, s⟩` is `{"type": τ, "state": s}`.

*Library (evaluated 2026-12-07):* Python `cbor2` with `canonical=True`. With text-only keys its
key order coincides with §4.2.1's bytewise order (checked by property test), and integers are
minimal; it does encode floats, so the SDK rejects values outside the data model before encoding,
and on decoding re-encodes and compares to reject non-deterministic input. Normative test vectors
in `tests/vectors/encoding/` bind every SDK, not a library. *Alternatives:* canonical JSON (RFC
8785 orders keys by UTF-16 code units; no byte strings); a custom encoder (unnecessary).

### 3.8 Outcome of a commit whose response was lost (choice)

A `409 stale_right` does not settle an earlier proposal: a revoke, a new acquisition or a restore
may lie in between, and rights are not journaled (D1). Each commit writes, in its own transaction,
a **receipt** `(x, n) → (record index, generation)`: physical execution metadata, not logical
state, never read by a transition, never removed by restore. `outcome(x, n)` reads receipt, rights
and journal in **one read transaction** (a consistent snapshot) and answers:

- `applied` — the record is in the retained journal;
- `rolled_back` — it was applied, and a restore removed it (index beyond the journal, or another
  generation at that index);
- `not_applied` with `possible` — `true` iff right `x` is held with number `n` in that snapshot.
  `not_applied, possible: false` is final: `x` is never issued again and `(x, n)` is applied at
  most once (D-3).

### 3.9 External API inbox (choice)

External input enters by `comp` in the Worker of an exposed executor (SEM S6, K4). The server keeps
an **inbox** per exposed executor, outside the model; the holder of the right reads pending inputs,
takes them in, and lists their ids in the commit, which marks them in its transaction.

- **No commit condition.** An id that is not pending never rejects the commit; it is reported in
  `inputs_ignored`. Rejecting would add a premise to D6.
- **What the marking means.** That an input id was marked by at most one applied commit. It does
  **not** mean the input's logical effect happened once: a Worker may build the same effect into a
  local execution whatever ids it lists. Logical duplicates are the program's concern (K4, C3.7).
- **Acknowledgement.** `pending`, `committed` (record, generation), or `rolled_back`. `committed`
  confirms application, not irreversibility (K4).
- **After a restore.** K4 states that a restore to an earlier prefix removes the input's commit
  from the system. Whether the inbox offers that input again is not formal; **policy:** it does not,
  and the client resubmits if it wants.
- **Output** is an external effect of the Worker, kept once per `(executor, key)`; restore does not
  take it back (K4).

*Alternative:* Workers serve external requests themselves. Rejected: the outside world would
address a Worker, while K4 has it address an executor.

### 3.10 Initial configuration (formal)

The Engine accepts any valid `M0` (K5). `init` validates Foundation validity and initial names and
creates the store. The Core bootstrap `{u, Root}` is one such `M0`, built by the SDK in
Milestone 2.

### 3.11 Access control (choice)

Three credentials in the server: Workers, admin, one per exposed alias. They protect the API and
are not program contracts; Core's `H_admin` (C11.1) becomes the deployment's control of the `user`
alias credential.

### 3.12 Physical metadata is not state

Leases, offer bookkeeping, receipts, inbox and outbox, checkpoints and tokens are outside the DEM
state. No transition premise reads them. D7's "nothing else is state" holds for the model state.

## 4. Repository layout

```
entelia/
├── Cargo.toml                    # workspace
├── crates/
│   ├── entelia-engine/           # semantics; Store, Clock, Notifier contracts; store conformance suite
│   ├── entelia-store-sqlite/     # Store contract on SQLite
│   ├── entelia-server/           # composition root; HTTP APIs; leases; CLI
│   └── entelia-test-oracle/      # test-only literal formal reference; engine-vs-oracle tests
├── api/openapi.yaml              # the API contract, independent of the implementation
├── sdk/python/                   # src/entelia/{wire,codec,client,execution,program,worker}
├── tests/vectors/                # normative encoding vectors; formal runs as data
├── tests/system/                 # server + Python Workers end to end
├── examples/                     # reference Workers
└── docs/                         # overview, architecture, specification, spec/, plans/
```

Not split: a separate types crate (until a second Rust consumer exists); one crate per product.

## 5. Deferred

| Item | Decision |
|---|---|
| heterogeneous Worker pools | deferred; every Worker hosts every program in Milestone 1 |
| checkpoint interval, snapshot format | measured in Phase 5 |
| payload and view size limits | after performance and operational analysis |
| PostgreSQL and other backends, other transports, other SDKs | outside Milestone 1; the contracts allow them |
| Engine clustering or replication | excluded |
| formal verification of the Rust implementation | a long-term research goal, not planned; the architecture is not shaped for it |
