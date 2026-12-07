# P — Provider and Runtime Semantics

Status: **CANDIDATE — PHASE D, revision 5** (not normative). Layer 5 refines $A$/$L$ through $\pi_P$ (§9). All concrete authorization, registry, allocation and runtime state lives here.

It replaces, on approval, the deltas formerly given against the approved D1.4–D1.6 and D2. Unchanged from the approved documents and not repeated:
- **Registry** (D1.4): `DefKey`, immutable Definitions, `Interface × Implementation`, `Consistent_p`, `RegStatus`, retirement, `InUse`.
- **Composition** (D1.5): ceilings and meet, attenuation, scopes, `Restrict`, `Link`, `BuildEnv`, frozen environments, non-amplifying delegation.
- **Runtime** (D1.6): objects, pins, GC, workers, assignment, epochs, fencing, `EffectPolicy`, receipts and `S3-b` replay, durable store.
- **Domains** (D1.1 §2–§4): Value, Schema, References.

---

## 1. Providers

$$\mathrm{Provider}_p \mapsto \{\mathrm{Spec}_s\}$$

| Provider | Specifications |
|---|---|
| Agent | Agent specifications ($A$) |
| Effect | **React** records an incoming request; dispatch is runtime (§6). Worker progress is $\mathsf{step}$ with $[\mathsf{send}\ e^-\ v]$; worker result is $\mathsf{step}$ with $[\mathsf{send}\ e^-\ v ; \mathsf{return}\ e^-]$ |
| Auth | issues, interprets and verifies authorizations and sessions (§3, §4); user interaction is an ordinary Auth Definition |
| Bootstrap | $s_\rho$: receives on root connections; creates the first executors; sends signals; chooses whom to $\mathsf{kill}$ (policy) |

## 2. Registry refinement of specifications

A Definition realizes a specification:
- `CallContract` $(\mathrm{in}, \mathrm{out})$ gives $\mathrm{Contract}_s$. `in` governs everything sent to the performer, root signals included; `out` governs everything it sends back.
- `BuildEnv` with its relational `Link` choices gives $\mathrm{Init}_s$.

The $t$ in $\mathsf{new}(y, e : t)$ is a `DefKey`, reached by typed authorization or by a frozen binding of the requester.

## 3. Authorization and the admissibility judgement

**State:** $\mathrm{Auth} : \mathcal{X} \rightharpoonup (\mathrm{issuer}, \mathrm{attribution}, \mathrm{rights})$, with $\mathrm{Attribution} ::= \mathrm{System} \mid \mathrm{User}(a)$.

| Role around $y$'s birth | Meaning |
|---|---|
| requester | the executor $x$ performing $\mathsf{new}$; provenance only (§5) |
| creator | $\rho$; not recorded |
| authorization issuer | part of $\mathrm{Auth}(y)$; `System`, or for `User(a)` the Auth authority that authenticated $a$ |

**Derivation:** a child keeps its requester's issuer and attribution and attenuates the rights. Only an authorized Auth-bound executor may create with attribution `User(a)`, and only while $a \in \mathrm{Sessions}$. $\rho$ is `System`. A move never changes anyone's authorization.

**Instantiation of $S \vdash x \triangleright a$:** the conjunction of the Provider runtime judgements $\mathrm{Authorize}_p$ concerned, **valid for the current commit**. How validity is established (`rev`/fencing, or a version witness) is an implementation choice.

| Action | Judgement includes |
|---|---|
| $\mathsf{new}(y, e : t)$ | $\mathrm{Authorize}$ for $t$; `BuildEnv` succeeds; attribution rule above |
| $\mathsf{send}\ r\ v$ | (Adm-C) |
| $\mathsf{move}\ r\ y$, not a return | the new owner may hold $r$; the counterpart's Provider accepts $y$ (at least (Adm-C)); $r$ is not a dispatched obligation (§6) |
| $\mathsf{return}\ r$ | nothing beyond ownership, so (Adm-R) holds |
| $\mathsf{kill}\ y$ | $x = \rho$, a `kill` grant, or $\mathrm{Authorize}$; $\mathsf{Delivery}$ does not block |

The `call` grant is removed; `kill` and `restrict` remain. Knowing a name confers nothing. Order and authority are independent: $\mathrm{Valid}$ decides structure, the judgement decides permission.

## 4. Sessions and external ingress

$\mathrm{Sessions} \subseteq_{\mathrm{fin}} \mathrm{ActorId}$. `Authenticate(x, a)` and `RevokeSession(a)` change only this set.

A request $(a, \mathrm{reqId}, x, P)$ is authenticated iff $a \in \mathrm{Sessions}$, $x$ is Auth-bound and $\mathrm{Auth}(x)$ is attributed `User(a)`. It is then realized as a $\mathsf{step}$ of $x$.

## 5. Allocation and provenance

This refines $E$'s fresh names into concrete identities:
$$\mathcal{X} \supseteq \mathbb{N}^*, \quad \rho = [], \quad y := x \mathbin{+\!+} [N(x)], \quad e := (x, n), \quad m \text{ from } \mathrm{evN}$$

- **Allocation history** $N$, $\mathrm{Born} := \mathrm{dom}(N)$: numbers are never reused, so a dead name is never reborn.
- **Provenance:** $\mathrm{parent}(y)$ and $\mathrm{req}(e)$ name the requester.
- A name fresh with respect to the history is fresh with respect to the current state, so this refines $E$'s freshness.

## 6. Runtime

| Item | Content |
|---|---|
| **`ProviderCommit(w, x, ep, snapRev, mode)`** | $\mathrm{mode} ::= \mathrm{Receive}(r, m, c') \mid \mathrm{Step}(c', P)$. `Receive`: $m$ is the head of $Q(x, r)$; realizes **L-Receive** with $c'$. `Step`: realizes **L-Step**. Both check fencing, `snapRev` and context typing |
| **`rev(x)`** | advances iff $\mathrm{View}_x$ changed or an event was received from $Q(x, \cdot)$ |
| **`Delivery`** | $\mathcal{E} \rightharpoonup \mathrm{DispatchState}$, aligned with $e^-$ ownership. A dispatched obligation cannot be moved, except by return; `Kill` is not blocked and removes the entry. Logical termination ($\mathsf{kill}$) and physical termination of work are distinct |
| **Retention roots** | every event in $Q$, including queues of moved or joined refs; contexts; frozen configurations; replayable replies |
| **Recovery** | $S$, $L$, $\mathrm{Auth}$ and $N$ are persisted atomically with each commit. Replay never re-executes and never authorizes a second dispatch |
| **Refusal reasons** | unknown, dead or unconnected target, or a negative judgement → `forbidden`; result not Valid, ref not owned, or restoration violated ($A_h$) → `invalid`; dispatched obligation → `conflict`; snapshot or fence mismatch → `stale` |

## 7. Creation failure

**In $E$:** a creation that is not admissible has no transition. The resource level has no failed creation, only a commit that does not happen.

**In $P$, open (`O-2`):** what is observable, kept apart from the resource-level result.

| Option | Allocation history | Reply to the requester |
|---|---|---|
| (a) refusal only | not advanced | the refusal reason (`forbidden`) |
| (b) recorded failure | advanced: the names are consumed and never reused | a failure reply |

Both are refinements of $E$, because $E$'s freshness does not depend on history. Under (b), the runtime step projects to an $E$ stutter.

## 8. Operations outside the calculus

- **Unchanged:** `Register`, `Publish`, `Deprecate`, `Retire`, `Preview`, `CreateScope`, `Restrict`, `PutObject`, `PinObject`, `UnpinObject`, `GCObject`, `AccessObject`, `RegisterWorker`, `DisconnectWorker`, `AssignWorker`, `ReleaseAssignment`, `BeginExternalDispatch`, `RecoverCrash`.
- **Restricted:** `GrantAccess`/`RevokeAccess` now cover `kill` and `restrict` only.
- **`RevokeScope(s)`:** removes $s$, then one commit of $\mathsf{kill}$ for each live executor in $s$.
- **Not operations:** `Call(Existing)`, `Forward`, `Resolve`, `Withdraw`, `Consume`, `Reflect`, `EngineDefault`.

## 9. Abstraction map to L

$\pi_P$ forgets $\mathrm{Auth}$, $\mathrm{Sessions}$, the Registry, $N$, `Delivery`, `rev`, workers and receipts, and keeps $(S, L)$. Concrete names are names of $\mathcal{X}$, $\mathcal{E}$, $\mathcal{M}$.

| P transition | L image |
|---|---|
| `ProviderCommit … Receive` accepted | **L-Receive** |
| `ProviderCommit … Step`, external ingress, Bootstrap step accepted | **L-Step** |
| refusal, `stale`, Registry, data and worker operations, sessions, failure record under `O-2` (b) | stutter |
