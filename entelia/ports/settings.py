"""Reading a provider's settings: what every provider factory (`entelia.stores`,
`entelia.workspaces`) and the runtime's configuration share."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")


def duration(value: Any, where: str) -> float:
    """Seconds from a number or `<n>[ms|s|m|h]` (ValueError otherwise)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
    elif isinstance(value, str) and (m := DURATION.match(value)):
        seconds = float(m.group(1)) * UNITS[m.group(2) or "s"]
    else:
        raise ValueError(f"{where} must be a duration like 30, 30s, 500ms or 5m, not {value!r}")
    if seconds < 0:
        raise ValueError(f"{where} must not be negative")
    return seconds


def known(settings: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """The settings, refused (TypeError) when one is not in `keys`."""
    unknown = sorted(set(settings) - set(keys))
    if unknown:
        raise TypeError(f"unknown settings {unknown}; known: {list(keys)}")
    return settings


def path(base: Path | None, value: Any, where: str) -> Path:
    """A path setting, relative to the configuration's folder."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where} must be a path, not {value!r}")
    p = Path(value)
    return p if p.is_absolute() or base is None else Path(base) / p


__all__ = ["duration", "known", "path"]
