"""Memory value types: a name -> JSON Schema registry.

Types live as data (`registry/types/*.json`, one file per type):

    {"name": "key_terrain", "description": "...", "schema": {...JSON Schema...}}

A memory key is bound to a type by the node that writes it. Writes are validated
against the schema; a failed write is returned to the agent as a tool error so the
agent can fix it. Nothing is repaired or filled in silently.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema


@dataclass(frozen=True)
class TypeSpec:
    name: str
    description: str = ""
    schema: dict[str, Any] = field(default_factory=dict)

    def validate(self, value: Any) -> list[str]:
        """Return human-readable schema errors (empty when valid)."""
        if not self.schema:
            return []
        validator = jsonschema.Draft202012Validator(self.schema)
        errors = sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
        out = []
        for err in errors[:10]:
            where = "/".join(str(p) for p in err.absolute_path) or "(root)"
            out.append(f"{where}: {err.message}")
        return out

    def summary(self, max_chars: int = 1200) -> str:
        """Compact schema text for prompts."""
        text = json.dumps(self.schema, ensure_ascii=False, separators=(",", ":"))
        if len(text) > max_chars:
            text = text[:max_chars] + "...(schema truncated)"
        return text


class TypeRegistry:
    def __init__(self, types: dict[str, TypeSpec] | None = None) -> None:
        self._types: dict[str, TypeSpec] = dict(types or {})

    def add(self, spec: TypeSpec) -> None:
        if spec.name in self._types:
            raise ValueError(f"duplicate type: {spec.name}")
        jsonschema.Draft202012Validator.check_schema(spec.schema or {})
        self._types[spec.name] = spec

    def get(self, name: str | None) -> TypeSpec | None:
        if name is None:
            return None
        try:
            return self._types[name]
        except KeyError:
            raise KeyError(f"unknown type: {name}") from None

    def __contains__(self, name: str) -> bool:
        return name in self._types

    def names(self) -> list[str]:
        return sorted(self._types)

    @classmethod
    def load_dir(cls, path: Path) -> TypeRegistry:
        reg = cls()
        if not path.exists():
            return reg
        for file in sorted(path.glob("*.json")):
            data = json.loads(file.read_text(encoding="utf-8"))
            reg.add(
                TypeSpec(
                    name=data.get("name") or file.stem,
                    description=data.get("description", ""),
                    schema=data.get("schema", {}),
                )
            )
        return reg


# ---- artifact files (shared by the artifacts MCP server and verifiers) ----
def _inside(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    if root not in path.parents and path != root:
        raise ValueError(f"path {rel} is outside the workspace")
    return path


def check_file(root: Path, types: TypeRegistry, rel: str, type_name: str) -> dict[str, Any]:
    """Shared by the MCP tool and by command_framework.verify."""
    path = _inside(root, rel)
    if not path.exists():
        return {"ok": False, "path": rel, "type": type_name, "errors": ["file does not exist"]}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "path": rel, "type": type_name, "errors": [f"invalid JSON: {exc}"]}
    spec = types.get(type_name)
    errors = spec.validate(value) if spec else []
    return {"ok": not errors, "path": rel, "type": type_name, "errors": errors}
