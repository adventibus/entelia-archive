# Traces

Status: **CANDIDATE — PHASE D, revision 5**. Every step follows from [`E-execution.md`](E-execution.md); the layer is named where another one is used. Names in proposals are bound names. The states shown are configurations $M$; $Q$ is mentioned when it changes.

**Setup S.** From $S_0 = \rho[0]$:
- $\rho$ commits $\mathsf{new}(A, a)$, giving $\rho[a^+] + A[a^-]$ ($a = \mathrm{rc}(A)$);
- then $A$ commits $\mathsf{new}(B, e) ; \mathsf{send}\ e^+\ v$, giving
$$\rho[a^+ + f_B^+] + A[a^- + e^+] + B[e^- + f_B^-], \qquad Q(B, e^-) = [(m_1, A, v)]$$

---

## T1 — Creation as a composition

1. $A$'s $\mathsf{new}$ projects to R as $\mathsf{new}\,B \cdot \mathsf{issue}\,e \cdot \mathsf{issue}\,f_B \cdot \mathsf{move}(e^-, \rho, B) \cdot \mathsf{move}(e^+, \rho, A) \cdot \mathsf{move}(f_B^-, \rho, B)$. Intermediate R configurations are not E states.
2. Pairs: $+2$ ($+1$ when $\rho$ creates). Pipes: $A \xrightarrow{e} B$, $\rho \xrightarrow{f_B} B$.

## T2 — Fresh-name binding and tail call

$B$ hands its obligation to a fresh executor and exits in one commit:
$$B : \mathsf{new}(C, c) ; \mathsf{send}\ c^+\ w ; \mathsf{move}\ e^-\ C ; \mathsf{return}\ c^+ ; \mathsf{return}\ f_B^-$$

1. After $\mathsf{new}$: $B[e^- + f_B^- + c^+]$, $C[c^- + f_C^-]$.
2. The move uses $B \sim C$ through $c$.
3. After the two returns, $C$ owns $c^+ + c^-$ and $\rho$ owns $f_B^+ + f_B^-$.
4. $\mathrm{NF}$ joins $c$ and $f_B$ and drops $B$.

Result: $A \xrightarrow{e} C$, $\rho \xrightarrow{f_C} C$. $Q(C, c^-)$ still holds $w$. $C$ is named only through the binder.

## T3 — Shared service

With $A \xrightarrow{e} B$ and $B \xrightarrow{g} C$, $B$ commits $\mathsf{move}\ e^-\ C$. Result: $A \xrightarrow{e} C$ and $B \xrightarrow{g} C$; $C$ has two requesters and no pair was issued. In $G$ the edges $\{A, B\}, \{B, C\}$ become $\{A, C\}, \{B, C\}$.

## T4 — Completion, cancellation, retained data

1. **Completion:** $B : \mathsf{send}\ e^-\ r ; \mathsf{return}\ e^-$. $e$ is co-located at $A$ and joined. $Q(A, e^+) = [(m, B, r)]$ remains.
2. **Cancellation:** $A : \mathsf{return}\ e^+$. $e$ is joined at $B$; $B$ keeps $Q(B, e^-)$.
3. Ending is observed through $\mathrm{View}_A$: $e^+$ leaves $\mathrm{own}(A)$. No event announces it.

## T5 — Exit and root connectivity

$B$ owns $e^-$ and $f_B^-$.
- $B : \mathsf{return}\ f_B^-$ is **refused**: $B$ would be live without $\rho \mathrel{R} B$.
- $\mathsf{return}\ f_B^- ; \mathsf{return}\ e^-$ and $\mathsf{return}\ e^- ; \mathsf{return}\ f_B^-$ are both accepted; $B$ is dropped.

## T6 — Refused by Valid

1. **Move to $\rho$:** $B : \mathsf{move}\ e^-\ \rho$ ($B \sim \rho$ holds). The result has $A \mathrel{R} \rho$ and $\rho \mathrel{R} A$, a cycle: refused.
2. **Root `EventRef` to a sibling:** with $A \xrightarrow{e} B$ and $A \xrightarrow{d} D$, $B : \mathsf{move}\ f_B^-\ A$. Then $A$ has two root pipes ($a$, $f_B$), so uniqueness fails; $B$ also keeps $e^-$ and has no root pipe. Refused.
3. By E-5 and E-6, no other accepted move creates a cycle or a second pipe.

## T7 — Root ownership

1. $\rho : \mathsf{move}\ f_B^+\ B$ and $\rho : \mathsf{return}\ f_B^+$ have no rule (**Move** requires $x \ne \rho$): refused.
2. $\rho$ ends $B$'s root connection only by $\mathsf{kill}\ B$. $B$ ends it by $\mathsf{return}\ f_B^-$.

## T8 — Kill

1. **Per identity:** $\rho : \mathsf{kill}\ B$ moves $e^-$ to $A$ and $f_B^-$ to $\rho$. $\mathrm{NF}$ joins $e$ and $f_B$ and drops $B$. $A$ keeps $Q(A, e^+)$. No cascade.
2. **Return, then kill:** $A$ (with a `kill` grant over $B$) commits $\mathsf{return}\ e^+ ; \mathsf{kill}\ B$. After the return $B$ owns $e^+ + e^- + f_B^-$. **Kill** moves only $f_B^-$, since $e^\pm$ have their complement at $B$. $\mathrm{NF}$ joins $e$ and $f_B$ and drops $B$. Accepted.
3. **Kill, then re-use:** $A : \mathsf{kill}\ B ; \mathsf{move}\ e^-\ C$. After the kill $A$ owns $e^+ + e^-$, and **Move** requires the complement at another executor: undefined, refused. $A : \mathsf{kill}\ B ; \mathsf{send}\ e^+\ v$ is refused the same way. There is no extra reduction point.

## T9 — Reception of retained events (A)

1. $Q(B, e^-) = [(m_1, A, v)]$, then $B : \mathsf{move}\ e^-\ C$ (with $B \sim C$). The event stays in $Q(B, e^-)$.
2. $B$'s **L-Receive** calls $\mathrm{React}(\mathrm{View}_B, e^-, (m_1, A, v))$ with $e^- \notin \mathrm{own}(B)$. React is total there.
3. An Agent that does not care returns its context unchanged: the event is consumed by the identity transformation.

## T10 — Atomic refusal

$A : \mathsf{new}(W, w) ; \mathsf{move}\ w^+\ Z$ with no $A \sim Z$ (or $Z$ never born, or dead): the composition is undefined. There is no transition: $S$ is unchanged and no name is used. Unknown, dead and unconnected targets are indistinguishable (P §6: `forbidden`).

## T11 — Inadmissible creation (E vs P)

$A : \mathsf{new}(W, w : t)$ where $\mathrm{Authorize}$ for $t$ fails.
- **E:** there is no transition.
- **P (`O-2`):** (a) the reply is `forbidden` and $N(A)$ is unchanged; or (b) $N(A)$ advances, the requester gets a failure reply, and the step projects to an E stutter.

## T12 — Attribution and issuer (P)

$U_0$ is Auth-bound, attributed `User(a)` with issuer $\iota$.
1. $U_0 : \mathsf{new}(U, u : t)$ gives $\mathrm{Auth}(U) = (\iota, \mathrm{User}(a), \mathrm{rights}(U_0) \wedge \ldots)$.
2. Requester $U_0$, creator $\rho$, issuer $\iota$: three different things.
3. Deeper descendants keep $\iota$.

## T13 — Stale submission (P)

`ProviderCommit` with `snapRev` $= 7$ after a ref arrived at $x$ ($\mathrm{rev}(x) = 8$) is `stale`. A `Receive(r, m, ·)` whose $m$ is no longer the head is `stale`.
