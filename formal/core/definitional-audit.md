# Definitional completeness audit (Core v3)

**Question.** Does each guarantee Entelia promises have a definition that can express it, an invariant that states it, and a
theorem that proves it? A proof is only as complete as the definitions it is about. If `Valid` leaves a guarantee out,
proving `Valid` preserved says nothing about that guarantee, and Lean and Rust can agree on the same omission.

**Method.**
1. An independent model extracted every guarantee from the white paper (§3–§18, §25) and the Core semantics, without
   reading the Lean or TLA⁺. The result is [`guarantees.md`](guarantees.md): 177 rows.
2. Each row is classified below against the Lean model (`formal/lean/Entelia/Model`, `Core/Core.lean`).
3. A missing guarantee is fixed at the **definition** (state space, objects, relations), then in the invariant and the
   theorems, and only then in the oracle, the kernel, the engine and the SDKs.

**Grades.**

| Grade | Meaning |
|---|---|
| `PROVED` | definition, invariant and theorem exist; see [`../property-map.md`](../property-map.md) |
| `DEF-GAP` | the definitions cannot express the guarantee; the model must be extended |
| `INV-GAP` | the definitions express it, but `Valid` or the step guards do not require it |
| `IMPL-GAP` | the model has it; the oracle, kernel or driver checks less |
| `CONTRACT` | an implementation contract outside the logical state (store, protocol, provider), stated and tested, not proved |
| `ASSUMPTION` | a boundary on the external world or on hosts: stated, not provable |

---

## 1. Classification

### Execution and agents (G-exec, G-prog)

| Rows | Grade | Where |
|---|---|---|
| exec-1, 2, 3, 4, 5, 7, 10, 11, 12, 13, 14, 17, 18, 19, 20 | `PROVED` | `act_reach`, `core_global_validity`, conservation, authority, `management_keeps_execution`, lifecycle, M21 |
| exec-6, 8, 9 | `PROVED` | `create` and the creation step of `Act` project to `spawn`; C2 by construction |
| exec-15 | `PROVED` (Lean) / `IMPL-GAP` (driver: a native's spawn bypassed `ChildrenOK`; fixed in this audit) | `ChildrenOK` in `CoreStep.step` |
| exec-16 typed rejections | `DEF-GAP` **D11** | steps are relations; a refusal has no reason |
| exec-21 | `PROVED` | `Program.init` is a value |
| prog-1, 13 | `DEF-GAP` **D5** | `Prog : Env → Program` is any function; nothing ties it to the registered implementation |
| prog-2, 3, 5, 6, 7, 8, 11, 12, 18 | `PROVED` | `Commit`, `Handle`, `commit_atomic`, `rest_no_commit`, `View`, isolation |
| prog-9, 15 (state graph and data schema checked by the engine) | `DEF-GAP` **D6** | `Rt`/`Rh` are fields of `Program` (host side); the definition does not carry the graph, so the engine cannot check it |
| prog-14, 16, 23 | `PROVED` | resource safety for every proposal |
| prog-17 | `CONTRACT` | SDK vectors (`spec/sdk/vectors`) |
| prog-4, 10, 19 | `CONTRACT` | SDK semantics |
| prog-20, 21, 22 | `ASSUMPTION` | determinism, host honesty |

### Registry and definitions (G-reg)

| Rows | Grade | Where |
|---|---|---|
| reg-1, 2 | `PROVED` | `Valid.hist`, `register` guard |
| reg-3, 5, 15, 18 meaning of a key never changes | `DEF-GAP` **D1** | `Def` carries `defHash` and `implHash` as free fields. Re-registering a key with the same two numbers but a different kind, schema or imports is accepted, so the meaning of a key *can* change |
| reg-4 registration validates the definition | `DEF-GAP` **D1** | no well-formedness predicate on `Def` |
| reg-7 registration requires authority | `DEF-GAP` **D9** | management steps have no principal |
| reg-8, 9, 11, 16, ret-6 | `PROVED` | `deprecate`, `retire` guard (no environment names the key) |
| reg-10, 14 | `PROVED` | `Valid.envKey`, `env_stable` |
| reg-12, 13, 17, 19 | `PROVED` / by construction | |
| reg-6 discovery never overwrites | follows from **D1** | |

### Environment and linking (G-link)

| Rows | Grade | Where |
|---|---|---|
| link-1, 2, 7, 8, 13, 14, 20 | `PROVED` | `env_stable`, `envAll`, `created_linked`, atomic `create` |
| link-3, 5 every bound target published and interface-compatible | `DEF-GAP` **D2** | `LinkOK` checks `published` and the interface only for imports. A slot declares a name and a cardinality but no interface, so a slot accepts any definition, and an unpublished one |
| link-4 | `PROVED` | `LinkOK` |
| link-9, 10 | `PROVED` | `childEnv` (scope inherited, capabilities narrowed) |
| link-11, 12 | `PROVED` | invoke through a binding, else the batch is refused |
| link-6, 17, 18, 19 | `PROVED` / by construction | |
| link-15, 16 | `CONTRACT` | preview is the pure reducer on a copy |

### Configuration (G-cfg)

| Rows | Grade | Where |
|---|---|---|
| cfg-1 every resolved configuration validates against the schema | `DEF-GAP` **D3** | `schema : List Nat` (keys only). No value types, no required keys, and no rule for duplicate keys; resolution is list concatenation |
| cfg-3 resolution order | `DEF-GAP` **D3** | |
| cfg-2, 4, 5, 6 | `PROVED` | environment frozen; `env_stable` |
| cfg-7 runtime metadata not program-writable | `PROVED` | assignments and epochs are outside `AState` |
| cfg-8 one schema system | `CONTRACT` | `spec/types` |
| cfg-9, sched-2, 3, 4 resource policy fixed at creation and enforced | `DEF-GAP` **D10** | no policy in `Env`; the execution limit changes which spawns succeed, so it is logical |
| sec-8 agents never hold secrets | `DEF-GAP` **D3** | configuration values have no secrecy class |

### Authority (G-sec)

| Rows | Grade | Where |
|---|---|---|
| sec-1, 3 | `PROVED` | `capsTree`, `restrict` only narrows |
| sec-2 caps = request ∩ creator ∩ scope | `PROVED` for request ∩ creator | the scope carries no capabilities in 0.0.2; recorded |
| sec-4, 6, 7, 13 management authority | `DEF-GAP` **D9** | management steps take no principal |
| sec-5, 10, 14 | `PROVED` / by construction | separate relations |
| sec-9, 11, 12 | `CONTRACT` / `ASSUMPTION` | secrets and providers |

### Assignment and workers (G-disp)

| Rows | Grade | Where |
|---|---|---|
| disp-1, 3, 4, 5, 10, 12 | `PROVED` | `assignOK`, `afterAssign` |
| disp-6, 7 fencing of every report | `PROVED` in Lean (`Act.native x w ep` premise); `IMPL-GAP` in oracle and kernel (they checked "has an assignment", not the reporter's `(w, ep)`); fixed in this audit |
| disp-2 requirements ⊆ worker capabilities | `DEF-GAP` **D7** | `Worker` has `offers` only |
| disp-8, 9 | `PROVED` / liveness `PROVED` under fairness | `recover` |
| disp-11, 13, 14, 15, 16 | `CONTRACT` / `ASSUMPTION` | data fencing, routing, failure policy |

### Workspace and data (G-data)

| Rows | Grade | Where |
|---|---|---|
| data-1 W_grant = W_scope ∩ W_caller ∩ W_binding ∩ W_target | `DEF-GAP` **D8** (W_binding only) | `childEnv` gives scope ∩ caller ∩ target; a binding cannot narrow data |
| data-2, 3, 4, 5 | `PROVED` | `dataTree`, `grantsOK`, grants dropped at the end, revoked on assign |
| data-10, 11 objects immutable | `PROVED` | `publishObject` only when absent |
| data-6, 7, 8, 9, 12, 13, 14 | `CONTRACT` / `ASSUMPTION` | providers, workspace interface |

### Objects and retention (G-ret)

| Rows | Grade | Where |
|---|---|---|
| ret-1 every object referenced from Σ exists | `DEF-GAP` **D4** | `Valid.retained` speaks of a `holders` list that no step relates to the values in Σ. "Referenced" is not defined: no function extracts the ObjectRefs of contexts, event bodies, Ready values, intents or configuration |
| ret-2 retain = number of references | `DEF-GAP` **D4** | |
| ret-3 gc only when unreferenced | `DEF-GAP` **D4** | `gc` checks holders only |
| ret-4 | follows from **D4** | |
| ret-5 a deleted receipt never lets an id commit again | `PROVED` for execution requests (`n = ctr`); `DEF-GAP` **D9** for management operations (no ids) |
| ret-7, 8, 9 | `CONTRACT` | retention operations |

### Durability, concurrency, events, scheduling

| Rows | Grade | Where |
|---|---|---|
| dur-1, 2, 3, 4, 8, 9, 10, 11 | `PROVED` (abstract store, T5, T6) / `CONTRACT` (concrete stores) | |
| dur-4 for management operations | `DEF-GAP` **D9** | a retried `assign` takes a second epoch |
| dur-5, 6, 7, 12 | `CONTRACT` | |
| conc-1 the commit compares the whole current view | `PROVED` in Lean (`Commit` on `a.view x`); `IMPL-GAP` in the reference driver and the first Rust Core (revision only, or nothing); fixed in this audit |
| conc-2 … 6 | `PROVED` / `CONTRACT` | |
| conc-7 | `CONTRACT` (SDK) | |
| ev-1 … 7 | `PROVED` (logical stream = events) / `CONTRACT` | |
| sched-1, 5, 6 | `PROVED` (liveness under fairness) / by construction | |

---

## 2. The definitional gaps and their fixes

Each fix changes the **state space or the objects first**. The invariant follows from the guarantee, not from the
operations.

**D1 — Definitions are content, and a key never changes meaning.**
- `Def` becomes `(iface : Iface, impl : Impl)`: the public interface (kind, requires, imports, slots, schema, defaults,
  links, data, state graph) and the implementation identity.
- `defHash := H_I iface` and `implHash := H_M impl` are **functions of the content**, not fields. The hash functions are
  parameters of the Core, with injectivity as the stated assumption (collision resistance).
- `WF d` is the registration-validity predicate: imports and slots are distinct names, schema keys are distinct, the
  defaults type-check, and the state graph's states are declared.
- **Theorem `key_meaning_stable`:** if `defs k = some d` at one point of a run and `defs k = some d'` later, then
  `d = d'`.
- Production: `H` is SHA-256 over canonical JSON (`spec/types`).

**D2 — Every binding is typed.**
- A slot declares `(name, cardinality, accepts)`, where `accepts` is `any` or a list of interface hashes. Both cases
  are written explicitly.
- `LinkOK` requires, for **every** binding, a published target whose interface the import or slot accepts.

**D3 — Configuration has types, required keys and one resolution function.**
- `schema : List (key × Ty × required × secret)`. `typeOK : Ty → V → Bool` is a parameter, like `keyOf`.
- `resolve overrides defaults` is a function: overrides first, then defaults, with one value per key.
- `ConfigOK` requires:
  - every key is declared;
  - every value type-checks;
  - every required key is present;
  - there are no duplicate keys among the overrides;
  - an **agent** definition declares no `secret` key (sec-8).

**D4 — ObjectRefs are extracted from the state.**
- `refsOf : V → List ObjId` is a parameter, and `refsS`/`refsD` cover agent contexts.
- `Refs(Σ)` is the union of the references found in every inbox body, every `pout` value (live or ready), every
  intent, every agent context, every environment configuration value, plus the explicit holders (external pins).
- **Invariant `refsExist`:** every `o ∈ Refs(Σ)` exists.
- **Guards:**
  - every step that introduces a value (a request body, a resolve or end value, a commit's context, a creation's
    configuration) may only reference existing objects;
  - `gc o` requires `o ∉ Refs(Σ)`.
- `retain o` is **defined** as the number of occurrences of `o` in `Refs(Σ)`, not stored.

**D5 — Program identity.**
- `Prog` factors through the environment's program identity: `Prog e = progOf e.implHash e.config e.bindings`.
- Every agent operation names the program that evaluated it. The kernel checks that name against the environment
  (`programOK`).

**D6 — The state graph and the data schema belong to the definition.**
- The interface carries the edges for transitions and for handlers, and the data schema per state.
- `Commit` and `Handle` require the new state to be an edge of the graph (or unchanged), and the data to type-check
  for the new state. This is checked by the kernel from the definition, no longer by the host's `Rt`.

**D7 — Worker requirements.** `Worker = (offers, provides)` and the interface declares `needs`. `assign` requires
`needs ⊆ provides`.

**D8 — Data access per binding.** A binding may narrow data access: `(name, target, data)`, with
`childEnv.data = target.data ∩ parent.data ∩ binding.data`.

**D9 — Management operations have a principal, an authority and an id.**
- Every Core management step is `(p, n, op)`, guarded by `mrights p op` and by `n = mctr p` (the same idempotency
  rule as execution requests).
- **Theorem `management_retry_creates_nothing`:** retrying a management operation changes nothing.

**D10 — Resource policy.**
- `Env.policy` is fixed at creation and narrows toward the leaves like capabilities. It holds the execution limit
  (live children).
- A spawn beyond the limit is not refused. It **fails as a request** (`Ready(Failed)`), the same rule as a send that
  cannot be registered (sched-3), so conservation is unchanged.
- Budgets and rates are scheduling (`CONTRACT`): they delay but do not change outcomes.

**D11 — Typed rejections.**
- `Reason = invalid | conflict | unknown | forbidden | in_use | stale | not_dispatchable`.
- Every guarded operation is defined as `Except Reason State` over named guard conditions, and the relation is its
  graph.
- **Theorem:** the operation refuses with reason `r` exactly when the named guard fails.

---

## 3. Order of work

1. Extend `Core.lean` with D1–D11: the definitions first, then `Valid` (adding `refsExist`, `wfDefs`,
   `configTyped`, `bindingsTyped`, `policyTree`), then the step guards, then re-proving `valid_step`, `act_reach`,
   `env_stable` and `created_linked`, plus the new theorems `key_meaning_stable` and
   `management_retry_creates_nothing`.
2. Re-derive the executable Core oracle from the new definitions (`CoreLib.lean`), with soundness theorems for every
   decider.
3. Port the changes to the Rust Core, extend the differential generators to reach every new guard, and plant one
   mutant per new guard.
4. Align the reference driver, the protocol and the SDK specification. Then continue with the store, the engine, the
   SDKs and the standard library on these definitions.

Execution-model guarantees (v2.4/v2.5) are unchanged: every fix above is a Core definition or a Core guard, and every
Core step still projects to an execution step.
