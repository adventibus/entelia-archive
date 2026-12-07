# Semantic Differences from Baseline `c0bed1e`

Status: **CANDIDATE — PHASE D, revision 5**. The categories are kept strictly apart.
- A row in A is a *candidate correspondence* that Phase R must prove; none is claimed as proved.
- Rows in B are intended observable changes.
- Rows in C are new capabilities.

---

## A. Representational simplifications (candidate correspondences)

| Baseline | Revision 5 | Candidate correspondence |
|---|---|---|
| $I = X \times \mathbb{N}$, $\mathrm{owner}(i)$ | effect names; concretely $(x, n)$ with $\mathrm{req}$ (P §5) | identity on concrete names; `owner` renamed `req` |
| `Open(l, obs)` | effect placed at two executors | open ↔ placed (no `obs`, B-6) |
| `Pending` / `Ready` / `Finished` | effect absent; events queued or received | `Finished` ↔ absent and no queued event; no counterpart for `Pending`/`Ready` (B-5) |
| `MsgEv`, `ObsEv`, `CompEv` | events $(m, s, v)$ | payloads correspond; there is no completion event (B-5) |
| `RealizeOpen` | $\mathsf{new}$ (E §4) | same reply; R intermediates are not observable |
| `Settle`, `Cancel` | $\mathsf{send} ; \mathsf{return}$, $\mathsf{return}$ | same post-state for the requester's data |
| `Delivery : I ⇀ DispatchState` | `Delivery : E ⇀ DispatchState` | same carrier, aligned with `EventRef` ownership |
| Handler event consumption | **Receive** refined by React | same queue discipline per ref |

## B. Intentional semantic changes (observable)

| # | Change | Baseline | Revision 5 |
|---|---|---|---|
| B-1 | **Pairs only with fresh executors** | `Call(Existing(y))` | no action issues a pair to an existing executor; new adjacencies only by moving refs, which still allows shared services |
| B-2 | **Handover reach** | Forward to any live executor | only to $y$ with $x \sim y$; unknown, dead and unconnected targets are indistinguishable; separate non-root trees never connect (`O-3`) |
| B-3 | **Existence** | liveness by support from requesters | live while owning a ref; ends by returning all of them or by $\mathsf{kill}$; no cascade; whom to kill is policy |
| B-4 | **Order** | none | $\prec = R^+$ over current pipes; acyclicity and uniqueness are Valid conditions, and by E-5/E-6 fail only for a move to $\rho$ or a root `EventRef` moved away |
| B-5 | **No result object** | `Settle` outcomes, `Reflect`, `Consume` | the last datum is an ordinary event; joins keep queues; ending is observed through the view |
| B-6 | **No stored observation** | `obs` in `View` | $\mathrm{View} = (c, \mathrm{own})$ |
| B-7 | **No admission** | `Queued` → `Held` | ownership is placed atomically by the commit |
| B-8 | **React / Decide** | the Handler could propose effects (`R_h`) | React only transforms the context; only Decide proposes; handler-work restoration is the optional $A_h$ specialization |
| B-9 | **Per-ref FIFO** | one order per execution | FIFO per ref; refs are independent |
| B-10 | **Data across a move** | — | events stay with the owner at delivery time and are still received (React is total) |
| B-11 | **Bidirectional contract** | `in` request, `out` result | `in` covers everything sent to the performer, `out` everything sent back |
| B-12 | **Authorization** | checked by the Engine | Provider judgements instantiate the abstract admissibility; the `call` grant is removed |
| B-13 | **Sessions** | bound to an execution | $\subseteq \mathrm{ActorId}$; ingress only through Auth-bound executors |
| B-14 | **Kill** | killed subtree cancelled | only the killed executor ends; counterparts keep their queues |
| B-15 | **Dropping discards queues** | — | events still queued at a dropped executor are discarded |
| B-16 | **No default handling** | engine default for undeclared events | an ignored event is React's identity |

## C. New expressive capabilities

| # | Capability | Enabled by |
|---|---|---|
| C-1 | data both ways through one pipe | **Send** on either ref |
| C-2 | handing over the requesting side | **Move** of $e^+$ |
| C-3 | tail calls and refresh | $\mathsf{new} ; \mathsf{move} ; \mathsf{return}\ldots$ in one commit (T2) |
| C-4 | root signals to every live executor | the root connection |
| C-5 | concurrent user interactions without routing state | inherited attribution |
| C-6 | long-running executors without a pending request | life on the root connection |

## D. Guarantees not to be claimed as preserved without Phase R work

- calls to existing executors, the `call` grant, and Forward (B-1, B-2);
- settlement outcomes and their finality (B-5);
- liveness, collection and cascading cancellation (B-3, B-14, B-15);
- order across refs of one executor (B-9);
- Handler-proposed effects and default handling (B-8, B-16).
