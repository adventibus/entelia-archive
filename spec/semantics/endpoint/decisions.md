# Decisions

Status: **CANDIDATE — PHASE D, revision 5**. Part A: decisions directed by the designer for revision 5. Part B: choices made by the agent to complete the definitions, pending review. Part C: open decisions. Part D: what became of revision 4's decisions.

---

## Part A — Designer-directed (revision 5)

| # | Decision | Where |
|---|---|---|
| D-1 | **Layers:** Resource Calculus (R) → Execution Calculus (E) → Local Semantics (L) → Agent Calculus (A) → Provider and Runtime Semantics (P). Each refines the previous one through an abstraction map with transition-preservation obligations. The guiding aim is mathematical minimality | README; obligations §6 |
| D-2 | **R is minimal:** opaque executors; configurations, $\equiv$, New, Issue, Move, Send, Join, Drop | R |
| D-3 | **Creation** is an E composition of R transitions; issuance happens only inside it | E §4, §9 |
| D-4 | **Return and Kill are derived:** return is a move to the complement's owner; kill is a composition of moves. There is no kill-specific reduction point; re-use of a reunited pair is excluded by the Send/Move premises (complement at another executor) | E §4, §8; T8 |
| D-5 | **Receive** is the E reception rule; React refines it; there is no Consume action | E §7; A §1 |
| D-6 | **Fresh-name binding** in compositions ($\mathsf{new}(y, e) ; P$); no hierarchical identities or counters in the calculus; allocation and provenance are in P | E §3; P §5 |
| D-7 | **Root ownership:** no action moves a ref owned by $\rho$; initial placement is internal to creation; a root connection ends by the child's return or by $\mathsf{kill}$ | E §4, §8 |
| D-8 | **L** is an abstract relational computation contract | L |
| D-9 | **React / Decide;** React is total, including retained events; ignoring is the identity; there is no `EngineDefault` | A |
| D-10 | **Authorization** is in P; E has only the abstract admissibility judgement | E §2; P §3 |
| D-11 | **Creation failure:** the resource-level result (no transition) is kept apart from observable replies and allocation history; the policy is open in P | P §7; `O-2` |
| D-12 | **Derived notions:** pipes, ownership, order, forest, liveness and effect facts are functions of $M$ | R §4 |
| D-13 | **Restoration** belongs to the specialization $A_h$ | A §4 |
| D-14 | **Name:** *Entelia — a linear resource calculus*. This is a description, not a claim of equivalence with any formal system of linear logic | README |

## Part B — Agent choices, pending review

| # | Choice | Reason / alternative |
|---|---|---|
| B-1 | **Law (Adm-R):** every return is admissible | otherwise an executor could be unable to end; the alternative is a premise-free return rule, which would be a second rule |
| B-2 | **Send and Move need the complement at another executor** | needed for D-4; it reinstates revision 3's inertness of co-located pairs, which is harmless now because creation is atomic in E |
| B-3 | **Acyclicity, uniqueness and root connectivity stay Valid conditions** | they refuse a move to $\rho$ and a root `EventRef` moved away without extra rules; the alternative is explicit premises plus dropping the conditions |
| B-4 | **$\mathsf{new}$ carries no data;** the first event is a $\mathsf{send}$ composed after it | minimal; P may require an initial `send` by contract |
| B-5 | **$\mathrm{Init}_s \subseteq C_s$** in the specification | needed to give a created executor a context; relational to match `BuildEnv`/`Link` |
| B-6 | **Message names $m$ are kept in events** | as in the designer's draft; E needs them only for distinctness, P for exact-head staleness |
| B-7 | **E freshness is relative to the current state;** P never reuses names | minimal; dead permanence is a P property (P-2) |
| B-8 | **A pipe's contract is derived** from the spec of its `EventRef` owner; (Adm-C) | the contract needs no stored state |
| B-9 | **On a $\mathsf{recv}$ input, $\delta_s$ outputs the empty proposal** | E has no atomic receive-and-commit; the alternative is to add one |

## Part C — Open decisions

### O-1 — Nesting of handler work ($A_h$)

May React designate further work while in $\mathrm{handling}(h, k)$?

| Option | Outcome |
|---|---|
| (a) no | one level |
| (b) a stack of return states | arbitrary nesting; restoration per level |
| (c) replace $h$ and keep $k$ | no stack |

### O-2 — Observable creation failure (P)

| Option | Outcome |
|---|---|
| (a) refusal only | nothing allocated |
| (b) recorded failure | names consumed; failure reply |

The resource-level result is fixed: there is no transition.

### O-3 — Connecting different non-root trees

By E-5, separate trees never connect. The designer noted that this restriction may stay.

### O-4 — Telling normal and forced endings apart

To be revisited only when a requirement appears.

## Part D — Revision 4 decisions

| Revision 4 | Revision 5 |
|---|---|
| A-1 state $(X, \mathrm{loc}, Q, C, A)$ | split: $M$ (R), $Q$ (E), $L$ (L), $\mathrm{Auth}$ (P) |
| A-2 conditions on the commit result | kept (E §7) |
| A-3 creation order | gone: creation is atomic in E; the order exists only in the R expansion |
| A-4 one event kind | kept |
| A-5 Handler / Transition | React / Decide (D-9) |
| A-6 reach by $\mathrm{Conn}$ | $x \sim y$ (E **Move**) |
| A-7, A-13 root refs | D-7; the transient creation pipe no longer exists in E |
| A-8, A-17 Kill per identity | **Kill** moves only refs whose complement is elsewhere |
| A-9 dropping discards queues | kept |
| A-10 indistinguishable targets | kept (P §6) |
| A-11 logical vs physical termination | kept (P §6) |
| A-12 pairs only at creation | kept (D-3) |
| A-14 Kill joins | **withdrawn** (D-4); re-use is still excluded |
| A-15 Handler takes the Ref | React's signature |
| A-16 requester / creator / issuer | P §3 |
| A-18 forest theorem | E-5 |
| A-19 per-step creation failure | gone in E (atomic creation); observable failure is `O-2` |
