"""statecraft stands alone: it names no application domain and imports no package of an application.

What must hold: no source line names a domain term, an application's packages or Hangul; every
import is the standard library, statecraft itself or a declared dependency.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = sorted((ROOT / "statecraft").rglob("*.py"))
DOMAIN_WORDS = re.compile(
    r"\b(enemy|posture|doctrine|terrain|military|battlefield|ipb|map_package|command_agents|"
    r"command_mcp|command_stack|command_tools)\b",
    re.IGNORECASE,
)
HANGUL = re.compile(r"[가-힣]")
DECLARED = {"anyio", "httpx", "httpx2", "jsonschema", "mcp", "pydantic", "yaml"}


def test_no_domain_is_named():
    offenders = [
        f"{path.relative_to(ROOT)}:{n}: {line.strip()[:80]}"
        for path in SOURCE
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if DOMAIN_WORDS.search(line) or HANGUL.search(line)
    ]
    assert offenders == []


def test_imports_are_the_standard_library_itself_or_declared():
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    assert {re.split(r"[<>=\[ ]", d)[0].replace("pyyaml", "yaml") for d in declared} == DECLARED
    found = set()
    for path in SOURCE:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                found.add(node.module.split(".")[0])
    stray = sorted(found - DECLARED - {"statecraft"} - set(sys.stdlib_module_names))
    assert stray == []
