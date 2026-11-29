"""The console in a browser, against a standalone deployment (Runtime Manager, engine, worker):
start a run, answer its question, read its result, and manage a process."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from entelia import Client
from entelia.engine import free_port
from entelia.testing import engine_available

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[2]
CHROME = (
    os.environ.get("ENTELIA_TEST_CHROME")
    or shutil.which("google-chrome")
    or shutil.which("chromium")
)
SHOTS = os.environ.get("ENTELIA_CONSOLE_SHOTS")

pytestmark = pytest.mark.skipif(not engine_available(), reason="build the engine first")


@pytest.fixture
def deployment(tmp_path):
    port, api = free_port(), free_port()
    (tmp_path / "runtime.yaml").write_text(json.dumps({
        "engine": {"data_dir": "data", "port": port, "binary": os.environ["ENTELIA_ENGINE_BIN"]},
        "api": {"port": api},
        "workers": [{"name": "demo", "command": [sys.executable, "-m", "entelia", "--url", f"http://127.0.0.1:{port}", "worker",
                     "--path", str(ROOT), "--agents", "tests.sdk.demo:Add,Total", "--effects", "tests.sdk.demo:add"]}],
    }))  # fmt: skip
    manager = subprocess.Popen([sys.executable, "-m", "entelia", "runtime", "--config", "runtime.yaml"],
                               cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # fmt: skip
    client = Client(f"http://127.0.0.1:{port}")
    deadline = time.monotonic() + 60
    while True:
        try:
            if (
                client.capabilities()["capabilities"]["process_management"]
                and len(client.workers()) == 1
            ):
                break
        except Exception:
            pass
        assert time.monotonic() < deadline and manager.poll() is None
        time.sleep(0.2)
    yield f"http://127.0.0.1:{port}", client
    manager.terminate()
    manager.wait(20)


def test_the_console_runs_a_job_end_to_end(deployment, tmp_path):
    url, client = deployment
    errors: list[str] = []
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME) if CHROME else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        page.on("pageerror", lambda e: errors.append(str(e)))

        def shot(name: str) -> None:
            if SHOTS:
                Path(SHOTS).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=f"{SHOTS}/{name}.png", full_page=True)

        page.goto(url + "/")
        page.wait_for_selector("text=Overview")
        page.wait_for_selector("text=process_management")
        assert page.is_visible("#nav-processes")
        shot("overview")

        page.click("#nav a[data-route=runs]")
        page.wait_for_selector("form[data-do=start]")
        page.select_option("select[name=agent]", "demo:total")
        page.fill("input[name=run]", "console-1")
        page.click("text=Start run")
        page.wait_for_selector("text=Multiply by?", timeout=20000)
        shot("question")
        page.fill("input[name=answer]", "10")
        page.click("form[data-do^=answer] button")
        page.wait_for_selector("h2:has-text('Result')", timeout=20000)
        assert client.run("console-1")["result"] == {"total": 100}
        assert '"total": 100' in page.inner_text("main")
        shot("run")
        page.click(".tabs button:has-text('Invocations')")
        page.wait_for_selector("text=math:add")

        page.click("#nav a[data-route=registry]")
        page.wait_for_selector("text=demo:total")
        assert "math:add" in page.inner_text("main")
        page.click("#nav a[data-route=workers]")
        page.wait_for_selector("text=demo:add@1.0.0")

        page.click("#nav a[data-route=processes]")
        page.wait_for_selector("text=Supervised by the Runtime Manager")
        page.click("button[data-do='logs|demo']")
        page.wait_for_selector("text=Logs of demo")
        shot("processes")
        page.once("dialog", lambda d: d.accept())
        page.click("button[data-do='proc|demo|restart']")
        deadline = time.monotonic() + 30
        while not any(p["name"] == "demo" and p["status"] == "running" and p["started"]
                      for p in client._call("GET", "/api/runtime/processes")):  # fmt: skip
            assert time.monotonic() < deadline
            time.sleep(0.2)

        page.click("#nav a[data-route=settings]")
        page.wait_for_selector("text=API token")
        page.set_viewport_size({"width": 390, "height": 800})
        page.click("#nav a[data-route=runs]")
        page.wait_for_selector("text=console-1")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        shot("runs-phone")
        browser.close()
    assert errors == []
