"""The engines name no provider (plan v2.4): stores, workspaces and effect providers are found
by the name a configuration gives them, through installed factories (Python entry points
`entelia.stores` and `entelia.workspaces`; Rust factories a distribution registers).

What must hold
  * the Python runtime's configuration imports no store or workspace provider; the built-in
    ones (`sqlite`, `memory`, `local`) are entry points like `postgres` and `s3` (the `python`
    effect provider, which runs the tool functions a configuration lists in process, is the
    runtime's own);
  * the Rust engine library depends on the store and workspace ports only, and its source
    mentions no provider crate; providers are linked by the distribution crate.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_python_configuration_imports_no_provider() -> None:
    tree = ast.parse((ROOT / "entelia" / "runtime" / "config.py").read_text())
    imported = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    named = [m for m in imported if "providers.store" in m or "providers.workspace" in m]
    assert not named, named


def test_the_built_in_providers_are_entry_points() -> None:
    from importlib.metadata import entry_points

    stores = {e.name for e in entry_points(group="entelia.stores")}
    workspaces = {e.name for e in entry_points(group="entelia.workspaces")}
    assert {"sqlite", "memory", "postgres"} <= stores
    assert {"fs", "local", "memory", "s3"} <= workspaces


def test_the_rust_engine_library_names_no_provider() -> None:
    engine = ROOT / "crates" / "engine"
    manifest = (engine / "Cargo.toml").read_text()
    assert not re.search(r"entelia-(store|workspace|effect)-", manifest), manifest
    for source in (engine / "src").rglob("*.rs"):
        text = source.read_text()
        found = re.findall(r"entelia_(?:store|workspace|effect)_\w+|rusqlite|postgres::|ureq", text)
        assert not found, f"{source.name}: {found}"
