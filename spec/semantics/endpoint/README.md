# Entelia — A Linear Resource Calculus (Phase D Candidate)

Status: **CANDIDATE — PHASE D, revision 5 (pending designer review; not normative)**  
Baseline: approved D0–D2 and Phase C.3 verification at `c0bed1e220a587b2e9fa68c615f4c79d60d419a4`. The baseline is unchanged and still the source of truth ([`formal/AGENTS.md`](../../../formal/AGENTS.md)).  
Replaces: candidate revisions 1–4 (`33f3a88`, `ae03353`, `e38817a`, `06843e5` with `36b2c2e`, `5b9a08e`) entirely. None of the refinement or preservation obligations is proved.

## Layers

$$\mathcal{P} \xrightarrow{\pi_P} \mathcal{A} \xrightarrow{\pi_L} \mathcal{L} \xrightarrow{\pi_E} \mathcal{E} \xrightarrow{\pi_R} \mathcal{R}$$

| Layer | Document | Content |
|---|---|---|
| Resource Calculus | [`R-resource.md`](R-resource.md) | configurations $x[u]$, structural congruence, New, Issue, Move, Send, Join, Drop; derived notions |
| Execution Calculus | [`E-execution.md`](E-execution.md) | $S = (M, Q)$; abstract admissibility; actions with fresh-name binding; Commit with normal form and Valid; Receive |
| Local Semantics | [`L-local.md`](L-local.md) | relational specifications $(C, \mathrm{Init}, \delta, \mathrm{Contract})$; view; contract conformance |
| Agent Calculus | [`A-agent.md`](A-agent.md) | React and Decide; specialization $A_h$ |
| Provider and Runtime Semantics | [`P-provider-runtime.md`](P-provider-runtime.md) | Providers, Registry, authorization, sessions, allocation, runtime, creation failure |

The supporting documents are:
- [`obligations.md`](obligations.md): general laws, layer properties, refinement obligations;
- [`traces.md`](traces.md): required traces;
- [`differences.md`](differences.md): differences from the baseline;
- [`decisions.md`](decisions.md): decisions and open questions.

## Supersedes on approval

| Approved document | Replaced by |
|---|---|
| D1.0 constitution | R, E |
| D1.1 domains §1 (identities) | R §1, E §1, P §5; §2–§4 unchanged |
| D1.2 execution | E (Provider interface → L, A) |
| D1.3 provider | L, A, P §1 |
| D1.4 registry, D1.5 composition, D1.6 runtime | P (everything not mentioned there is unchanged) |
| D2 operations | E §4, §7; P §6, §8 |

Reading order: R → E → L → A → P → obligations → traces → differences → decisions.

Out of scope: Phase R (guarantee reconciliation), Lean (E, C), implementation (X).
