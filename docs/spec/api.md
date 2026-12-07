# API specification (Engine API, External API, admin plane)

**Status:** draft, input to Phase 3 — not approved. Implementation choices it uses are decided in
[`../architecture.md`](../architecture.md) §3 and only referenced here. **Formal baseline:** `entelia-formal` `v0.1.0`
(`9d3b2d1`). This document fixes how the interfaces of `cem.md` K4 and `core.md` C10 are
represented in this implementation. It adds no execution semantics: every operation below is a
DEM transition, a step of a local execution, or a program-level convention, and §11 maps each to
its formal source. Where this document and the formal specification differ, the formal
specification holds and this document is wrong.

Machine-readable form: [`../../api/openapi.yaml`](../../api/openapi.yaml).

## 1. Interfaces and planes

| Interface | Plane | Who uses it | Content |
|---|---|---|---|
| **Engine API** | control | Workers | acquire, commit (empty included), release; revoke and restore on the admin plane. Exactly the DEM transitions (D6); knows no type |
| **Executor SDK** | — | program authors | build local executions on a view; canonical names (K3.2); run the worker loop (K3) |
| **Channel interface** | logical | programs | the local steps of D3, inside a local execution |
| **External API** | logical | the outside world | input to and output from an *exposed executor* (K4, SEM S6) |
| **Admin plane** | control | operators | revoke, restore, exposure configuration, read-only inspection |
| **Core protocol** | logical | Core and developer programs | shared message encodings: registry and provider requests, answers, Stop, environment delivery (C3–C6) |

Creating, registering, discovering, connecting and ending executors are **not** Engine
operations. They are local executions of ordinary programs (K6). The Engine API has no
`create_executor`, `register`, `lookup`, `connect`, `stop`, `send` or `refresh_view`.

## 2. Wire model

All bodies are JSON. Byte strings are base64 (RFC 4648, standard alphabet, padded).

**Message** (`Msg`): an opaque byte string. Two messages are equal iff their bytes are equal. The
Engine never decodes a message. Encodings of program data are the SDK's (§9).

**Payload**: a finite multiset of messages (K2.1), the free commutative monoid.

```json
[{"msg": "<base64>", "count": 2}, {"msg": "<base64>", "count": 1}]
```

Canonical form: entries sorted by message bytes, distinct messages, `count ≥ 1`; `[]` is zero. The
Engine accepts any order and duplicates (they are summed) and always returns the canonical form.
There is no FIFO order and no pairing (C3.2).

**Channel name** (K3.1): `{"init": k}` for a channel of `M0` (`E0`), or `{"alloc": [x, n, i]}` for
the channel allocated at step `i` (1-based, counting every step of the execution) of the `n`-th
commit (0-based) under right `x`. In a local execution a fresh allocation may use any name not in
the view; the Engine realizes it as `(x, n, i)`. Using `(x, n, i)` locally is
**CanonicalNames** (K3.2), and then the name the program writes is the actual name.

**Endpoint**: `{"chan": <channel name>, "sign": "+" | "-"}`. The dual flips the sign.

**Executor handle** (`Cre`, E4.1): `"gen:<k>"` for an executor of `M0`, or `"at:<η>:<i>:<n>"` for
the executor spawned at step `n` of journal record `i` in generation `η`. It addresses an executor
on the control plane only. Programs never receive it: the view does not contain it (DEM D2, K1).

**Local view** (D2): what the Worker observes.

```json
{"data": <payload>, "endpoints": [{"ep": <endpoint>, "incoming": <payload>}]}
```

`incoming` of `p` is `h(p̄)`, what the owner of the dual wrote and nobody has read yet. Nothing else
is in the view: no identity, no generation, no other executor, no hidden endpoint.

**Local step** (D3). Premises and effects on the view `(d, O, h)`:

| JSON | Premise | Effect on the view |
|---|---|---|
| `{"op":"comp","data":P}` | — (ℓ is unrestricted, K2.2) | `d := P` |
| `{"op":"write","ep":p,"rest":R,"value":V}` | `p ∈ O`, `d = R + V` | `d := R`; if `p̄ ∈ O`, `incoming(p̄) += V` |
| `{"op":"read","ep":p,"rest":U,"value":V}` | `p ∈ O`, `incoming(p) = U + V` | `incoming(p) := U`; `d := d + V` |
| `{"op":"spawn","init":V,"chan":e,"sign":σ}` | `V ⊆ d`; `e` names no channel of `O` | `O += e^σ` (incoming 0); `d` unchanged; the child gets `e^-σ` and data `V` |
| `{"op":"dup","via":q,"chan":f,"sign":σ}` | `q ∈ O`; `f` names no channel of `O` | `O += f^σ`, and `f^-σ` too if `q̄ ∈ O` (incoming 0); else `f^-σ` goes to the owner of `q̄` |
| `{"op":"xfer","ep":p,"via":q}` | `p, q ∈ O` (`p = q` allowed) | `O -= p` unless `q̄ ∈ O`; `p` goes to the owner of `q̄` |
| `{"op":"close","chan":e}` | `e⁺, e⁻ ∈ O`, both incoming 0 | `O -= {e⁺, e⁻}` |
| `{"op":"term"}` | `O = ∅`; last step | the view ends |

A **local execution** is a list of steps, each legal on the view reached so far
(`LExec`). Under a right with commit number `n` it must also satisfy: if it contains `term`, then
`n = 0` and the observed view is **closed** (every endpoint's dual is in it) (`LExec_n`, D3). The
empty list `[]` is the **empty execution** (E12.3): "nothing to do on this context".

## 3. Engine API

The right of an executor is `(w, x, n, Λ, j)` (D1): Worker `w`, right identity `x`, `n` commits
applied under it, current view `Λ`, observation position `j`. A Worker identifies itself by a
string `w` of its choice.

### 3.1 Acquire — `POST /v1/engine/acquire`

`{worker, executor?, lease_ms?, wait_ms?}` → `{executor, right: x, n: 0, view: Λ, observed_at: j}`,
or `204` when nothing was offered within `wait_ms`.

- **Without `executor`** (the normal path): the Engine selects an executor by its offer policy
  (§4) and acquires it in the same transaction.
- **With `executor`**: premises (D6): the executor is live; it holds no right; it is
  **Executable**. Otherwise `409 not_executable` / `409 right_held` / `404 not_live`.

Either way the Engine chooses a fresh `x` (never issued before, restores included) and observes
the view: exactly D6 `acquire`.

### 3.2 Commit — `POST /v1/engine/commit`

`{executor, worker, right: x, n, steps, inputs?}` → `{n: n+1, view: Λ''}` or `{ended: true}`.

Premises (D6): the right is `(worker, x, n, …)` exactly; the executor is live; `steps` is an
`LExec_n` on the right's view. Then the Engine **realizes** the execution on the actual state
(D5): allocations get `(x, n, i)`; a read's actual residual is the local residual plus the
messages that arrived since observation; `dup`/`xfer` go to the *current* owner of the dual. It
appends one journal record and applies the result in one store transaction. The right advances
with the updated view (no arrival and no hidden endpoint enters it, D-V2), or ends with `term`.

- **Empty commit** (`steps = []`): appends a record carrying the right's view as the declared
  context (D12, `Rep`); changes no resource; the right advances to `n + 1`.
- **No other condition.** A legal `LExec_n` under a held right is always applied, whatever other
  executors committed since the observation (D-T at the DEM). A failure to realize a legal
  execution is an Engine defect, reported as `500 realization_failed`, never as a conflict.
- **Errors.** `422 illegal_step` with the step index and the failed premise; `409 stale_right`
  when the right is not `(worker, x, n)`. A stale-right error does **not** tell whether an earlier
  proposal was applied (a revoke, a new acquisition or a restore may have intervened): use §3.6.
- **Executable.** Never checked on commit (E12.3).
- `inputs`: External API inputs taken in by this execution (§6), marked in the same transaction.
  An id that is not pending for this executor never rejects the commit; it is returned in
  `inputs_ignored`.

### 3.3 Release — `POST /v1/engine/release`

`{executor, worker, right: x}` → `204`. Premise: the right is `(worker, x, …)`; else `409`. Ends
the activation without a record. The executor stays Executable unless its last record is an
empty one matching its context.

### 3.4 Leases and heartbeat — `POST /v1/engine/heartbeat`

`{worker, rights: [{executor, right}]}` → `{revoked: [...]}`. A right acquired with `lease_ms`
expires when not renewed; the server then performs **revoke** (D6). Leases are a mechanism that
realizes revoke, not semantics: an expired right is simply absent, and its Worker's later commit
is refused as stale (D-2).

### 3.5 Revoke and restore (admin plane)

- `POST /v1/admin/revoke` `{executor}` → `204`. Ends any right of the executor.
- `POST /v1/admin/restore` `{prefix: i}` with `0 ≤ i ≤ |J|` → `{generation: η+1, journal_length: i}`.
  Replays `M0` with the first `i` records, keeps them, increments the generation, ends every right,
  and keeps `Issued` (D6, E6). Records appended later carry the new generation. Who may restore is
  the deployment's access control, not a model notion (E6).

### 3.6 Outcome of a commit — `GET /v1/engine/commits/{x}/{n}`

→ `{status: "applied", record, generation, retained}` | `{status: "rolled_back", record, generation}`
| `{status: "not_applied", possible}`. Read from receipts written in each commit's transaction
(physical metadata, `architecture.md` §3.8). `not_applied` with `possible: false` is final: `x`
is no longer held and is never issued again, and `(x, n)` is applied at most once (D-3). A Worker
resubmits only when `possible` is true.

## 4. Executable and selection

`Executable` (E12.3) is computed from the journal: an executor is executable unless its last
record since its creation is empty and the context declared there equals its current context
`(d, O, incoming)`. A new executor is executable. Executable is a premise of acquire and nothing
else.

**Offers.** Acquire without `executor` offers one executor of `Executable_DEM` (executable, no
right held), by the policy of `architecture.md` §3.3: oldest first; an exposed executor only when
it has pending inputs, its context changed since its own last record, or its idle interval has
passed. The policy keeps E12's two contracts: only executable executors are offered, and every
executor that stays executable is eventually offered. It changes neither Executable nor the
premises of acquire.

`GET /v1/admin/executable` lists `Executable_DEM` for inspection.

**Placement.** The Worker decodes the type (K3 step 3). A Worker without a program for that type
releases the right without committing.

## 5. Executor SDK contract

The SDK produces the local executions of K3 step 5. The worker loop is K3:

1. acquire (the Engine offers an executor, §4);
2. take the view;
3. decode the type from the data (SEM dispatch; §9 encoding);
4. run that type's program;
5. produce a local execution (or `[]` when the program rests);
6. commit it;
7. continue with further commits on the updated view, or stop;
8. release.

To see messages that arrived after acquire, the Worker releases and acquires again (K4, D-V2).
Ending is two activations: hand back or close every endpoint, release; then commit `[..., term]`
as the first commit of a new activation from a closed view (K7).

The **low-level SDK** builds any `LExec_n`: it tracks the view through the steps, checks each
premise locally, and allocates with canonical names `(x, n, i)` by default. The **high-level SDK**
is the Standard Program Model (§10). Both are optional for a Worker; the Engine checks only
structural legality, not conformance to any program.

## 6. External API

The outside world owns no endpoint (K4). It reaches an executor the deployment **exposes** under
an alias. Exposure is configuration: `PUT /v1/admin/exposure/{alias}` `{executor}`.

- **Ingress.** `POST /v1/external/{alias}/inputs` `{input: <bytes>}` → `202 {id}`. The input waits
  in an inbox outside the model. The Worker holding the executor's right reads pending inputs with
  `GET /v1/engine/inputs?executor=&worker=&right=`, takes them in by `comp` (SEM S6), and names their ids
  in the commit's `inputs`. The commit and the marking are one transaction, so an inbox input is
  taken in by at most one applied commit of the physical run. Ids that are not pending are
  ignored, never a reason to reject the commit (`architecture.md` §3.9).
- **Acknowledgement.** `GET /v1/external/{alias}/inputs/{id}` → `pending`, `committed`
  (with record index and generation) or `rolled_back` (a restore removed that record). An
  acknowledgement confirms that a commit was applied, not that it is irreversible (K4). An input
  whose commit a restore removed is not offered again by the inbox — an implementation policy,
  not a formal requirement (`architecture.md` §3.9); the client may resubmit.
- **Egress.** Output is an external effect of the Worker:
  `POST /v1/engine/outputs` `{executor, right, key, output}`; the server keeps the first output per
  `(executor, key)`. The outside reads `GET /v1/external/{alias}/outputs?after=`. Outputs are not
  state; a restore does not take them back; a Worker that fails before posting may post again.
- **No exactly-once.** The marking records that an input id was listed by at most one applied
  commit. It does not prevent a local execution from repeating an input's effect, and it does not
  make a program's effects happen once. Programs that need that state it in their own contracts (K4,
  C3.7).

## 7. Admin plane and inspection

Read-only inspection (`GET /v1/admin/journal`, `/v1/admin/executors`, `/v1/admin/channels`) shows
the journal (generation, actor, realized steps, declared context of empty records), live
executors and channels. It is for operators and tests. It is **not** an observation for programs:
a program's input is its view (D-O).

**Access control** has three separate credentials: the worker plane, the admin plane, and each
external alias. They protect access to the API. They are not part of any program contract; for
the bootstrap, `H_admin` (C11.1) is the hypothesis that only the administrator holds the `user`
alias credential.

## 8. Initial configuration

An Engine is created with any valid `M0` (K5): executors with their data, channels named
`{"init": k}`, owners, empty payloads. The Engine knows nothing else about it. The Core bootstrap
(C7) is built by the SDK: `gen:0` = `u` with `⟨User, []⟩` owning `init:0⁺`, and `gen:1` = Root,
a Generic Registry with an empty table, `RegistryRef = Self`, owning `init:0⁻`; the alias `user`
is exposed for `gen:0`.

## 9. Core protocol (C3–C6) — Milestone 2 input

Programs that claim a Core contract use these encodings. They are fixed once, here (C3.5: the
Stop encoding is the protocol's, not each program's). The Engine never reads them.

**Encoding.** Deterministic CBOR over the restricted data model of `architecture.md` §3.7, with
normative vectors in `tests/vectors/`. This binds programs that claim the protocol; the Engine
never decodes or validates message bytes. The table writes values in JSON-like notation for reading;
an endpoint inside a message is the map `{"chan": …, "sign": "+"|"-"}` with the channel name as in
§2.

| Meaning | Message |
|---|---|
| typed state `⟨τ, s⟩` (SEM `dec`, K2.3) | `{"type": τ, "state": s}`, alone in the data (a singleton payload) |
| registry create `create(n, k)` | `{"core":"create","name":n,"kind":k}` |
| registry register `register(n, f)` | `{"core":"register","name":n,"ep":f}` |
| registry unregister `unregister(n)` | `{"core":"unregister","name":n}` |
| registry lookup `lookup(n)` | `{"core":"lookup","name":n}` |
| provisioning request | `{"core":"provision","request":r}`, `r` the provider's own request format |
| answer `ans(v) = (m, out)` (C3.4) | `{"core":"answer","request":m,"ok":[endpoints]}` or `{"core":"answer","request":m,"refused":true}` |
| Stop (C3.5) | `{"core":"stop"}` |
| environment delivery `env(d)` (C6.1) | `{"core":"env","ep":d}` |
| `RegistryRef` in program state (C6.0) | `{"self":true}`, `{"endpoint":e}`, `{"pending":h}`, or absent |

Requests may carry any further field, for example a requester's own `"tag"`, since payloads have
no order or pairing (C3.2). An answer contains the whole request message, which is what `ans`
maps it to. A conforming E3 requester writes exactly one `env` message on the handover channel
(C6.1, H2).

The reference programs (M7) are the User (C11.1), the Generic Registry `Registry[Allow, Prov, Res]`
(C5.1) with Root as its initial instance (`Allow_r` of C11.2.1, `Res = {init:0⁻}`, Self), and the
Generic Provider (C4.1), with E0–E3 (C6.1). They are ordinary programs: a developer could replace
any of them.

## 10. Programming SDK: the Standard Program Model (C9)

A program `P = (S, D, Init, T, H)` with `Admit`, handlers, transitions and `Rest`, translated
into a local execution exactly as C9.3:

- **rest**: `[]` when `Rest(Λ, x)`;
- **step**: intake `[read p u m, comp {⟨τ, enc(x_i)⟩}]` per admitted channel event, or
  `[comp {⟨τ, enc(x_i)⟩}]` per external event; then at most one transition fragment (no `read`;
  it prepares in the data what its writes consume and its spawns copy); then
  `[comp {⟨τ, enc(x')⟩}]` unless the fragment ends with `term`.

At least one handler step or a transition; a commit of neither is not a step. Handlers perform no
channel operation but their read. A program waiting for external input never rests. The SDK checks
these clauses structurally; P-1's view-agreement clause is the author's obligation (handlers,
transitions, `Admit` and `Rest` depend only on the view and state).

## 11. Correspondence

| This API | Formal | Lean |
|---|---|---|
| acquire | D6 `acquire` | `DStepL.acquire` |
| commit, non-empty | D6 `commit`, D5 realization, K3.1 names | `DStepL.commit`, `CStepL` |
| commit, `steps = []` | D6 empty commit, D12, E12.3 | `DStepL.commitEmpty` (its label is `commit` with `[]`) |
| release | D6 `release` | `DStepL.release` |
| revoke, lease expiry | D6 `revoke` | `DStepL.revoke` |
| restore | D6 `restore`, E6 | `DStepL.restore` |
| local steps | D3 | `LStep`, `LExec`, `LExecN` |
| view | D2 | `LView` |
| offers, executable listing | E12.3, E12.5 (selection, opportunity fairness), D12 | `Executable` (`Execution/Worker.lean`), acquire premise of `DStepL` |
| allocation names, canonical names | K3.1, K3.2 | `PNames`, `Canonical` (`CEM/Names.lean`) |
| external input, ack, output | K4, SEM S6 | — (outside the model) |
| commit outcome (receipts) | D-3, D6 `Issued` | — (outside the model) |
| Core messages | C3.4, C3.5, C4.1, C5.1, C6.1 | `Core/Contract/` |
| Standard Program Model | C9 | `Core/Program.lean` |

## 12. Deliberately absent

- Engine operations for management (create, register, discover, connect, stop, send): K6.
- A view refresh or a special long-lived right: K4.
- Engine interpretation of types or messages, including type routing: K4, C7.
- Optimistic-concurrency rejection of commits: D-T.
- Exactly-once external effects or requests: K4, C3.7.
- Authentication or authorization as a program contract: C3.4 (SEL's).
