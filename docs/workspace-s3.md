# entelia.providers.workspace.s3

entelia workspaces on S3-compatible object storage, so executors and consoles on several hosts
see the same files.

```yaml
workspace: {provider: s3, bucket: entelia, prefix: prod, endpoint: "${S3_ENDPOINT}"}
```

```python
from entelia.providers.workspace.s3 import S3Workspace

runtime = Runtime(store=..., workspace=S3Workspace("entelia", "prod", endpoint=endpoint))
```

Workspace `w` keeps its file `p` at `<prefix>/<w>/<p>`. Credentials come from the standard AWS
sources (`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, a profile, an instance role), never from
the configuration, and are never logged. `endpoint` is left out for AWS S3.

## Guarantees

- The core's workspace conformance suite runs unchanged against it, with the `collectable`
  capability (garbage collection can remove and age files). It is not `mountable`.
- Create-only is a conditional write (`If-None-Match: *`): of several writers creating one
  object, exactly one succeeds. The first time a workspace is opened, the provider checks that
  the store honours this, both for a second write and for writers racing on one key, and
  refuses to work otherwise (`S3WorkspaceError`), since a store that let both through would
  overwrite published objects.

| Store | Create-only |
|---|---|
| AWS S3, MinIO, Cloudflare R2 | honoured |
| SeaweedFS 4.55 | honoured (tested here) |
| SeaweedFS 4.00 | refused: racing writes all succeed |
| SeaweedFS 3.80 | refused: the condition is ignored |

## Tests

```bash
docker pull chrislusf/seaweedfs:4.55     # and 3.80, 4.00 for the refusal tests
python -m pytest -q tests/workspace-s3
```

They start SeaweedFS in Docker (`entelia.providers.workspace.s3.testing.seaweedfs`) and are skipped without Docker
or the image.
