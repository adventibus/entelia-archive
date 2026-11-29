"""`sandbox:exec`: a shell command in the run's workspace, carried out at most once per key.

    entelia worker --effects entelia.effects.sandbox

A command can do anything, so a repeat is never assumed harmless. The policy is `deduplicated`:
the sandbox keeps a receipt per invocation key in the workspace (`.entelia/receipts/`). A repeat
with the same key returns the receipt instead of running again; a receipt that was started but
never finished means the command may have run, and the outcome is reported unknown, for an
operator to resolve.

Backends (`ENTELIA_SANDBOX`):

    local    the command runs on this host with the workspace as its folder and a scrubbed
             environment (the default; for trusted code and tests)
    docker   `docker run --rm --network none` of $ENTELIA_SANDBOX_IMAGE with the workspace at /work

The sandbox needs a filesystem workspace (a `path` grant).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from ..effect import EffectContext, EffectError, effect

MAX_OUTPUT = 64 * 1024
RECEIPTS = ".entelia/receipts"


def _receipt_path(root: Path, key: str) -> Path:
    return root / RECEIPTS / f"{hashlib.sha256(key.encode()).hexdigest()}.json"


def _command(root: Path, command: str) -> list[str]:
    backend = os.environ.get("ENTELIA_SANDBOX", "local")
    if backend == "docker":
        image = os.environ.get("ENTELIA_SANDBOX_IMAGE", "python:3.12-slim")
        return ["docker", "run", "--rm", "--network", "none", "-v", f"{root}:/work", "-w", "/work",
                image, "sh", "-c", command]  # fmt: skip
    if backend != "local":
        raise EffectError(f"unknown sandbox backend {backend!r}", "invalid")
    return ["sh", "-c", command]


def _cut(data: bytes) -> str:
    text = data[:MAX_OUTPUT].decode(errors="replace")
    return text + (f"\n... ({len(data) - MAX_OUTPUT} more bytes)" if len(data) > MAX_OUTPUT else "")


@effect("sandbox:exec", policy="deduplicated", version="1.0.0", workspace="write", timeout=900)
def exec_command(ctx: EffectContext, command: str, timeout: float = 120) -> dict:
    """Run a shell command in the workspace: exit code, stdout and stderr."""
    if ctx.workspace is None or ctx.workspace.method != "path":
        raise EffectError("the sandbox needs a workspace on a shared filesystem", "invalid")
    root = ctx.workspace.root
    receipt = _receipt_path(root, ctx.key)
    if receipt.exists():
        found = json.loads(receipt.read_text())
        if found.get("finished"):
            return found["result"]
        raise EffectError(
            f"the command for key {ctx.key} was started at {found.get('started')} and never "
            "reported: it may have run",
            "indeterminate",
        )
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({"key": ctx.key, "command": command, "started": time.time()}))
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "LANG": "C.UTF-8"}
    began = time.monotonic()
    try:
        done = subprocess.run(_command(root, command), cwd=root, env=env, capture_output=True,
                              timeout=timeout)  # fmt: skip
        result = {"exit_code": done.returncode, "stdout": _cut(done.stdout), "stderr": _cut(done.stderr),
                  "seconds": round(time.monotonic() - began, 3)}  # fmt: skip
    except subprocess.TimeoutExpired as exc:
        result = {"exit_code": None, "timed_out": True, "stdout": _cut(exc.stdout or b""),
                  "stderr": _cut(exc.stderr or b""), "seconds": timeout}  # fmt: skip
    receipt.write_text(
        json.dumps({"key": ctx.key, "command": command, "finished": time.time(), "result": result})
    )
    return result


__all__ = ["exec_command"]
