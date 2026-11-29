# Deploying entelia

Three ways to run entelia beyond one process, all with the same layout: API servers and workers
(`entelia serve`) and the console on one PostgreSQL store and one S3 bucket. Each is tested end
to end with the survey sample (`deploy/tests`): a child kills its process mid-state, the platform
restarts it, the job completes, a person answers in the console.

| | What | Test |
|---|---|---|
| [docker](docker) | the `entelia` image: runtime, server, console, PostgreSQL and S3 adapters, agentic and MCP extensions | built by the others |
| [compose](compose) | the stack on one machine: `api`, `workers` (scalable), `console`, `postgres`, `seaweedfs` | `deploy/tests/test_compose.py` |
| [helm](helm/entelia) | the chart for Kubernetes: the same, with bundled or external PostgreSQL and S3 | `deploy/tests/test_helm.py` (kind) |
| [../desktop](../desktop) | entelia Desktop: an app that installs and runs it on this machine | `desktop/test` |

## How it is delivered

A tag `vX.Y.Z` runs `.github/workflows/release.yml`: the versions must agree with the tag, then

| Artifact | Where |
|---|---|
| wheel and sdist (one package, extras) | the GitHub release (PyPI from 0.1.x) |
| image `ghcr.io/kimgreg/entelia:X.Y.Z` and `:latest` (amd64, arm64) | GHCR |
| Helm chart `oci://ghcr.io/kimgreg/charts/entelia` | GHCR, and `entelia-chart-X.Y.Z.tgz` on the release |
| Compose bundle (the stack with the survey sample, pinned to the image) | `entelia-compose-X.Y.Z.tar.gz` on the release |
| entelia Desktop: AppImage, dmg and zip (x64, arm64), Windows installer | the GitHub release |

## The image

```bash
docker pull ghcr.io/kimgreg/entelia:0.0.2
docker build -f deploy/docker/Dockerfile -t entelia:local .      # or build it
```

Your agents go under `/app` (mounted, or an image `FROM entelia` that copies them, as
`examples/survey/Dockerfile` does) with their configuration at `$ENTELIA_CONFIG`. The container
runs `server` (default), `console`, or any `entelia` command. A server bound to a non-loopback
address requires a token (`ENTELIA_TOKEN`); `GET /health` is open for probes.

## Compose

```bash
export ENTELIA_TOKEN=$(openssl rand -hex 16)
docker compose -f deploy/compose/compose.yaml up -d --wait
open "http://localhost:8790/?token=$ENTELIA_TOKEN"            # the console
curl -H "Authorization: Bearer $ENTELIA_TOKEN" localhost:8080/agents
```

`ENTELIA_APP` (a Python package folder) and `ENTELIA_APP_NAME` choose your application,
`ENTELIA_CONFIG_FILE` its configuration, `ENTELIA_WORKERS` the number of workers. The default is
the survey sample. Containers restart on failure (`restart: unless-stopped`).

## Helm

```bash
helm install entelia oci://ghcr.io/kimgreg/charts/entelia --version 0.0.2 \
  --set token.value=$ENTELIA_TOKEN \
  --set image.repository=my-registry/my-agents --set image.tag=1.0 -f my-config.yaml
```

`config` holds the configuration's agents and providers (the chart adds the store and the
workspace). `postgres.bundled` and `s3.bundled` start single pods for trying it out; for
production give `postgres.dsn` (or `existingSecret`) and `s3.endpoint`/`bucket`/`existingSecret`.
`deploy/helm/survey-values.yaml` runs the survey sample.

The kind test needs the host's inotify limits raised for a second cluster
(`sudo sysctl fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288`); it skips
and says so otherwise.

## Running the tests

```bash
docker build -f deploy/docker/Dockerfile -t entelia:local .
docker build -f examples/survey/Dockerfile -t entelia-survey:local .
docker pull postgres:16-alpine && docker pull chrislusf/seaweedfs:4.55
python -m pytest -q deploy/tests
```
