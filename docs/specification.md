# Where each decision lives

One source of truth per decision. Other documents link to it instead of restating it.

| Question | Source of truth | Status |
|---|---|---|
| Execution semantics: steps, rights, views, realization, Executable, journal, restore, names, Core contracts | `adventibus/entelia-formal` `v0.1.0` (`9d3b2d1`) | released; changed only there |
| Purpose, scope, terminology, Milestone 1 deliverables and exclusions | [`overview.md`](overview.md) | draft, Phase 1 |
| Design criteria, product independence, component boundaries, every implementation choice the formal specification leaves open | [`architecture.md`](architecture.md) | approved in principle; document approval pending |
| Engine algorithms: transaction per transition, legality, realization, Executable, restore; logical snapshot | [`spec/engine.md`](spec/engine.md) | Phase 3 |
| Store contract, its conformance suite, the SQLite schema | [`spec/store.md`](spec/store.md) | Phase 3 |
| API semantics, operation by operation, with formal correspondence | [`spec/api.md`](spec/api.md) | draft input to Phase 3 |
| API representation | [`../api/openapi.yaml`](../api/openapi.yaml) | draft input to Phase 3; agrees with `spec/api.md` |
| Worker runtime and SDK levels | `spec/worker.md` | Phase 3 |
| Program data encoding | `architecture.md` §3.7 and `tests/vectors/encoding/` | vectors in Phase 3 |
| Phases, gates, acceptance criteria, reset procedure | [`plans/milestone-1.md`](plans/milestone-1.md) | draft |

**Three kinds of statement, kept apart.**

- **Formal requirements**: semantics. Cited by section and Lean name; never restated as new rules.
- **Implementation choices**: physical decisions the formal specification leaves open (storage,
  transport, encoding, offers, leases, inbox, receipts). Decided in `architecture.md` §3.
- **Product bindings**: SQLite, HTTP framework, `cbor2`, log exporters. Confined to the adapter
  crates and the SDK; replaceable without changing the Engine (`architecture.md` §0.1).

**Precedence.** Formal specification, then `architecture.md`, then the Phase 3 specifications,
then code. A conflict is a defect of the lower document. If the implementation seems to need a
semantic change, it is reported and decided in `entelia-formal`, never here.
