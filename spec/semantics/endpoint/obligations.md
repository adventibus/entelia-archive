# Proof Obligations

Status: **CANDIDATE — PHASE D, revision 5**. **Nothing here is proved.** §1 lists the general laws of the calculus. §2–§5 list properties of particular layers. §6 lists the refinement obligations. Phase E discharges them.

---

## 1. General calculus laws (R)

| # | Law |
|---|---|
| R-1 | **WF preservation:** $\mathrm{WF}(M) \land M \xrightarrow{\alpha} M' \implies \mathrm{WF}(M')$ |
| R-2 | **Freshness:** $\mathsf{new}\,x$ and $\mathsf{issue}\,e$ introduce names not in $\mathrm{fn}(M)$ |
| R-3 | **Root origination:** executors and refs appear only by **New** and **Issue**, both at $\rho$; refs appear in complementary pairs |
| R-4 | **Conservation and linearity:** refs disappear only by **Join**, in complementary pairs; every ref has at most one location |
| R-5 | **Normal form:** $\rightsquigarrow$ terminates and is confluent; $\mathrm{NF}(\mathrm{NF}(M)) = \mathrm{NF}(M)$ |
| R-6 | **Communication preserves resources:** $\mathsf{send}$ is the identity on $M$ |
| R-7 | **Congruence:** $\equiv$ is preserved by every rule |

## 2. Execution Calculus (E)

| # | Property |
|---|---|
| E-1 | **WF and Valid preservation:** from $S_0$ every reachable $S$ is WF and Valid. Commits are Valid by premise; **Receive** leaves $M$ unchanged |
| E-2 | **Determinism:** $\mathsf{commit}(x, P)$ is deterministic up to the fresh names chosen; **Kill**'s moves commute |
| E-3 | **Locality:** no action of a commit applies to a co-located pair (from the **Send**, **Move** and **Kill** premises) |
| E-4 | **Root ownership:** in every reachable state $\mathrm{own}(\rho)$ consists of exactly one `EffectRef` $\mathrm{rc}(x)^+$ per $x \in \mathrm{live} \setminus \{\rho\}$, and nothing else |
| E-5 | **Forest:** $G_M$ is a forest in every reachable state (sketch below) |
| E-6 | **Acyclicity and uniqueness from E-4 and E-5:** for any accepted commit; the Valid checks fail only for a move to $\rho$ or a root `EventRef` moved to a non-root executor |
| E-7 | **Root connectivity:** holds on every reachable state; a root connection ends only by the child's return of $\mathrm{rc}^-$ or by $\mathsf{kill}$ |
| E-8 | **Event preservation:** $Q$ changes only by **Send** (append), **Receive** (head removal) and **Drop** (restriction); **Move** and **Join** keep it |
| E-9 | **Ending:** $x$ leaves $\mathrm{live}$ exactly when it owns nothing at the end of a commit |
| E-10 | **Atomicity:** a commit without a transition leaves $S$ unchanged |

**E-5 sketch.** The proof is an induction over actions; each preserves the forest property of $G$ on intermediate states.

| Action | Effect on $G$ |
|---|---|
| $\mathsf{new}$ by $x \ne \rho$ | adds a leaf $y$ and the edge $\{x, y\}$ |
| $\mathsf{new}$ by $\rho$ | adds an isolated vertex |
| $\mathsf{move}$ of the ref of $\{a, x\}$ to $y \notin \{a, \rho\}$ with $x \sim y$ | replaces $\{a, x\}$ by $\{a, y\}$. Removing $\{a, x\}$ separates $a$ from $x$; $y$ is still joined to $x$ by $\{x, y\} \ne \{a, x\}$, so $\{a, y\}$ reconnects the two parts. $\{a, y\}$ was not an edge already, since that would close the cycle $a, x, y$ |
| $\mathsf{move}$ to $\rho$, return, $\mathsf{kill}$, $\mathrm{NF}$ | remove edges or isolated vertices |

$\rho$'s refs never move, so no action connects two trees.

## 3. Local Semantics (L)

| # | Property |
|---|---|
| L-1 | **WF preservation:** $\mathrm{dom}(L) = \mathrm{live}(M)$ is preserved |
| L-2 | **Contract chain:** under (Adm-C), every event in $Q(x, e^\sigma)$ satisfies the contract of the pipe at the time it was sent. The performer contracts along successive moves of $e^-$ are related by $\mathrm{Compatible}$ |

## 4. Agent Calculus (A)

| # | Property |
|---|---|
| A-1 | **Reception progress:** if $Q(x, r) \ne \varnothing$, an **L-Receive** step of $x$ exists (React totality) |
| A-2 | **Decide consumes nothing; React proposes nothing:** by construction of $\delta_s$ |
| A-3 | **$A_h$ restoration:** every reachable control state of an $A_h$ executor is $\mathrm{run}(k)$, or $\mathrm{handling}(h, k)$ with $k$ the state in which the work was designated |

## 5. Provider and Runtime (P)

| # | Property |
|---|---|
| P-1 | **Adm laws:** the instantiated judgement satisfies (Adm-R) and (Adm-C) |
| P-2 | **Allocation:** history-fresh names are state-fresh; no name is reused |
| P-3 | **Delivery alignment** is preserved; `Kill` and return remove entries |
| P-4 | **Fencing and `rev`:** a `ProviderCommit` is accepted only on the snapshot it was computed from |
| P-5 | **Recovery:** preserves $(S, L, \mathrm{Auth}, N)$ |
| P-6 | **Termination of evaluation:** each evaluation of React and Decide by a realization terminates |

## 6. Refinement obligations

Each abstraction map must satisfy, for every reachable concrete state $s$:

$$s \xrightarrow{\ell} s' \implies \pi(s) \xRightarrow{\pi(\ell)} \pi(s') \qquad\text{and}\qquad \pi(\mathit{init}) = \mathit{init}$$

Here $\Rightarrow$ is a sequence of abstract steps with the mapped labels; an empty sequence is a stutter.

| # | Map | Obligation |
|---|---|---|
| O-ER | $\pi_R : S \mapsto M$ | every commit expands to the R-sequence of E §9 between WF configurations; **Receive** stutters |
| O-LE | $\pi_E : (S, L) \mapsto S$ | **L-Receive** ↦ **Receive**; **L-Step** ↦ **Commit** of the erased proposal |
| O-AL | $\pi_L$ | $\delta_s$ of A §2 is a local specification; agent steps are L steps |
| O-PL | $\pi_P$ | the table of P §9; refused and runtime-only transitions stutter |

**Law preservation.** With O-ER, O-LE, O-AL and O-PL:
- every law of §1 holds of $\pi_R \circ \pi_E \circ \pi_L \circ \pi_P$ images of reachable runtime states;
- every property of §2 holds of $\pi_E \circ \cdots$ images, and so on.

Each specialization may only remove behaviour (stronger premises, history-based freshness) or add state that the map forgets; it never adds an abstract transition.
