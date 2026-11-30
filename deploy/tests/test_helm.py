"""The Helm chart (deploy/helm/entelia).

What must hold: the chart lints and refuses to render without a token; it renders one engine
(Recreate, the API on one Service), workers that reach it with the token and advertise their
pod's address, bundled or external storage, and the app pod only when enabled; installed on a kind
cluster, the quickstart runs to the end and `/` points to the API.
The install needs Docker, kind, kubectl, helm and the images `entelia-engine:local`,
`entelia:local`, `postgres:16-alpine`, `chrislusf/seaweedfs:4.55`; it is skipped without. On a
host with few inotify instances, kube-proxy runs without its config-file watcher. The cluster is made for the test, with its own kubeconfig, and deleted after.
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
# the locally built images; a values file, since `--set workers[0]...` would replace the whole entry
LOCAL_VALUES = """
engine: {image: {repository: entelia-engine, tag: local, pullPolicy: Never}}
tools: {image: {repository: entelia, tag: local, pullPolicy: Never}}
workers:
  - name: quickstart
    image: {repository: entelia, tag: local, pullPolicy: Never}
    dataPlanePort: 9000
    args: [worker, --path, /opt/entelia/examples, --agents, quickstart, --effects, quickstart,
           --listen, "0.0.0.0:9000", --advertise, "http://$(POD_IP):9000"]
"""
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
    assert ("StatefulSet", "t-entelia-postgres") in kinds and (
        "StatefulSet",
        "t-entelia-seaweedfs",
    ) in kinds
    engine = next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-entelia-engine"
    )
    assert engine["spec"]["replicas"] == 1 and engine["spec"]["strategy"]["type"] == "Recreate"
    prepare = engine["spec"]["template"]["spec"]["initContainers"][0]
    assert prepare["name"] == "prepare-storage"
    assert "http://t-entelia-seaweedfs:8333/entelia" in prepare["args"][0]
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


def test_the_chart_renders_the_app_when_enabled():
    names = {(d["kind"], d["metadata"]["name"]) for d in render("--set", "token.value=x")}
    assert not any(name.endswith("-app") for _, name in names)
    docs = render("--set", "token.value=x", "--set", "app.enabled=true")
    app = next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-entelia-app"
    )
    service = next(
        d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == "t-entelia-app"
    )
    container = app["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert container["image"] == "ghcr.io/kimgreg/entelia-app:0.0.1"
    assert env == {"ENTELIA_URL": "http://t-entelia-engine:8080", "HOST": "0.0.0.0", "PORT": "8790"}
    assert container["readinessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert app["spec"]["template"]["spec"]["securityContext"]["runAsNonRoot"] is True
    assert service["spec"]["ports"][0]["port"] == 8790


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
    engine = next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-entelia-engine"
    )
    assert "initContainers" not in engine["spec"]["template"]["spec"]
    config = yaml.safe_load(
        next(d for d in docs if d["kind"] == "ConfigMap")["data"]["engine.yaml"]
    )
    assert config["workspace"]["endpoint"] == "https://s3.example"
    missing = subprocess.run(["helm", "template", "t", str(CHART), "--set", "token.value=x", "--set", "postgres.bundled=false"],
                             capture_output=True, text=True)  # fmt: skip
    assert missing.returncode != 0 and "postgres.dsn" in missing.stderr


def kubectl(kubeconfig: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), *args], capture_output=True, text=True
    )


def without_watcher(kubeconfig: Path) -> None:
    """On a host with few inotify instances, kube-proxy fails watching its config file ("too many
    open files") and Services do not route. Give it the same settings as flags (no file to watch),
    then restart what could not reach the API meanwhile."""
    patch = ('[{"op":"replace","path":"/spec/template/spec/containers/0/command","value":'
             '["/usr/local/bin/kube-proxy","--kubeconfig=/var/lib/kube-proxy/kubeconfig.conf",'
             '"--hostname-override=$(NODE_NAME)","--cluster-cidr=10.244.0.0/16","--proxy-mode=iptables",'
             '"--conntrack-max-per-core=0"]}]')  # fmt: skip
    patched = kubectl(
        kubeconfig, "-n", "kube-system", "patch", "ds", "kube-proxy", "--type=json", f"-p={patch}"
    )
    assert patched.returncode == 0, patched.stderr
    assert (
        kubectl(
            kubeconfig, "-n", "kube-system", "rollout", "status", "ds/kube-proxy", "--timeout=120s"
        ).returncode
        == 0
    )
    for namespace, deployment in (
        ("kube-system", "coredns"),
        ("local-path-storage", "local-path-provisioner"),
    ):
        kubectl(kubeconfig, "-n", namespace, "rollout", "restart", f"deploy/{deployment}")
        done = kubectl(
            kubeconfig,
            "-n",
            namespace,
            "rollout",
            "status",
            f"deploy/{deployment}",
            "--timeout=180s",
        )
        assert done.returncode == 0, done.stderr


@pytest.fixture
def cluster(tmp_path):
    for tool in ("docker", "kind", "kubectl"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not available")
    for image in IMAGES:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            pytest.skip(f"{image} is not available locally")
    instances = Path("/proc/sys/fs/inotify/max_user_instances")
    few_inotify = instances.exists() and int(instances.read_text()) < 512
    name = f"entelia-test-{uuid.uuid4().hex[:6]}"
    kubeconfig = tmp_path / "kubeconfig"
    made = subprocess.run(["kind", "create", "cluster", "--name", name, "--kubeconfig", str(kubeconfig), "--wait", "180s"],
                          capture_output=True, text=True)  # fmt: skip
    try:
        assert made.returncode == 0, made.stderr[-2000:]
        if few_inotify:
            without_watcher(kubeconfig)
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
def test_the_quickstart_runs_on_the_chart(cluster, tmp_path):
    token = uuid.uuid4().hex
    values = tmp_path / "local-values.yaml"
    values.write_text(LOCAL_VALUES)
    installed = subprocess.run(
        ["helm", "--kubeconfig", str(cluster), "install", "t", str(CHART), "-f", str(values), "--set", f"token.value={token}",
         "--wait", "--timeout", "8m"], capture_output=True, text=True,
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
