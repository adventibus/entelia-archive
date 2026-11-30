"""docs/openapi.json from the engine's routes (core/engine/src/service/api.rs): every served path and
method, so the reference cannot drift from the router. `python scripts/openapi.py` rewrites it;
tests/test_openapi.py checks it is current."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROUTES = ROOT / "core" / "engine" / "src" / "service" / "api.rs"
TARGET = ROOT / "docs" / "openapi.json"
METHODS = ("get", "post", "delete", "put", "patch")


def spec() -> dict:
    text = ROUTES.read_text()
    version = re.search(r'^version = "([^"]+)"', (ROOT / "Cargo.toml").read_text(), re.M).group(1)
    paths: dict[str, dict] = {}
    for path, handlers in re.findall(r'\.route\("([^"]+)",\s*(.+?)\)\s*$', text, re.M):
        openapi_path = re.sub(r"\{\*?([a-z_]+)\}", r"{\1}", path)
        operations = paths.setdefault(openapi_path, {})
        for method, handler in re.findall(r"\b(get|post|delete|put|patch|any)\(([a-z_]+)\)", handlers):
            for m in METHODS if method == "any" else (method,):
                if method == "any" and m not in ("get", "post"):
                    continue
                tag = (
                    "worker"
                    if path.startswith("/v3")
                    else "engine"
                    if not path.startswith("/api")
                    else "management"
                )
                operations[m] = {
                    "operationId": f"{handler}_{m}" if method == "any" else handler,
                    "tags": [tag],
                    "parameters": [
                        {"name": p, "in": "path", "required": True, "schema": {"type": "string"}}
                        for p in re.findall(r"\{\*?([a-z_]+)\}", path)
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "entelia-engine",
            "version": version,
            "description": "The engine's HTTP API: /api (management, docs/protocol.md section 7) and /v3 (workers, section 4).",
        },
        "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
        "security": [{"bearer": []}],
        "paths": dict(sorted(paths.items())),
    }


def render() -> str:
    return json.dumps(spec(), indent=2) + "\n"


if __name__ == "__main__":
    TARGET.write_text(render())
    print(f"wrote {TARGET.relative_to(ROOT)} ({len(spec()['paths'])} paths)")
    sys.exit(0)
