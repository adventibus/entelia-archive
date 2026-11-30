# Deploying entelia

Every deployment is the same shape: **one engine** on a store and a
workspace provider, and **workers** anywhere that can reach it.

| | What | Test |
|---|---|---|
| one process | `entelia.Runtime(folder, agents=..., effects=...)`: a standalone engine and a worker | `sdk/python/tests`, `examples/tests` |
| one machine | `entelia runtime --config runtime.yaml`: the Runtime Manager supervises the engine and workers (the entelia desktop app does the same with a window) | `sdk/python/tests` |
| [docker](docker) | `entelia-engine` (the engine, server build) and `entelia` (Python workers with the standard extensions) | built for the others |
| [compose](compose) | engine, PostgreSQL, SeaweedFS, a Python worker, and the entelia app (profile `app`) | `deploy/tests/test_compose.py` |
| [helm](helm/entelia) | one engine, workers from values, bundled or external PostgreSQL and S3, the entelia app (`app.enabled`) | `deploy/tests/test_helm.py` (rendering, and an install on kind) |

## The engine

```bash
entelia-engine serve --port 8080 --data-dir .entelia                     # standalone
entelia-engine serve --host 0.0.0.0 --port 8080 --config engine.yaml      # server: PostgreSQL, S3
entelia-engine token add ops --scope admin --config engine.yaml          # a named token
```

The engine is one process: it holds worker sessions in memory, and the store holds everything
else. A restarted engine resumes every run, and workers open new sessions on their own. Bound to
a non-loopback address, it serves only callers with a token: `--token` (or `ENTELIA_TOKEN`) is
the operator's, and named tokens carry scopes (`read`, `control`, `admin`), a run prefix, or
worker rights.

## Workers

A worker needs the engine's URL and a token. If it serves effects, it also needs an address that
agent workers can reach (`--listen 0.0.0.0:9000 --advertise http://<reachable host>:9000`). In
Kubernetes that is the pod's IP, which the chart passes as `POD_IP`.

```bash
entelia worker --url http://engine:8080 --agents mypkg.agents --effects mypkg.effects \
  --listen 0.0.0.0:9000 --advertise http://$POD_IP:9000
```

## Compose

```bash
docker build -f deploy/docker/Dockerfile.engine -t entelia-engine:local .
docker build -f deploy/docker/Dockerfile -t entelia:local .
ENTELIA_TOKEN=$(openssl rand -hex 16) ENTELIA_ENGINE_IMAGE=entelia-engine:local ENTELIA_IMAGE=entelia:local \
  docker compose -f deploy/compose/compose.yaml up -d --wait
```

## Helm

```bash
helm install e deploy/helm/entelia --set token.value=$(openssl rand -hex 16)
kubectl port-forward svc/e-entelia-engine 8080:8080      # the API at http://127.0.0.1:8080/api
helm upgrade e deploy/helm/entelia --reuse-values --set app.enabled=true   # the UI as a pod (entelia-app)
```

Workers are a list in values. Each entry is any image (any language), with its arguments,
replicas and environment.

The install test (`deploy/tests/test_helm.py`) makes a kind cluster, installs the chart with the
local images and runs the quickstart through it. On a host with few inotify instances it runs
kube-proxy without its config-file watcher, so it needs no `sysctl`.

## Delivery

A tag `vX.Y.Z` runs `.github/workflows/release.yml`: the wheel and sdist, the engine binaries,
both images on GHCR, the chart (`oci://ghcr.io/kimgreg/charts/entelia`) and the Compose bundle,
on the GitHub release. 0.0.x releases do not go to PyPI.
