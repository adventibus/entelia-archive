# Contributing

## Architecture & Development Order

Read [`docs/overview.md`](docs/overview.md), [`docs/architecture.md`](docs/architecture.md) and [`docs/plans/milestone-1.md`](docs/plans/milestone-1.md) before making changes:

1. **Formal semantics stay in `entelia-formal`:** Execution and composition contracts are specified and proved in [`adventibus/entelia-formal`](https://github.com/adventibus/entelia-formal). Do not place formal proof models inside `entelia` or alter core execution rules ad hoc.
2. **Core before SEL:** `Entelia-SEL` and Standard Tools build exclusively on the public Core SDK and never introduce private Engine hooks.
3. **Oracle agreement:** Engine changes keep the differential tests against the oracle (`crates/entelia-test-oracle`); a new store backend passes the store conformance suite green; Python tests run against `entelia-server`.

## Branches & Releases

| Branch | Purpose |
|---|---|
| `main` | Release history only: **one squashed commit per release**, tagged `vX.Y.Z`. Never push or open feature PRs directly to `main`. |
| `develop` | The working branch; every change arrives by pull request. |
| `feature/*`, `fix/*`, `docs/*`, `chore/*` | Short-lived topic branches. |

Version bumps update every component manifest in lockstep (`Cargo.toml`, `sdk/python/pyproject.toml`, `sdk/python/entelia/__init__.py`, and `docs/releases/X.Y.Z.md`, plus deployment manifests once they exist) and happen **only** when explicitly requested by the maintainer.
