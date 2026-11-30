# Providers

The engine names no provider. A binary links providers by feature and finds them by name in
its configuration:

| Kind | Name | Crate | Build |
|---|---|---|---|
| store | `sqlite` | `core/extensions/store-sqlite` | standalone, server |
| store | `postgres` | `core/extensions/store-postgres` | server |
| workspace | `fs` (`local`) | `core/extensions/workspace-fs` | standalone, server |
| workspace | `s3` | `core/extensions/workspace-s3` | server |

```yaml
store: {provider: postgres, dsn: "${ENTELIA_PG_DSN}", schema: entelia}
workspace: {provider: s3, endpoint: "http://seaweedfs:8333", bucket: entelia, region: us-east-1}
runtime: {heartbeat: 5, lease_ttl: 30, invocation_grace: 30}
```

Without `--config`, `serve --data-dir DIR` uses SQLite and a folder in `DIR`.

A **store** implements `entelia_store::Tx`: records, leases, inbox, history, events, settings,
and documents (`doc_*`) for definitions, invocations, keys, grants and tokens. Each change runs
in one transaction.

A **workspace** implements `entelia_workspace::Workspace`: object get, put and list in areas, plus
**grants**. `grant(area, prefix, access, expires)` gives a worker a folder or prefix, and
`object_grant(area, path, access, expires)` gives it one object. `methods()` names what the
provider can hand out: `path` for a filesystem the workers share, `s3-credentials` and
`s3-presigned` for S3.

The conformance suite (`tests/conformance`) runs against both builds: SQLite with files, and
PostgreSQL with S3.
