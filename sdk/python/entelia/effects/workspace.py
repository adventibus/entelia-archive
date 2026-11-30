"""Files in the run's workspace, as effects: an agent reads and changes files without holding any
storage access itself; the engine grants the effect worker the run's workspace per invocation
(a local folder or an S3 prefix).

    workspace:read    {path}                 -> {"path", "text"}          read_only
    workspace:list    {prefix}               -> ["a.txt", "src/b.py"]     read_only
    workspace:write   {path, text}           -> {"path", "bytes"}         idempotent
    workspace:edit    {path, old, new}       -> {"path", "replaced"}      idempotent
    workspace:delete  {path}                 -> {"path", "deleted"}       idempotent

`edit` replaces one exact occurrence of `old`; when `old` is gone and `new` is there, the edit was
already made (a repeat does nothing), which is what makes it idempotent.
"""

from __future__ import annotations

from ..effect import EffectContext, EffectError, effect

MAX_READ = 1_000_000


def _workspace(ctx: EffectContext):
    if ctx.workspace is None:
        raise EffectError("this run has no workspace", "invalid")
    return ctx.workspace


@effect("workspace:read", policy="read_only", version="1.0.0", workspace="read")
def read(ctx: EffectContext, path: str) -> dict:
    """Read a text file of the workspace."""
    try:
        data = _workspace(ctx).read(path)
    except FileNotFoundError as exc:
        raise EffectError(f"no file {path}", "invalid") from exc
    if len(data) > MAX_READ:
        raise EffectError(f"{path} is {len(data)} bytes; read at most {MAX_READ}", "invalid")
    return {"path": path, "text": data.decode(errors="replace")}


@effect("workspace:list", policy="read_only", version="1.0.0", workspace="read")
def list_files(ctx: EffectContext, prefix: str = "") -> list[str]:
    """List the workspace's files under a prefix."""
    return _workspace(ctx).list(prefix)


@effect("workspace:write", policy="idempotent", version="1.0.0", workspace="write")
def write(ctx: EffectContext, path: str, text: str) -> dict:
    """Write a text file (replacing it)."""
    _workspace(ctx).write(path, text)
    return {"path": path, "bytes": len(text.encode())}


@effect("workspace:edit", policy="idempotent", version="1.0.0", workspace="write")
def edit(ctx: EffectContext, path: str, old: str, new: str) -> dict:
    """Replace one exact occurrence of `old` with `new` in a file."""
    ws = _workspace(ctx)
    try:
        text = ws.read(path).decode()
    except FileNotFoundError as exc:
        raise EffectError(f"no file {path}", "invalid") from exc
    found = text.count(old) if old else 0
    if found == 0:
        if new and new in text:
            return {"path": path, "replaced": 0, "already": True}
        raise EffectError(f"{path} does not contain the text to replace", "invalid")
    if found > 1:
        raise EffectError(f"{path} contains the text {found} times; give more context", "invalid")
    ws.write(path, text.replace(old, new, 1))
    return {"path": path, "replaced": 1}


@effect("workspace:delete", policy="idempotent", version="1.0.0", workspace="write")
def delete(ctx: EffectContext, path: str) -> dict:
    """Delete a file (deleting a missing file does nothing)."""
    ws = _workspace(ctx)
    existed = ws.exists(path)
    ws.delete(path)
    return {"path": path, "deleted": existed}


__all__ = ["delete", "edit", "list_files", "read", "write"]
