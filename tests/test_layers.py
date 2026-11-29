"""Layers point one way, and entelia knows no extension (architecture §3).

What must hold
  * kernel imports only kernel; sdk imports kernel and sdk; providers import kernel, sdk and
    providers; runtime adds itself; server, client, cli and testing may use all of them;
  * the core never imports an extension (`entelia/<extra>/`: agentic, mcp, console, coding,
    opensandbox, postgres, s3, each behind its extra) and never names a model; an extension uses
    the core, and another extension only where it says so (coding builds on agentic);
  * the kernel and the sdk use only the standard library and pydantic;
  * every third-party import is a declared dependency (required or an extra).
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "entelia"
ALLOWED = {
    "kernel": {"kernel"},
    "ports": {"kernel", "ports"},
    "sdk": {"kernel", "sdk"},
    "providers": {"kernel", "ports", "sdk", "providers"},
    "runtime": {"kernel", "ports", "sdk", "providers", "runtime"},
    "server": {"kernel", "ports", "sdk", "providers", "runtime", "server"},
    "client": {"client"},
    "cli": {"kernel", "ports", "sdk", "providers", "runtime", "server", "client", "cli", "worker"},
    "worker": {"kernel", "ports", "sdk", "providers", "worker"},
    "testing": {"kernel", "ports", "sdk", "providers", "runtime", "testing"},
}
LEAN: dict[str, set[str]] = {"kernel": set(), "ports": set(), "sdk": {"pydantic"}}
#: The extras' code: a folder each, in the home of the interface it plugs into, installed with
#: the extra of that name. The core must install and run without any of them.
EXTRAS: dict[str, str] = {
    "providers/store/postgres": "store-postgres",
    "providers/workspace/s3": "workspace-s3",
    "providers/effect/mcp": "effect-mcp",
    "providers/effect/opensandbox": "effect-opensandbox",
    "agents/llm": "agent-llm",
    "agents/coding": "agent-coding",
    "console": "console",
}
#: An extra other than these may use only the core; these may also use the extras named.
USES_EXTRAS = {"agents/coding": {"agents/llm"}}
#: The interfaces an extra may plug into (its name's prefix), and the front-ends.
INTERFACES = {"store", "workspace", "effect", "agent", "trace"}
FRONT_ENDS = {"server", "console"}
CORE = set(ALLOWED) | {"providers", "agents"}
IMPORT_NAMES = {"pyyaml": "yaml", "opentelemetry-api": "opentelemetry"}


def modules() -> list[tuple[str, Path]]:
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).parts
        found.append((relative[0] if len(relative) > 1 else "", path))
    return found


def imports(path: Path) -> list[tuple[str, int, str]]:
    """(top package, level, absolute module) of every import, the lazy ones too."""
    package = ["entelia", *path.relative_to(PACKAGE).parts[:-1]]
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(a.name.split(".")[0], 0, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                found.append((module.split(".")[0], 0, module))
                continue
            base = package[: len(package) - (node.level - 1)]
            target = ".".join([*base, *([module] if module else [])])
            found.append(("entelia", node.level, target))
    return found


def layer_of(module: str) -> str:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 and parts[0] == "entelia" else ""


def extra_of(path_or_module: str) -> str | None:
    """The extra folder a file or module belongs to (`providers/store/postgres`), or None."""
    parts = path_or_module.replace(".", "/").split("/")
    if parts and parts[0] == "entelia":
        parts = parts[1:]
    joined = "/".join(parts)
    return next((e for e in EXTRAS if joined == e or joined.startswith(e + "/")), None)


def test_layers_point_one_way() -> None:
    wrong = []
    for layer, path in modules():
        if not layer:
            continue
        own = extra_of(path.relative_to(PACKAGE).as_posix())
        allowed = ALLOWED.get(layer, set()) if own is None else CORE
        for top, _level, module in imports(path):
            if top != "entelia":
                continue
            target = layer_of(module)
            used = extra_of(module)
            if used is not None and used != own and used not in USES_EXTRAS.get(own or "", set()):
                wrong.append(f"{path.relative_to(ROOT)}: imports the extra {module}")
            elif own is None and layer in ALLOWED and target and target not in allowed:
                wrong.append(f"{path.relative_to(ROOT)}: {layer} imports {module}")
            elif (
                own is not None
                and own.startswith("providers/")
                and target not in ("", "kernel", "ports", "sdk", "providers")
            ):
                wrong.append(f"{path.relative_to(ROOT)}: a provider imports {module}")
    assert wrong == []


def test_extras_are_named_after_their_interface() -> None:
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    named = set(extras) - {"all", "dev"}
    wrong = [n for n in named if n not in FRONT_ENDS and n.split("-", 1)[0] not in INTERFACES]
    assert wrong == []
    assert sorted(set(EXTRAS.values()) - named) == []  # every extra folder has its extra
    for folder, extra in EXTRAS.items():
        assert (PACKAGE / folder).is_dir(), folder
        interface = extra.split("-", 1)[0]
        if interface in ("store", "workspace", "effect"):
            assert folder == f"providers/{interface}/{extra.split('-', 1)[1]}", folder
        elif interface == "agent":
            assert folder == f"agents/{extra.split('-', 1)[1]}", folder


def test_every_folder_is_a_layer() -> None:
    folders = {p.name for p in PACKAGE.iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert sorted(folders - CORE - {"console"}) == []


def test_no_extension_is_known() -> None:
    wrong = [
        f"{path.relative_to(ROOT)}: {module}"
        for layer, path in modules()
        if extra_of(path.relative_to(PACKAGE).as_posix()) is None
        for top, _l, module in imports(path)
        if top == "entelia" and extra_of(module) is not None
    ]
    assert wrong == []
    named = [
        str(path.relative_to(ROOT))
        for layer, path in modules()
        if layer in ("kernel", "sdk", "runtime")
        and re.search(r"\b(ctx\.model|ModelProvider|ChatModel|openrouter)\b", path.read_text())
    ]
    assert named == []


def test_the_kernel_and_sdk_stay_lean() -> None:
    stdlib = set(sys.stdlib_module_names)
    wrong = []
    for layer, path in modules():
        if layer not in LEAN:
            continue
        for top, _l, module in imports(path):
            if top not in stdlib and top != "entelia" and top not in LEAN[layer]:
                wrong.append(f"{path.relative_to(ROOT)}: {module}")
    assert wrong == []


def declared() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    listed = list(project["dependencies"])
    for extra in project.get("optional-dependencies", {}).values():
        listed += extra
    names = {re.split(r"[<>=\[ ;]", d)[0].lower() for d in listed}
    return {IMPORT_NAMES.get(n, n) for n in names}


def test_third_party_imports_are_declared() -> None:
    stdlib = set(sys.stdlib_module_names)
    found = {
        top
        for _layer, path in modules()
        for top, _l, _m in imports(path)
        if top and top not in stdlib and top != "entelia"
    }
    assert sorted(found - declared()) == []


#: The kernel knows execution only: none of these words appear in its code (comments included).
KERNEL_UNKNOWN = re.compile(
    r"\b(model|prompt|token|mcp|sandbox|volume|mount|docker|kubernetes|container|shell|"
    r"context window|http)\w*",
    re.IGNORECASE,
)


def test_the_kernel_knows_nothing_of_models_tools_or_infrastructure() -> None:
    found = []
    for path in sorted((PACKAGE / "kernel").rglob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if KERNEL_UNKNOWN.search(line):
                found.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert found == []


#: Where the runtime may construct a concrete provider: configuration (bootstrap), the
#: `Runtime.local` convenience, and the built-in Python provider behind `@tool` registration.
BUILDS_PROVIDERS = {
    ("config.py", "runtime_from_config"),
    ("config.py", "_python_module"),
    ("runtime.py", "local"),
    ("registry.py", "register"),
}


def test_only_bootstrap_code_builds_concrete_providers() -> None:
    found = set()
    for path in sorted((PACKAGE / "runtime").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.ImportFrom) and "providers" in (node.module or ""):
                    found.add((path.name, func.name))
        for node in tree.body:  # module level
            if isinstance(node, ast.ImportFrom) and "providers" in (node.module or ""):
                found.add((path.name, "<module>"))
    assert found <= BUILDS_PROVIDERS, found - BUILDS_PROVIDERS
