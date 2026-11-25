"""Run a task: a workspace, an agent built from a profile, and an ADK Runner.

    harness = Harness(domain, models)
    async with harness.open(task) as s:
        await s.start()                    # runs until the agent finishes or waits for a person
        if s.status == "waiting":
            await s.resume("B")            # answer the pending adk_request_input
        s.report                           # verifier results over the workspace

Finish gate: when the agent stops but required artifacts are missing or invalid, the harness
tells it which ones (up to `nudges` times). Nothing is ever filled in for the agent.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from .domain import Domain
from .harness import AgentBuilder
from .models import ModelFactory
from .trace import Recorder
from .verify import Report, check_artifacts, verify

REQUEST_INPUT = "adk_request_input"


@dataclass
class Task:
    id: str
    profile: str
    prompt: str
    seed: dict[str, Any] = field(default_factory=dict)  # workspace path -> text or JSON value
    seed_dir: str = ""  # copied into the workspace first (relative to the task file)
    expect: dict[str, str] = field(default_factory=dict)  # artifact path -> type
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str) -> Task:
        path = Path(path)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        seed_dir = data.get("seed_dir", "")
        if seed_dir:
            seed_dir = str((path.parent / seed_dir).resolve())
        return cls(
            id=str(data.get("id") or path.stem),
            profile=data["profile"],
            prompt=data["prompt"],
            seed=dict(data.get("seed") or {}),
            seed_dir=seed_dir,
            expect=dict(data.get("expect") or {}),
            meta=dict(data.get("meta") or {}),
        )


@dataclass
class Pending:
    call_id: str
    name: str
    args: dict[str, Any]

    @property
    def question(self) -> str:
        return str(self.args.get("message", ""))


HumanFn = Callable[[Pending], Any]  # returns an answer, or None to leave the run waiting


class Session:
    def __init__(self, harness: Harness, task: Task, workspace: Path) -> None:
        self.harness = harness
        self.task = task
        self.workspace = workspace
        self.recorder = Recorder()
        self.builder = AgentBuilder(harness.domain, harness.models, self.recorder)
        self.status = "new"  # new | running | waiting | ok | failed
        self.final_text = ""
        self.error = ""
        self.pending: Pending | None = None
        self.answers: list[dict[str, Any]] = []
        self.nudges_used = 0
        self.report: Report | None = None
        self._runner: Runner | None = None
        self._session_id = ""
        self._user = "user"

    # ---- lifecycle ---------------------------------------------------------------------
    async def _open(self) -> None:
        profile = self.harness.domain.profile(self.task.profile)
        agent = self.builder.build(profile.name, self.workspace)
        self._max_calls = profile.max_llm_calls
        service = InMemorySessionService()
        self._runner = Runner(app_name="command_framework", agent=agent, session_service=service)
        sess = await service.create_session(app_name="command_framework", user_id=self._user)
        self._session_id = sess.id

    async def close(self) -> None:
        self._save()
        await self.builder.close()
        if self._runner is not None:
            close = getattr(self._runner, "close", None)
            if close is not None:
                with suppress(Exception):
                    await close()

    # ---- driving -------------------------------------------------------------------------
    async def start(self) -> Session:
        await self._drive(
            types.Content(role="user", parts=[types.Part.from_text(text=self.task.prompt)])
        )
        return await self._settle()

    async def resume(self, answer: Any) -> Session:
        if self.status != "waiting" or self.pending is None:
            raise RuntimeError(f"session is not waiting (status {self.status})")
        p, self.pending = self.pending, None
        self.answers.append({"question": p.question, "answer": answer})
        part = types.Part(
            function_response=types.FunctionResponse(
                id=p.call_id, name=p.name, response={"result": answer}
            )
        )
        await self._drive(types.Content(role="user", parts=[part]))
        return await self._settle()

    async def _settle(self) -> Session:
        """Auto-answer through the harness human channel; apply the finish gate; verify."""
        while True:
            if (
                self.status == "waiting"
                and self.harness.human is not None
                and self.pending is not None
            ):
                answer = self.harness.human(self.pending)
                if answer is not None:
                    p, self.pending = self.pending, None
                    self.answers.append({"question": p.question, "answer": answer})
                    part = types.Part(
                        function_response=types.FunctionResponse(
                            id=p.call_id, name=p.name, response={"result": answer}
                        )
                    )
                    await self._drive(types.Content(role="user", parts=[part]))
                    continue
            if self.status == "ok" and self.task.expect:
                bad = [
                    c
                    for c in check_artifacts(
                        self.workspace, self.harness.domain.types, self.task.expect
                    )
                    if not c.ok
                ]
                if bad and self.nudges_used < self.harness.nudges:
                    self.nudges_used += 1
                    lines = "\n".join(
                        f"- {c.name.removeprefix('artifact:')}: {c.detail}" for c in bad
                    )
                    msg = (
                        "Not finished. These required artifacts are missing or invalid:\n"
                        f"{lines}\nFix them, validate, then finish."
                    )
                    await self._drive(
                        types.Content(role="user", parts=[types.Part.from_text(text=msg)])
                    )
                    continue
                if bad:
                    self.status, self.error = "failed", "required artifacts missing or invalid"
            break
        if self.status in ("ok", "failed"):
            self.report = verify(
                self.workspace,
                self.harness.domain.types,
                self.task.expect,
                episodes=self.recorder.episodes(),
            )
        return self

    async def _drive(self, message: types.Content) -> None:
        assert self._runner is not None
        self.status = "running"
        root = self._runner.agent.name
        try:
            async for ev in self._runner.run_async(
                user_id=self._user,
                session_id=self._session_id,
                new_message=message,
                run_config=RunConfig(max_llm_calls=self._max_calls),
            ):
                if ev.error_message:
                    self.error = ev.error_message
                if ev.long_running_tool_ids and ev.content:
                    for part in ev.content.parts or []:
                        fc = part.function_call
                        if fc and fc.id in ev.long_running_tool_ids:
                            self.pending = Pending(
                                call_id=fc.id, name=fc.name or "", args=dict(fc.args or {})
                            )
                if ev.author == root and ev.is_final_response() and ev.content:
                    text = "".join(p.text or "" for p in ev.content.parts or [] if not p.thought)
                    if text:
                        self.final_text = text
        except LlmCallsLimitExceededError as exc:
            self.status, self.error = "failed", f"model call limit reached: {exc}"
            return
        except Exception as exc:  # a crashed tool server or model endpoint ends the run, visibly
            self.status, self.error = "failed", f"{type(exc).__name__}: {exc}"
            return
        self.status = "waiting" if self.pending else ("failed" if self.error else "ok")

    # ---- output ----------------------------------------------------------------------------
    def sft_rows(self) -> list[dict[str, Any]]:
        meta = {
            "task": self.task.id,
            "status": self.status,
            "score": self.report.score if self.report else None,
        }
        return [ep.to_sft_row(meta) for ep in self.recorder.episodes()]

    def _save(self) -> None:
        out = self.workspace / ".command_framework"
        out.mkdir(exist_ok=True)
        self.recorder.dump(out / "calls.jsonl")
        summary = {
            "task": self.task.id,
            "profile": self.task.profile,
            "status": self.status,
            "error": self.error,
            "final_text": self.final_text,
            "answers": self.answers,
            "pending": self.pending.__dict__ if self.pending else None,
            "report": [c.__dict__ for c in self.report.checks] if self.report else None,
        }
        (out / "session.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )


class Harness:
    def __init__(
        self,
        domain: Domain,
        models: ModelFactory,
        *,
        human: HumanFn | None = None,
        runs_dir: Path | str | None = None,
        nudges: int = 2,
    ) -> None:
        self.domain = domain
        self.models = models
        self.human = human
        self.runs_dir = Path(runs_dir) if runs_dir else None
        self.nudges = nudges

    def make_workspace(self, task: Task, workspace: Path | None = None) -> Path:
        if workspace is None:
            base = self.runs_dir or Path.cwd() / "runs"
            workspace = base / f"{task.id}-{uuid.uuid4().hex[:8]}"
        workspace.mkdir(parents=True, exist_ok=True)
        if task.seed_dir:
            shutil.copytree(task.seed_dir, workspace, dirs_exist_ok=True)
        for rel, value in task.seed.items():
            path = workspace / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        (workspace / "artifacts").mkdir(exist_ok=True)
        return workspace.resolve()

    @asynccontextmanager
    async def open(self, task: Task, workspace: Path | None = None):
        session = Session(self, task, self.make_workspace(task, workspace))
        await session._open()
        try:
            yield session
        finally:
            await session.close()

    async def run(self, task: Task, workspace: Path | None = None) -> Session:
        """Start and settle in one call (batch use)."""
        async with self.open(task, workspace) as s:
            await s.start()
        return s

    @staticmethod
    def fork_workspace(src: Path, dst: Path) -> Path:
        """A workspace copy: the basis for branching a run or for a human edit."""
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".command_framework"))
        return dst.resolve()
