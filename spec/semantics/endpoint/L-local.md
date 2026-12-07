# L — Local Semantics

Status: **CANDIDATE — PHASE D, revision 5** (not normative). Layer 3: $\mathcal{L} \models \mathcal{E}$ through $\pi_E$ (§5). It is the abstract computation contract of an executor and assumes no computation model; the Agent model is one specialization ([`A-agent.md`](A-agent.md)). Provider-specific state and behaviour are not part of $L$.

---

## 1. Specifications

$$\mathrm{Spec}_s = (C_s,\; \mathrm{Init}_s,\; \delta_s,\; \mathrm{Contract}_s)$$

| Symbol | Meaning |
|---|---|
| $C_s$ | local state (context) domain |
| $\mathrm{Init}_s \subseteq C_s$, non-empty | initial contexts |
| $\delta_s \subseteq (C_s \times \mathrm{In}) \times (C_s \times P_L)$ | local computation relation |
| $\mathrm{Contract}_s = (V^{\mathrm{in}}_s, V^{\mathrm{out}}_s)$ | data accepted by and emitted by an executor of $s$ |

**View and inputs**
$$\mathrm{View}_x := (c_x,\; \mathrm{own}_M(x)) \qquad\qquad \mathrm{In} ::= \mathsf{recv}(\Pi, r, \varepsilon) \mid \mathsf{step}(\Pi) \qquad (\Pi \text{ a view})$$

Queues are not in the view. On a $\mathsf{recv}$ input, $\delta_s$ outputs the empty proposal: reception is internal, because $E$ has no atomic reception-with-commit.

**L-proposals** $P_L$ are $E$ proposals in which creation names a specification: $\mathsf{new}(y, e : t)$. **Erasure** $\lvert P_L \rvert$ deletes every $: t$.

**Compatibility**
$$\mathrm{Compatible}(s, t) :\iff V^{\mathrm{in}}_s \subseteq V^{\mathrm{in}}_t \;\land\; V^{\mathrm{out}}_t \subseteq V^{\mathrm{out}}_s \qquad (t \text{ can stand in for } s)$$

## 2. State

$$\Sigma_L = (S, L), \qquad L : \mathrm{live}(M) \to \textstyle\coprod_s C_s, \qquad x \mapsto (s_x, c_x)$$

$\mathrm{WF}(\Sigma_L)$ requires $\mathrm{WF}(S)$, $\mathrm{dom}(L) = \mathrm{live}(M)$ and $c_x \in C_{s_x}$. Genesis: $(S_0, \{\rho \mapsto (s_\rho, c_0)\})$ with $c_0 \in \mathrm{Init}_{s_\rho}$.

## 3. Rules

$$\frac{Q(x, r) = \varepsilon \cdot q \qquad (c_x, \mathsf{recv}(\mathrm{View}_x, r, \varepsilon)) \mathrel{\delta_{s_x}} (c', 0) \qquad S \xrightarrow{\mathsf{receive}(x, r, \varepsilon)} S'}{(S, L) \longrightarrow (S', L[x \mapsto (s_x, c')])}\;(\textsc{L-Receive})$$

$$\frac{(c_x, \mathsf{step}(\mathrm{View}_x)) \mathrel{\delta_{s_x}} (c', P) \qquad S \xrightarrow{\mathsf{commit}(x, \lvert P \rvert)} S'}{(S, L) \longrightarrow (S', L')}\;(\textsc{L-Step})$$

In **L-Step**, $L'$ is built from $L$ in three steps:
1. set $x \mapsto (s_x, c')$;
2. for every $\mathsf{new}(y, e : t)$ in $P$, with the names chosen by the commit, add $y \mapsto (t, c_y)$ for some $c_y \in \mathrm{Init}_t$;
3. restrict to $\mathrm{live}(M')$.

If the commit has no transition, neither does **L-Step**: the context is not installed.

## 4. Contract conformance

$L$ requires the admissibility judgement to imply contract conformance.

**(Adm-C)**

| Action by $x$ | Required |
|---|---|
| $\mathsf{send}\ e^+\ v$ | $v \in V^{\mathrm{in}}_{s(\mathrm{loc}(e^-))}$ |
| $\mathsf{send}\ e^-\ v$ | $v \in V^{\mathrm{out}}_{s_x}$ |
| $\mathsf{move}\ e^-\ y$, $y \ne \mathrm{loc}(e^+)$ | $\mathrm{Compatible}(s_x, s_y)$ |
| $\mathsf{move}\ e^+\ y$ | nothing |

The contract of a pipe is derived and is not stored: it is the contract of the specification of the executor owning its `EventRef`.

## 5. Abstraction map to E

$$\pi_E(S, L) := S$$

**L-Receive** maps to $\mathsf{receive}(x, r, \varepsilon)$, and **L-Step** maps to $\mathsf{commit}(x, \lvert P \rvert)$. The transition-preservation obligation is O-LE in obligations §6.
