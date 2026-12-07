# E — Execution Calculus

Status: **CANDIDATE — PHASE D, revision 5** (not normative). Layer 2: $\mathcal{E} \models \mathcal{R}$ through the abstraction map $\pi_R$ (§9). Proof obligations are in [`obligations.md`](obligations.md) §2 and §6.

---

## 1. State

$$\varepsilon ::= (m, s, v) \qquad m \in \mathcal{M} \text{ message name},\; s \in \mathcal{X} \text{ sender},\; v \in V$$
$$Q : \mathcal{X} \times \mathrm{Ref} \rightharpoonup_{\mathrm{fin}} \varepsilon^+ \qquad\qquad S = (M, Q)$$

$$\mathrm{WF}(S) :\iff \mathrm{WF}(M) \;\land\; \mathrm{dom}(Q) \subseteq \mathrm{live}(M) \times \mathrm{Ref} \;\land\; \text{message names in } Q \text{ pairwise distinct}$$

$Q(x, r)$ may hold events for a ref $x$ no longer owns, or for an effect that no longer exists. $\mathrm{fn}(S)$ is the set of names in $M$ and $Q$. Genesis: $S_0 = (\rho[0], \varnothing)$.

## 2. Admissibility

$E$ is parametric in one judgement
$$S \vdash x \triangleright a \qquad \text{(}x\text{ may perform action } a \text{ in } S\text{)}$$
supplied by a refinement ([`P-provider-runtime.md`](P-provider-runtime.md) §3). $E$ requires one law of it:

- **(Adm-R)** if $\mathrm{loc}(r) = x$ and $\mathrm{loc}(\bar r) \ne x$, then $S \vdash x \triangleright \mathsf{return}\ r$.

## 3. Actions and compositions

$$a ::= \mathsf{send}\ r\ v \mid \mathsf{move}\ r\ y \mid \mathsf{return}\ r \mid \mathsf{kill}\ y$$
$$P ::= 0 \mid a ; P \mid \mathsf{new}(y, e) ; P \qquad (\mathsf{new}(y, e) \text{ binds } y, e \text{ in } P)$$

$\mathsf{return}\ r$ abbreviates $\mathsf{move}\ r\ \mathrm{loc}(\bar r)$. $\mathsf{kill}$ is defined by a composition of resource moves (§4). Proposals are taken up to $\alpha$-conversion of bound names.

## 4. Action rules

These are partial maps $S \xrightarrow{x : a} S'$. $Q$ is unchanged unless stated.

**New** — $y, e, f \notin \mathrm{fn}(S)$, $S \vdash x \triangleright \mathsf{new}$:
$$x \ne \rho:\quad \rho[u] + x[w] + N \;\longmapsto\; \rho[u + f^+] + x[w + e^+] + y[e^- + f^-] + N$$
$$x = \rho:\quad \rho[u] + N \;\longmapsto\; \rho[u + e^+] + y[e^-] + N$$

**Send** — $M \equiv x[u + e^\sigma] + z[w + e^{\bar\sigma}] + N$, $m \notin \mathrm{fn}(S)$, $S \vdash x \triangleright \mathsf{send}\ e^\sigma\ v$:
$$Q' = Q[(z, e^{\bar\sigma}) \mapsto Q(z, e^{\bar\sigma}) \cdot (m, x, v)]$$

**Move** — $\mathrm{loc}(e^\sigma) = x \ne \rho$, $\mathrm{loc}(e^{\bar\sigma}) = z \ne x$, $y \ne x$, $x \sim y$, $S \vdash x \triangleright \mathsf{move}\ e^\sigma\ y$:
$$x[u + e^\sigma] + y[w] + N \;\longmapsto\; x[u] + y[w + e^\sigma] + N$$
($y = z$ is the return; $x \sim z$ holds through $e$.)

**Kill** — $y \in \mathrm{live}(M)$, $y \ne \rho$, $S \vdash x \triangleright \mathsf{kill}\ y$: $M'$ is $M$ with every $e^\sigma \in \mathrm{own}(y)$ such that $\mathrm{loc}(e^{\bar\sigma}) \ne y$ moved to $\mathrm{loc}(e^{\bar\sigma})$. Refs whose complement is also at $y$ are not moved. These moves act on distinct refs and commute.

**Composition**

$$\llbracket 0 \rrbracket_x S = S, \qquad \llbracket a ; P \rrbracket_x S = \llbracket P \rrbracket_x S' \text{ if } S \xrightarrow{x : a} S',$$
$$\llbracket \mathsf{new}(y, e) ; P \rrbracket_x S = \llbracket P[y', e' / y, e] \rrbracket_x S' \text{ if } S \xrightarrow{x : \mathsf{new}} S' \text{ with fresh } y', e' \ (\text{and } f),$$

and $\llbracket P \rrbracket_x S$ is undefined otherwise.

## 5. Normal form

$$\mathrm{NF}(M, Q) := \big(\mathrm{NF}_R(M),\; Q|_{\mathrm{live}(\mathrm{NF}_R(M)) \times \mathrm{Ref}}\big)$$

Joining keeps every queue. Dropping $x$ discards $x$'s queues.

## 6. Valid states

$$\mathrm{Valid}(S) :\iff \mathrm{WF}(S) \;\land\; M = \mathrm{NF}_R(M) \;\land\; \forall x \in \mathrm{live}(M) \setminus \{\rho\}.\ \rho \mathrel{R} x \;\land\; R \text{ acyclic} \;\land\; \forall x \ne y.\ \lvert\{e \mid x \xrightarrow{e} y\}\rvert \le 1$$

## 7. Transitions

$$\frac{x \in \mathrm{live}(M) \qquad S' = \mathrm{NF}(\llbracket P \rrbracket_x S) \qquad \mathrm{Valid}(S')}{S \xrightarrow{\mathsf{commit}(x, P)} S'}\;(\textsc{Commit})$$

$$\frac{Q(x, r) = \varepsilon \cdot q}{(M, Q) \xrightarrow{\mathsf{receive}(x, r, \varepsilon)} (M, Q[(x, r) \mapsto q])}\;(\textsc{Receive})$$

In **Receive**, the entry is removed when $q$ is empty.

Nothing else changes $S$. A proposal that is undefined, or whose result is not Valid, has **no** transition: refusal leaves $S$ exactly as it was. A commit is deterministic up to the choice of fresh names. **Receive** is the only way an event leaves a queue other than by dropping the executor; it is not a requested action.

## 8. Consequences of the rules

Each is stated here and proved in obligations §2.

- **Locality is in the premises.** **Send** and **Move** require the complement at another executor, and **Kill** moves only such refs. So no action applies to a co-located pair. A pair reunited inside a commit, by a return or a kill, is inert until $\mathrm{NF}$ joins it. There is no separate locality rule and no extra reduction point.
- **Root ownership.** No action moves a ref owned by $\rho$: **Move** requires $x \ne \rho$, **Kill** never targets $\rho$, and **New** places the refs it issues internally. A root connection ends only when the child returns $\mathrm{rc}^-$ or is killed.
- **Refused by Valid, no extra rule.**
  - A move **to** $\rho$ that is not a return yields a cycle (an `EventRef`: $a \mathrel{R} \rho$ against $\rho \mathrel{R} a$) or a second pipe $\rho \to a$ (an `EffectRef`).
  - A root `EventRef` moved to a non-root $y$ gives $y$ a second root pipe.
- **Ending.** An executor ends exactly when it owns nothing after a commit.

## 9. Abstraction map to R

$$\pi_R(M, Q) := M$$

| E label | R labels |
|---|---|
| $\mathsf{receive}$ | none (stutter) |
| $\mathsf{new}$ by $x \ne \rho$ | $\mathsf{new}\,y \cdot \mathsf{issue}\,e \cdot \mathsf{issue}\,f \cdot \mathsf{move}(e^-, \rho, y) \cdot \mathsf{move}(e^+, \rho, x) \cdot \mathsf{move}(f^-, \rho, y)$ |
| $\mathsf{new}$ by $\rho$ | $\mathsf{new}\,y \cdot \mathsf{issue}\,e \cdot \mathsf{move}(e^-, \rho, y)$ |
| $\mathsf{send}\ e^\sigma\ v$ by $x$ | $\mathsf{send}(x, e^\sigma, v)$ |
| $\mathsf{move}\ r\ y$ by $x$ | $\mathsf{move}(r, x, y)$ |
| $\mathsf{kill}\ y$ | one $\mathsf{move}(r, y, \mathrm{loc}(\bar r))$ per moved ref |
| $\mathrm{NF}$ | every $\mathsf{join}$, then every $\mathsf{drop}$ |

The transition-preservation obligation is O-ER in obligations §6.
