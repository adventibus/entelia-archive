"""The Helm chart (deploy/helm/entelia).

What must hold: the chart lints and refuses to render without a token; it renders one engine
(Recreate, the console and API on one Service), workers that reach it with the token and
advertise their pod's address, and bundled or external storage; installed on a kind cluster, the
quickstart runs to the end and the console is served.
The install needs Docker, kind, kubectl, helm, the images `entelia-engine:local`, `entelia:local`,
`postgres:16-alpine`, `chrislusf/seaweedfs:4.55`, and enough inotify instances for kind
(`sudo sysctl fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288`); it is
skipped without. The cluster is made for the test, with its own kubeconfig, and deleted after.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

from entelia import Client

from .quickstart_checks import ROOT, free_port, run_the_quickstart, until

CHART = ROOT / "deploy" / "helm" / "entelia"
IMAGES = ["entelia-engine:local", "entelia:local", "postgres:16-alpine", "chrislusf/seaweedfs:4.55"]
LOCAL = ["--set", "engine.image.repository=entelia-engine", "--set", "engine.image.tag=local",
         "--set", "workers[0].image.repository=entelia", "--set", "workers[0].image.tag=local"]  # fmt: skip
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not available")


def render(*args: str) -> list[dict]:
    out = subprocess.run(
        ["helm", "template", "t", str(CHART), *args], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def test_the_chart_lints_and_needs_a_token():
    lint = subprocess.run(
        ["helm", "lint", str(CHART), "--set", "token.value=x"], capture_output=True, text=True
    )
    assert lint.returncode == 0, lint.stdout
    bare = subprocess.run(["helm", "template", "t", str(CHART)], capture_output=True, text=True)
    assert bare.returncode != 0 and "requires a token" in bare.stderr


def test_the_chart_renders_an_engine_and_workers():
    docs = render("--set", "token.value=x")
    kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
    assert ("Deployment", "t-entelia-engine") in kinds and ("Service", "t-entelia-engine") in kinds
    assert ("Deployment", "t-entelia-worker-quickstart") in kinds
    assert ("StatefulSet", "t-entelia-postgres") in kinds and ("Job", "t-entelia-bucket") in kinds
    engine = next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-entelia-engine"
    )
    assert engine["spec"]["replicas"] == 1 and engine["spec"]["strategy"]["type"] == "Recreate"
    container = engine["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "ghcr.io/kimgreg/entelia-engine:0.0.3"
    assert container["args"][:3] == ["serve", "--config", "/etc/entelia/engine.yaml"]
    config = next(d for d in docs if d["kind"] == "ConfigMap")["data"]["engine.yaml"]
    parsed = yaml.safe_load(config)
    assert (
        parsed["store"]["provider"] == "postgres"
        and parsed["workspace"]["endpoint"] == "http://t-entelia-seaweedfs:8333"
    )
    worker = next(d for d in docs if d["metadata"]["name"] == "t-entelia-worker-quickstart")
    env = {e["name"]: e for e in worker["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["ENTELIA_URL"]["value"] == "http://t-entelia-engine:8080"
    assert env["ENTELIA_TOKEN"]["valueFrom"]["secretKeyRef"]["name"] == "t-entelia-token"
    assert env["POD_IP"]["valueFrom"]["fieldRef"]["fieldPath"] == "status.podIP"
    assert "http://$(POD_IP):9000" in worker["spec"]["template"]["spec"]["containers"][0]["args"]


def test_external_storage_renders_without_bundled_pods():
    docs = render(
        "--set",
        "token.value=x",
        "--set",
        "postgres.bundled=false",
        "--set",
        "postgres.dsn=postgresql://db/x",
        "--set",
        "s3.bundled=false",
        "--set",
        "s3.endpoint=https://s3.example",
        "--set",
        "s3.createBucket=false",
    )
    assert not any(d["kind"] in ("StatefulSet", "Job") for d in docs)
    config = yaml.safe_load(
        next(d for d in docs if d["kind"] == "ConfigMap")["data"]["engine.yaml"]
    )
    assert config["workspace"]["endpoint"] == "https://s3.example"
    missing = subprocess.run(["helm", "template", "t", str(CHART), "--set", "token.value=x", "--set", "postgres.bundled=false"],
                             capture_output=True, text=True)  # fmt: skip
    assert missing.returncode != 0 and "postgres.dsn" in missing.stderr


@pytest.fixture
def cluster(tmp_path):
    for tool in ("docker", "kind", "kubectl"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not available")
    for image in IMAGES:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            pytest.skip(f"{image} is not available locally")
    instances = Path("/proc/sys/fs/inotify/max_user_instances")
    if instances.exists() and int(instances.read_text()) < 512:
        pytest.skip(
            "kind needs more inotify instances than this host allows: "
            "sudo sysctl fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288"
        )
    name = f"entelia-test-{uuid.uuid4().hex[:6]}"
    kubeconfig = tmp_path / "kubeconfig"
    made = subprocess.run(["kind", "create", "cluster", "--name", name, "--kubeconfig", str(kubeconfig), "--wait", "180s"],
                          capture_output=True, text=True)  # fmt: skip
    try:
        assert made.returncode == 0, made.stderr[-2000:]
        for image in IMAGES:
            archive = tmp_path / "image.tar"
            saved = subprocess.run(["docker", "save", "--platform", "linux/amd64", image, "-o", str(archive)],
                                   capture_output=True, text=True)  # fmt: skip
            assert saved.returncode == 0, saved.stderr[-2000:]
            loaded = subprocess.run(
                ["kind", "load", "image-archive", "--name", name, str(archive)],
                capture_output=True,
                text=True,
            )
            assert loaded.returncode == 0, loaded.stderr[-2000:]
            archive.unlink()
        yield kubeconfig
    finally:
        subprocess.run(["kind", "delete", "cluster", "--name", name], capture_output=True)


@pytest.mark.timeout(1200)
def test_the_quickstart_runs_on_the_chart(cluster):
    token = uuid.uuid4().hex
    installed = subprocess.run(
        ["helm", "--kubeconfig", str(cluster), "install", "t", str(CHART), *LOCAL, "--set", f"token.value={token}",
         "--set", "engine.image.pullPolicy=Never", "--wait", "--timeout", "8m"], capture_output=True, text=True,
    )  # fmt: skip
    assert installed.returncode == 0, installed.stderr[-3000:]
    port = free_port()
    forward = subprocess.Popen(["kubectl", "--kubeconfig", str(cluster), "port-forward", "svc/t-entelia-engine", f"{port}:8080"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
    try:
        client = Client(f"http://127.0.0.1:{port}", token=token)
        until(lambda: client.health())
        assert client.capabilities()["store"] == "postgres"
        run_the_quickstart(client, "helm-1")
    finally:
        forward.terminate()
