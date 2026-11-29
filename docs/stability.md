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

Until 1.0 every package is released in lockstep and requires the same minor version of the core
(`entelia>=0.3,<0.4`):

| Package | 0.0.x requires |
|---|---|
| entelia | Python 3.11+ |
| entelia-agentic | entelia 0.0.x |
| entelia-mcp | entelia 0.0.x, mcp 1.20+ |
| entelia-console | entelia 0.0.x, starlette, uvicorn |
| entelia-opensandbox | entelia 0.0.x, an OpenSandbox server (tested with 1.2.1) |
| entelia-postgres | entelia 0.0.x, PostgreSQL (tested with 16), psycopg 3.1+ |
| entelia-s3 | entelia 0.0.x, boto3 1.35+, an S3 store honouring `If-None-Match` (tested with SeaweedFS 4.55) |
| entelia-coding | entelia 0.0.x, entelia-agentic 0.0.x |

Development versions (0.0.x) are GitHub releases only: install the wheels attached to a
release, or from the repository (`pip install -e .` and `packages/*`). PyPI carries the
packages from 0.1.x. `scripts/check_wheels.sh` builds every wheel and installs each extension alone with the core in
a fresh environment.
