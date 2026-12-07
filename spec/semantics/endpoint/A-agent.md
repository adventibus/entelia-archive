# A — Agent Calculus

Status: **CANDIDATE — PHASE D, revision 5** (not normative). Layer 4: $\mathcal{A} \models \mathcal{L}$, a specialization of the Local Semantics through $\pi_L$ (§3). Proof obligations are in [`obligations.md`](obligations.md) §4 and §6.

---

## 1. Agent specifications

$$\mathrm{Agent}_s = (C_s,\; \mathrm{Init}_s,\; \mathrm{React}_s,\; \mathrm{Decide}_s,\; \mathrm{Contract}_s)$$

$$\boxed{\mathrm{React}_s : \mathrm{View}_s \times \mathrm{Ref} \times \varepsilon \to C_s} \qquad\qquad \boxed{\mathrm{Decide}_s : \mathrm{View}_s \to \mathrm{Option}(C_s \times P_L)}$$

- **React** is a pure internal computation that refines **Receive**. It proposes nothing.
- **React is total** on the received-event domain of $s$: every $(\Pi, r, \varepsilon)$ such that $\varepsilon$ can head $Q(x, r)$ for an executor $x$ of $s$ in a reachable state. This includes $r \notin \mathrm{own}(x)$, i.e. events retained for a ref that was transferred or eliminated. Being total on all of $\mathrm{View}_s \times \mathrm{Ref} \times \varepsilon$ is sufficient.
- **Ignoring** an event is the identity context transformation, $\mathrm{React}_s(\Pi, r, \varepsilon) = \Pi.c$. There is no `Declared` set and no default-handling operation.
- **Decide** proposes $E$ actions and consumes no event. $\mathrm{None}$ means rest.

## 2. Induced local specification

$$\delta_s := \{((c, \mathsf{recv}(\Pi, r, \varepsilon)),\ (\mathrm{React}_s(\Pi, r, \varepsilon), 0))\} \;\cup\; \{((c, \mathsf{step}(\Pi)),\ (c', P)) \mid \mathrm{Decide}_s(\Pi) = \mathrm{Some}(c', P)\}$$

In both sets $\Pi.c = c$. Purity and determinism hold by definition, since $\mathrm{React}_s$ and $\mathrm{Decide}_s$ are functions. Termination of each evaluation is an obligation on realizations (obligations §5).

## 3. Abstraction map to L

$\pi_L$ is the identity on states and maps $\mathrm{Agent}_s$ to $(C_s, \mathrm{Init}_s, \delta_s, \mathrm{Contract}_s)$.

## 4. Specialization $A_h$ — handler-designated work

This is an optional further specialization; control-state restoration is its contract, not a law of $A$.

$$C_s = \mathrm{Ctl} \times D_s, \qquad \mathrm{Ctl} ::= \mathrm{run}(k) \mid \mathrm{handling}(h, k)$$

- **React** in $\mathrm{run}(k)$ may yield $\mathrm{handling}(h, k)$. In $\mathrm{handling}(\cdot, k)$ it keeps the return state $k$. Whether it may designate further work is open decision `O-1`.
- **Restoration (safety):** $\mathrm{Decide}$ from $\mathrm{handling}(h, k)$ yields $\mathrm{handling}(h', k)$ or exactly $\mathrm{run}(k)$. Data is not rolled back.
- **No termination requirement:** returning to $\mathrm{run}(k)$ at all is liveness, and it is not required.
