"""Every test (engine conformance, SDK, examples) runs the engine this repository builds
(`cargo build -p entelia-engine`) unless ENTELIA_ENGINE_BIN names another."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if not os.environ.get("ENTELIA_ENGINE_BIN"):
    built = [
        p
        for p in (ROOT / "target" / k / "entelia-engine" for k in ("release", "debug"))
        if p.is_file()
    ]
    if built:
        os.environ["ENTELIA_ENGINE_BIN"] = str(max(built, key=lambda p: p.stat().st_mtime))
