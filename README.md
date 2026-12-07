# entelia

A general distributed execution system: developers define arbitrary programs, and Entelia runs them
safely under one execution contract — isolated private data, linear capability channels, atomic
commits, recovery from Worker failure, and journal restore.

> **Status:** clean-slate implementation of the formal specification
> [`adventibus/entelia-formal` `v0.1.0`](https://github.com/adventibus/entelia-formal/tree/v0.1.0)
> (Foundations, EM, DEM, SEM, CEM, Entelia-Core). Work happens on `develop`. The `0.0.1` code is
> retired.

## Documentation

- [`docs/overview.md`](docs/overview.md) — project definition: purpose, scope, terminology, Milestone 1 deliverables.
- [`docs/architecture.md`](docs/architecture.md) — components, process layout, implementation decisions.
- [`docs/specification.md`](docs/specification.md) — where each decision lives.
- [`docs/plans/milestone-1.md`](docs/plans/milestone-1.md) — phases, gates, acceptance criteria, reset procedure.
- [`docs/spec/api.md`](docs/spec/api.md), [`api/openapi.yaml`](api/openapi.yaml) — API drafts (Phase 3 input).

## Components (planned)

| Directory | Holds |
|---|---|
| `crates/entelia-engine` | execution semantics; Store, Clock and Notifier contracts; store conformance suite. No database or network dependency |
| `crates/entelia-store-sqlite` | the Store contract on SQLite |
| `crates/entelia-server` | composition root; HTTP Engine API, External API, admin plane; leases; `init`, `serve` |
| `crates/entelia-test-oracle` | tests only: literal transcription of the formal definitions |
| `api/openapi.yaml` | the API contract, independent of the implementation |
| `sdk/python` | API client, canonical encoding, local executions, Standard Program Model, Worker runtime |
| `tests/`, `examples/` | conformance, differential, recovery and system tests; reference Workers |
