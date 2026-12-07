# R — Resource Calculus

Status: **CANDIDATE — PHASE D, revision 5** (not normative). Layer 1 of *Entelia — a linear resource calculus*. Proof obligations are in [`obligations.md`](obligations.md) §1; none is claimed as proved.

Executors are opaque names. This layer has no ownership sets, queues, contexts, Providers, authorization, allocation counters or execution policy.

---

## 1. Names

$$\mathcal{X} \ni x, y, z \quad \text{executor names}, \qquad \rho \in \mathcal{X} \quad \text{the root}$$
$$\mathcal{E} \ni e, f \quad \text{effect names}, \qquad V \ni v \quad \text{data (opaque)}$$
$$\sigma \in \{+, -\}, \qquad \mathrm{Ref} := \mathcal{E} \times \{+, -\} \ni e^\sigma, \qquad \overline{e^\sigma} := e^{\bar\sigma}$$

$e^+$ is the `EffectRef`, $e^-$ the `EventRef` of $e$. $\mathcal{X}$ and $\mathcal{E}$ are countably infinite.

## 2. Configurations

$$u ::= 0 \mid e^\sigma \mid u + u \qquad\qquad M ::= 0 \mid x[u] \mid M + M$$

**Structural congruence** $\equiv$: on bundles $u$ and on configurations $M$, $+$ is associative and commutative with unit $0$. There is no other equation; in particular $e^+ + e^- \equiv 0$ is **not** an equation (annihilation is a directed reduction, §3).

$\#_M(x)$ counts components $x[\cdot]$ of $M$; $\#_M(e^\sigma)$ counts occurrences of $e^\sigma$; $\mathrm{fn}(M)$ is the set of names occurring in $M$.

$$\mathrm{WF}(M) :\iff \forall x.\ \#_M(x) \le 1, \quad \#_M(\rho) = 1, \quad \forall e.\ \#_M(e^+) = \#_M(e^-) \le 1$$

## 3. Transitions

$$\alpha ::= \mathsf{new}\,x \mid \mathsf{issue}\,e \mid \mathsf{move}(e^\sigma, x, y) \mid \mathsf{send}(x, e^\sigma, v) \mid \mathsf{join}\,e \mid \mathsf{drop}\,x$$

Every rule carries its whole context $N$, so freshness is global and no separate parallel-composition rule is needed. Rules relate WF configurations only.

$$\frac{x \notin \mathrm{fn}(\rho[u] + N)}{\rho[u] + N \xrightarrow{\mathsf{new}\,x} \rho[u] + x[0] + N}\;(\textsc{New})
\qquad
\frac{e \notin \mathrm{fn}(\rho[u] + N)}{\rho[u] + N \xrightarrow{\mathsf{issue}\,e} \rho[u + e^+ + e^-] + N}\;(\textsc{Issue})$$

$$x[u + e^\sigma] + y[w] + N \xrightarrow{\mathsf{move}(e^\sigma, x, y)} x[u] + y[w + e^\sigma] + N \quad (\textsc{Move})$$

$$x[u + e^\sigma] + y[w + e^{\bar\sigma}] + N \xrightarrow{\mathsf{send}(x, e^\sigma, v)} x[u + e^\sigma] + y[w + e^{\bar\sigma}] + N \quad (\textsc{Send})$$

$$x[u + e^+ + e^-] + N \xrightarrow{\mathsf{join}\,e} x[u] + N \quad (\textsc{Join})
\qquad
\frac{x \ne \rho}{x[0] + N \xrightarrow{\mathsf{drop}\,x} N}\;(\textsc{Drop})$$

$$\frac{M \equiv M_1 \quad M_1 \xrightarrow{\alpha} M_2 \quad M_2 \equiv M'}{M \xrightarrow{\alpha} M'}\;(\textsc{Struct})$$

$x \ne y$ in **Move** and **Send** follows from the form $x[\cdot] + y[\cdot]$ and WF. **Send** changes no resource; its label is the communication.

**Reduction:** $\rightsquigarrow \;:=\; \xrightarrow{\mathsf{join}} \cup \xrightarrow{\mathsf{drop}}$. $\mathrm{NF}(M)$ is the $\rightsquigarrow$-normal form of $M$.

## 4. Derived notions

These are functions of $M$, never state components.

| Notion | Definition |
|---|---|
| live executors | $\mathrm{live}(M) := \{x \mid \#_M(x) = 1\}$ |
| ownership projection | $\mathrm{own}_M(x) := u$ where $M \equiv x[u] + N$ |
| location | $\mathrm{loc}_M(e^\sigma) := x$ iff $e^\sigma$ occurs in $\mathrm{own}_M(x)$ |
| pipe | $x \xrightarrow{e} y :\iff \mathrm{loc}(e^+) = x \land \mathrm{loc}(e^-) = y \land x \ne y$ |
| pipe relation | $x \mathrel{R} y :\iff \exists e.\ x \xrightarrow{e} y$ |
| connection | $x \sim y :\iff x \mathrel{R} y \lor y \mathrel{R} x$ |
| management order | $\prec \;:=\; R^+$ |
| root connection | $\mathrm{rc}(x)$: an $e$ with $\rho \xrightarrow{e} x$ |
| non-root graph | $G_M$: undirected multigraph on $\mathrm{live}(M) \setminus \{\rho\}$, one edge per pipe between two non-root executors |
| effect facts | $e$ is **placed** (refs at two executors), **co-located** (a join redex), or **absent** |

## 5. Laws

The general calculus laws R-1 … R-7 are stated in [`obligations.md`](obligations.md) §1. Every later layer must preserve them (§6 there).
