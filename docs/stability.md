# Stability, versions and compatibility

## The stable surface

From 1.0 these are stable: changed only with a deprecation (below). `tests/test_public_api.py`
lists them, so a change is always deliberate.

- `entelia.__all__` (the SDK: `Agent`, `state`, `Spawn`, `Wait`, `Done`, `tool`, `effect`,
  `EffectDefinition`, `EffectPolicy`, `EffectError`, `Runtime`, ...);
- the ports: `entelia.ports.effects` and `entelia.ports.workspace`;
- the store adapter contract (`Tables`) and the conformance kits in `entelia.testing`;
- the configuration sections and their keys (unknown keys are refused, so additions are safe);
- the HTTP API (`GET /openapi.json`; every served route is in it);
- the store data format (`meta.format`) and the meaning of history entries and events.

Everything else (module internals, the console's private `/api`) may change in any release.

## Deprecation policy

A stable name, key, route or field is deprecated for at least one minor release before it goes:
it keeps working, warns (`DeprecationWarning`, or a `Deprecation` header over HTTP), and the
release notes say what replaces it. Removing it is a major release.

## Store formats

A store records its data format. A newer entelia reads an older format only after
`entelia store migrate` (which backs the file up first); an older entelia refuses a newer
format. Every format change comes with a migration and a test from every released format.

| entelia | store format |
|---|---|
| statecraft 0.2 | 1 |
| statecraft 0.3 | 3 (2: the call journal; 3: history deltas, compacted inbox) |
| entelia 0.0.1 | 3 (the rename changed no format; environment variables, the plugin entry-point group and metric names now start with `ENTELIA_`, `entelia.` and `entelia_`) |

## Versions and compatibility

entelia is one package; each part beyond the core is an extra with its own requirements:

| Extra | Requires |
|---|---|
| (core) | Python 3.11+ |
| server, console | starlette, uvicorn |
| store-postgres | psycopg 3.1+, PostgreSQL (tested with 16) |
| workspace-s3 | boto3 1.35+, an S3 store honouring `If-None-Match` (tested with SeaweedFS 4.55) |
| effect-mcp | mcp 2.3+ |
| effect-opensandbox | an OpenSandbox server (tested with 1.2.1) |
| agent-llm | (the core) |
| agent-coding | agent-llm (in the same package) |
| trace-otel | opentelemetry-api 1.20+ |

Extras are named after the interface they plug into (`store-`, `workspace-`, `effect-`,
`agent-`, `trace-`) or are front-ends (`server`, `console`); `tests/test_layers.py` keeps it so.
Plugin names follow the extras (`plugins: [agent-llm, effect-mcp]`); the names used before 0.0.3
(`agentic`, `mcp`, `opensandbox`) are refused with their new name.

Development versions (0.0.x) are GitHub releases only: install the wheel attached to a release
(`pip install "entelia[console] @ <wheel URL>"`) or from the repository (`pip install -e .`). PyPI
carries the package from 0.1.x. `scripts/check_wheels.sh` builds the wheel and installs it alone
and with each extra alone in fresh environments.
