"""Record the demo videos: each demo runs a standalone deployment (the Runtime Manager supervising
the engine and workers) and drives the console in a browser, with captions.

    python scripts/record_demos.py OUT_DIR [quickstart survey assistant]

Needs the engine built (cargo build -p entelia-engine -p survey-inspect), Node for the TypeScript
worker, Playwright with Chrome, and ffmpeg. The `assistant` demo calls a real model: it needs
ENTELIA_LLM_API_KEY (or OPENROUTER_API_KEY / OPENROUTER_KEY); the key stays in the environment.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entelia import Client  # noqa: E402
from entelia.engine import find, free_port  # noqa: E402

CAPTION = """
(text) => {
  let el = document.getElementById('demo-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'demo-caption';
    el.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%);max-width:900px;' +
      'background:rgba(17,20,23,.92);color:#fff;font:600 17px/1.45 system-ui,sans-serif;padding:12px 18px;' +
      'border-radius:10px;z-index:99;box-shadow:0 6px 24px rgba(0,0,0,.25);text-align:center';
    document.body.appendChild(el);
  }
  el.textContent = text;
}
"""


class Deployment:
    """`entelia runtime` with the given workers, in a temporary folder."""

    def __init__(self, workers: list[dict]) -> None:
        # a neutral folder: the processes run from it with relative commands, so what the console
        # shows names no local path
        self.folder = Path(tempfile.mkdtemp(prefix="entelia-demo-"))
        for name, target in (("examples", ROOT / "examples"), ("entelia-engine", find()),
                             ("survey-inspect", ROOT / "target" / "debug" / "survey-inspect")):  # fmt: skip
            (self.folder / name).symlink_to(target)
        self.port, api = free_port(), free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        for w in workers:
            w["command"] = [c.replace("{url}", self.url) for c in w["command"]]
        (self.folder / "runtime.yaml").write_text(json.dumps({
            "engine": {"data_dir": "data", "port": self.port, "binary": "./entelia-engine"},
            "api": {"port": api}, "workers": workers}))  # fmt: skip
        self.process = subprocess.Popen([sys.executable, "-m", "entelia", "runtime", "--config", "runtime.yaml"],
                                        cwd=self.folder, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)  # fmt: skip
        self.client = Client(self.url)
        deadline = time.monotonic() + 90
        while True:
            try:
                caps = self.client.capabilities()
                if caps["capabilities"]["process_management"] and len(self.client.workers()) == len(
                    workers
                ):
                    break
            except Exception:
                pass
            if time.monotonic() > deadline or self.process.poll() is not None:
                raise RuntimeError("the deployment did not start")
            time.sleep(0.3)

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(30)
        shutil.rmtree(self.folder, ignore_errors=True)


def worker(name: str, *args: str) -> list[str]:
    return [
        "python",
        "-m",
        "entelia",
        "--url",
        "{url}",
        "worker",
        "--path",
        ".",
        "--worker-id",
        name,
        *args,
    ]


class Recorder:
    def __init__(self, out: Path, name: str, url: str) -> None:
        from playwright.sync_api import sync_playwright

        self.out, self.name = out, name
        self.raw = Path(tempfile.mkdtemp(prefix="entelia-video-"))
        self.pw = sync_playwright().start()
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        self.browser = (
            self.pw.chromium.launch(executable_path=chrome) if chrome else self.pw.chromium.launch()
        )
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 800}, record_video_dir=str(self.raw),
                                                record_video_size={"width": 1280, "height": 800})  # fmt: skip
        self.page = self.context.new_page()
        self.page.goto(url + "/")
        self.page.wait_for_selector("text=Overview")

    def say(self, text: str, hold: float = 2.5) -> None:
        self.page.evaluate(CAPTION, text)
        self.page.wait_for_timeout(int(hold * 1000))

    def nav(self, route: str, wait: str, hold: float = 1.2) -> None:
        self.page.click(f"#nav a[data-route={route}]")
        self.page.wait_for_selector(wait, timeout=60000)
        self.page.wait_for_timeout(int(hold * 1000))

    def close(self) -> Path:
        video = self.page.video
        self.context.close()
        webm = Path(video.path())
        self.browser.close()
        self.pw.stop()
        mp4 = self.out / f"{self.name}.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm), "-c:v", "libx264", "-preset", "slow",
                        "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)], check=True)  # fmt: skip
        shutil.rmtree(self.raw, ignore_errors=True)
        return mp4


def start_run(r: Recorder, agent: str, run: str, data: dict) -> None:
    r.nav("runs", "form[data-do=start]")
    r.page.select_option("select[name=agent]", agent)
    r.page.fill("input[name=run]", run)
    r.page.fill("textarea[name=input]", json.dumps(data))
    r.page.wait_for_timeout(800)
    r.page.click("text=Start run")


def quickstart(out: Path) -> Path:
    d = Deployment(
        [
            {
                "name": "python",
                "command": worker(
                    "python-1",
                    "--agents",
                    "examples.quickstart",
                    "--effects",
                    "examples.quickstart",
                ),
            }
        ]
    )
    try:
        r = Recorder(out, "entelia-quickstart", d.url)
        r.say(
            "entelia: one engine, one console, one protocol. This is a standalone deployment on one machine.",
            3.5,
        )
        r.say(
            "The engine owns all state; a Python worker serves the quickstart's agents and effects.",
            3,
        )
        start_run(r, "quickstart:total", "demo-1", {})
        r.say(
            "quickstart:total spawns two children that call the math:add effect, joins them, then asks a person.",
            3.5,
        )
        r.page.wait_for_selector("text=The sum is 10. Multiply by?", timeout=60000)
        r.say(
            "The run waits for an answer. Nothing runs while it waits; a restart would not lose it.",
            3.5,
        )
        r.page.fill("input[name=answer]", "10")
        r.page.click("form[data-do^=answer] button")
        r.page.wait_for_selector("h2:has-text('Result')", timeout=60000)
        r.say("Answered: the run resumes and finishes with total 100.", 3)
        r.page.click(".tabs button:has-text('Invocations')")
        r.page.wait_for_selector("text=math:add")
        r.say(
            "Every effect call is journaled by the engine: its key, policy, worker and result reference.",
            4,
        )
        r.page.click(".tabs button:has-text('History')")
        r.page.wait_for_timeout(500)
        r.say("Each step is a committed transition.", 2.5)
        r.nav("registry", "text=quickstart:total")
        r.say(
            "The registry: agents declare the effects they require; workers register what they serve.",
            3.5,
        )
        r.nav("workers", "text=quickstart:add@1.0.0")
        r.say("Workers connect to the engine; effects are reached directly on their data plane.", 3)
        r.nav("processes", "text=Supervised by the Runtime Manager")
        r.say(
            "The Runtime Manager supervises the engine and worker processes; the console manages them.",
            3.5,
        )
        return r.close()
    finally:
        d.stop()


def survey(out: Path) -> Path:
    d = Deployment([
        {"name": "python-survey", "command": ["python", "examples/survey/python/survey.py", "--url", "{url}", "--worker-id", "python-survey"]},
        {"name": "typescript-inspect", "command": ["node", "examples/survey/ts/inspect.ts", "--url", "{url}", "--worker-id", "typescript-inspect"]},
        {"name": "rust-inspect", "command": ["./survey-inspect", "--url", "{url}", "--crash-marker", ".", "--worker-id", "rust-inspect"]},
    ])  # fmt: skip
    try:
        r = Recorder(out, "entelia-survey-three-languages", d.url)
        r.say(
            "One run across three languages: a Python survey, TypeScript and Rust inspectors.", 3.5
        )
        r.nav("workers", "text=survey:inspect-rs@1.0.0")
        r.say(
            "Three workers, three SDKs, one protocol. TypeScript serves survey:measure; Rust serves survey:record.",
            4,
        )
        start_run(
            r,
            "survey:run",
            "survey-1",
            {"sites": ["north", "harbor", "ridge", "delta"], "crash": ["harbor"]},
        )
        r.say(
            "The Rust inspector of 'harbor' kills its own process in the middle of its state: a power cut.",
            4,
        )
        r.page.wait_for_selector("text=Approve the survey?", timeout=120000)
        r.say(
            "The engine gave the lost step to the restarted Rust worker; the recorded measurement was reused.",
            4,
        )
        r.nav("processes", "text=rust-inspect")
        r.say("The Runtime Manager restarted the Rust worker (see its restarts).", 3.5)
        r.page.go_back()
        r.page.wait_for_selector("text=Approve the survey?", timeout=30000)
        r.page.fill("input[name=answer]", "true")
        r.page.click("form[data-do^=answer] button")
        r.page.wait_for_selector("h2:has-text('Result')", timeout=60000)
        r.say("Approved: every site inspected, by TypeScript and Rust, in one durable tree.", 3.5)
        r.page.click(".tabs button:has-text('Files')")
        r.page.wait_for_selector("text=sites/harbor.json", timeout=30000)
        r.page.click("text=sites/harbor.json")
        r.page.wait_for_timeout(800)
        r.say("Rust's survey:record wrote each finding into the run's workspace, by grant.", 3.5)
        return r.close()
    finally:
        d.stop()


def assistant(out: Path) -> Path:
    d = Deployment([{"name": "assistant", "command": worker("python-assistant",
        "--agents", "examples.assistant", "--effects", "examples.assistant",
        "--effects", "entelia.effects.llm", "--effects", "entelia.effects.workspace")}])  # fmt: skip
    try:
        r = Recorder(out, "entelia-llm-agent", d.url)
        r.say(
            "An LlmAgent: a model (openai/gpt-oss-20b) that works only by calling effects as tools.",
            3.5,
        )
        start_run(r, "assistant:calc", "assistant-1",
                  {"task": "What is 48213 + 97845? Write the number to answer.txt."})  # fmt: skip
        r.say(
            "Each model turn and each round of tool calls is a durable step through the engine.",
            3.5,
        )
        r.page.wait_for_selector("h2:has-text('Result')", timeout=180000)
        r.say("Done. The model added with math:add and wrote the file with workspace:write.", 3.5)
        r.page.click(".tabs button:has-text('Invocations')")
        r.page.wait_for_selector("text=llm:generate")
        r.say(
            "Every model call and tool call is journaled: a committed reply is never asked for again.",
            4,
        )
        r.page.click(".tabs button:has-text('Files')")
        r.page.wait_for_selector("text=answer.txt", timeout=30000)
        r.page.click("text=answer.txt")
        r.page.wait_for_timeout(800)
        r.say("The answer, in the run's workspace.", 3)
        return r.close()
    finally:
        d.stop()


DEMOS = {"quickstart": quickstart, "survey": survey, "assistant": assistant}

if __name__ == "__main__":
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    os.chdir(ROOT)
    for name in sys.argv[2:] or list(DEMOS):
        print(DEMOS[name](out), flush=True)
