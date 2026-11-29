"""The Helm chart (deploy/helm/entelia) on a kind cluster: the survey runs on it end to end.

What must hold
  * the chart lints, and refuses to render without a token;
  * installed with the bundled PostgreSQL and SeaweedFS, the API, a worker and the console
    become ready (the init step waits for the store and makes the bucket);
  * the survey's crashing child kills the pod's process; Kubernetes restarts it and the job
    completes, the person answering in the console;
  * the console shows the tree, the S3 files and the events.
Needs Docker, kind, kubectl and helm, and the images `entelia-survey:local`
(examples/survey/Dockerfile), `postgres:16-alpine`, `chrislusf/seaweedfs:4.55`; skipped without.
The cluster is made for the test, with its own kubeconfig, and deleted after.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from survey_checks import ROOT, free_port, run_the_survey, until

CHART = ROOT / "deploy" / "helm" / "entelia"
VALUES = ROOT / "deploy" / "helm" / "survey-values.yaml"
IMAGES = ["entelia-survey:local", "postgres:16-alpine", "chrislusf/seaweedfs:4.55"]


def test_the_chart_lints_and_needs_a_token() -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm is not available")
    lint = subprocess.run(["helm", "lint", str(CHART), "--set", "token.value=x"], text=True,
                          capture_output=True)  # fmt: skip
    assert lint.returncode == 0, lint.stdout
    bare = subprocess.run(["helm", "template", "t", str(CHART)], capture_output=True, text=True)
    assert bare.returncode != 0 and "require a token" in bare.stderr


@pytest.fixture
def cluster(tmp_path):
    for tool in ("docker", "kind", "kubectl", "helm"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not available")
    for image in IMAGES:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            pytest.skip(f"{image} is not available locally")
    instances = Path("/proc/sys/fs/inotify/max_user_instances")
    if instances.exists() and int(instances.read_text()) < 512:
        pytest.skip(
            "kind needs more inotify instances than this host allows (kube-proxy fails with "
            "'too many open files'): sudo sysctl fs.inotify.max_user_instances=512 "
            "fs.inotify.max_user_watches=524288"
        )
    name = f"entelia-test-{uuid.uuid4().hex[:6]}"
    kubeconfig = tmp_path / "kubeconfig"
    made = subprocess.run(
        ["kind", "create", "cluster", "--name", name, "--kubeconfig", str(kubeconfig),
         "--wait", "180s"], capture_output=True, text=True,
    )  # fmt: skip
    try:
        assert made.returncode == 0, made.stderr[-2000:]
        for image in IMAGES:  # one platform each: `kind load docker-image` fails on the
            # containerd image store when an image is a multi-platform index
            archive = tmp_path / "image.tar"
            saved = subprocess.run(["docker", "save", "--platform", "linux/amd64", image, "-o",
                                    str(archive)], capture_output=True, text=True)  # fmt: skip
            assert saved.returncode == 0, saved.stderr[-2000:]
            loaded = subprocess.run(["kind", "load", "image-archive", "--name", name,
                                     str(archive)], capture_output=True, text=True)  # fmt: skip
            assert loaded.returncode == 0, loaded.stderr[-2000:]
            archive.unlink()
        yield kubeconfig
    finally:
        subprocess.run(["kind", "delete", "cluster", "--name", name], capture_output=True)


def kubectl(kubeconfig: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["kubectl", "--kubeconfig", str(kubeconfig), *args],
                          capture_output=True, text=True)  # fmt: skip


def port_forward(kubeconfig: Path, service: str, port: int) -> tuple[subprocess.Popen, int]:
    local = free_port()
    process = subprocess.Popen(
        ["kubectl", "--kubeconfig", str(kubeconfig), "port-forward", f"svc/{service}",
         f"{local}:{port}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    return process, local


@pytest.mark.timeout(1200)
def test_the_survey_runs_on_the_chart(cluster) -> None:
    token = uuid.uuid4().hex
    installed = subprocess.run(
        ["helm", "--kubeconfig", str(cluster), "install", "t", str(CHART), "-f", str(VALUES),
         "--set", f"token.value={token}", "--wait", "--timeout", "6m"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert installed.returncode == 0, installed.stderr[-3000:]
    forwards = []
    try:
        api_pf, api_port = port_forward(cluster, "t-entelia-api", 8080)
        console_pf, console_port = port_forward(cluster, "t-entelia-console", 8790)
        forwards += [api_pf, console_pf]
        headers = {"Authorization": f"Bearer {token}"}
        until(lambda: httpx.get(f"http://127.0.0.1:{api_port}/health", timeout=2).is_success)
        with (
            httpx.Client(base_url=f"http://127.0.0.1:{api_port}", headers=headers,
                         timeout=30) as api,
            httpx.Client(base_url=f"http://127.0.0.1:{console_port}", headers=headers,
                         timeout=30) as console,
        ):  # fmt: skip
            assert httpx.get(f"http://127.0.0.1:{api_port}/agents").status_code == 401
            run_the_survey(api, console, "survey-helm")
    finally:
        for process in forwards:
            process.terminate()
    pods = json.loads(kubectl(cluster, "get", "pods", "-o", "json").stdout)["items"]
    restarts = sorted(
        status["restartCount"]
        for pod in pods
        if pod["metadata"]["labels"].get("app.kubernetes.io/component") in ("api", "workers")
        for status in pod["status"]["containerStatuses"]
    )
    assert restarts == [0, 1]  # the crash took one pod's process down, once
