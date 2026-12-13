"""Architecture invariants of the OraHermes fork, checked statically.

These tests parse source files instead of importing them, so they stay cheap
and cannot be broken by import side effects.  They exist so the invariants do
not have to be repeated in agent instructions:

* persistence is Oracle-only: no product module may use a local SQL database;
* the tool import chain is acyclic: ``tools/registry.py`` is a leaf, tool modules
  never import their orchestrators at import time;
* every self-registering tool is reachable through a toolset;
* the pointers named in the root ``CLAUDE.md`` still exist.
"""

import ast
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Directories that are not first-party product code: tests, shipped skill
# bundles (runtime content for end users), docs sites, JS/Go frontends, and
# environment or build output.
_NOT_PRODUCT = {
    ".git", ".venv", "venv", "node_modules", "build", "dist", "__pycache__",
    "hermes_agent.egg-info", ".worktrees",
    "tests", "skills", "optional-skills", "optional_skills",
    "website", "web", "ui-tui", "gotui",
}

# Local-database modules that must not appear in product code (Oracle only).
_LOCAL_DB_MODULES = {"sqlite3", "aiosqlite", "pysqlite3", "apsw"}

# Tools that are registered but deliberately in no toolset.  ``memory`` is the
# file-backed memory tool, disabled until it is ported to Oracle (see
# tests/test_hermes_state_oracle_only.py).
_TOOLS_WITHOUT_TOOLSET = {"memory"}

# Modules that import the tool modules; a tool importing one of them at import
# time creates an import cycle.
_ORCHESTRATORS = {"model_tools", "run_agent", "cli", "batch_runner"}


def _product_python_files():
    """Top-level modules, top-level Python packages and scripts/.

    Anything else at the root (local clones, build output, scratch dirs that
    .gitignore lists) is not product code and is never scanned.
    """
    for entry in sorted(ROOT.iterdir()):
        if entry.name in _NOT_PRODUCT:
            continue
        if entry.is_file() and entry.suffix == ".py":
            yield entry
        elif entry.is_dir() and ((entry / "__init__.py").exists() or entry.name == "scripts"):
            for dirpath, dirnames, filenames in os.walk(entry):
                dirnames[:] = [d for d in dirnames if d not in _NOT_PRODUCT]
                for name in filenames:
                    if name.endswith(".py"):
                        yield Path(dirpath) / name


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _module_level_imports(tree: ast.Module):
    """Yield ``(lineno, dotted_name)`` for imports executed at import time.

    Descends into ``try``/``if``/``with`` blocks at module level but not into
    function or class bodies, so lazy imports inside functions are allowed.
    """
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                yield node.lineno, node.module or ""
            else:
                yield node.lineno, "." * node.level + (node.module or "")
        elif isinstance(node, (ast.Try, ast.ExceptHandler, ast.If, ast.With)):
            stack.extend(ast.iter_child_nodes(node))


def test_product_code_has_no_local_database():
    offenders = []
    for path in _product_python_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(module in text for module in _LOCAL_DB_MODULES):
            continue
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            for name in names:
                if name.split(".")[0] in _LOCAL_DB_MODULES:
                    offenders.append(f"{_rel(path)}:{node.lineno} imports {name}")
    assert not offenders, (
        "OraHermes persists to Oracle only; local SQL databases must not come back "
        "(disable the upstream feature instead of porting it to SQLite):\n  "
        + "\n  ".join(sorted(offenders))
    )


def test_registry_is_a_leaf_module():
    path = ROOT / "tools" / "registry.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    non_stdlib = [
        f"tools/registry.py:{lineno} imports {name}"
        for lineno, name in _module_level_imports(tree)
        if name.startswith(".") or name.split(".")[0] not in sys.stdlib_module_names
    ]
    assert not non_stdlib, (
        "tools/registry.py is imported by every tool module and must depend on "
        "the standard library only at import time:\n  " + "\n  ".join(non_stdlib)
    )


def test_tool_modules_do_not_import_orchestrators_at_import_time():
    offenders = []
    for path in sorted((ROOT / "tools").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, name in _module_level_imports(tree):
            top = name.split(".")[0]
            if top in _ORCHESTRATORS or name.startswith(("hermes_cli.main", "gateway.run")):
                offenders.append(f"{_rel(path)}:{lineno} imports {name}")
    assert not offenders, (
        "model_tools imports every tool module, so a tool module importing its "
        "orchestrator at import time is a cycle (import it inside the function "
        "that needs it):\n  " + "\n  ".join(offenders)
    )


def _statically_registered_tools():
    """Map tool name -> module for top-level ``registry.register(name=...)`` calls.

    Mirrors ``tools.registry._module_registers_tools``: only module-body
    statements count, because that is what ``discover_builtin_tools`` loads.
    """
    found = {}
    skipped = {"__init__.py", "registry.py", "mcp_tool.py"}
    for path in sorted((ROOT / "tools").glob("*.py")):
        if path.name in skipped:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in tree.body:
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
                continue
            func = stmt.value.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == "register"
                and isinstance(func.value, ast.Name)
                and func.value.id == "registry"
            ):
                continue
            name = None
            for keyword in stmt.value.keywords:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                    name = keyword.value.value
            if name is None and stmt.value.args and isinstance(stmt.value.args[0], ast.Constant):
                name = stmt.value.args[0].value
            if isinstance(name, str):
                found[name] = _rel(path)
    return found


def test_every_registered_tool_belongs_to_a_toolset():
    import toolsets

    reachable = set(toolsets._HERMES_CORE_TOOLS)
    for spec in toolsets.TOOLSETS.values():
        reachable.update(spec.get("tools", []))

    registered = _statically_registered_tools()
    assert registered, "no registry.register() calls found; the scanner is broken"
    orphans = sorted(
        f"{name} ({module})"
        for name, module in registered.items()
        if name not in reachable and name not in _TOOLS_WITHOUT_TOOLSET
    )
    assert not orphans, (
        "tools registered in tools/*.py but listed in no toolset in toolsets.py "
        "(the model can never be offered them):\n  " + "\n  ".join(orphans)
    )


_FILE_SUFFIXES = (".py", ".sh", ".sql", ".md")


def _code_snippets(markdown: str):
    """Yield inline code spans and fenced-block lines (shell comments stripped)."""
    in_fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif in_fence:
            yield line.split(" #")[0]
        else:
            yield from re.findall(r"`([^`\n]+)`", line)


def _repo_paths_named_in(markdown: str):
    """Yield tokens in code snippets that claim to be paths inside this repo.

    A token counts if it contains a ``/`` and starts at an existing top-level
    entry, or if it names a script or document (``.py``/``.sh``/``.sql``/``.md``).
    Placeholders (``<path>``), flags, URLs, DSNs, user config files such as
    ``config.yaml`` and ``.venv/`` tools are not repo files.
    """
    top_level = {entry.name for entry in ROOT.iterdir()}
    for snippet in _code_snippets(markdown):
        for token in snippet.split():
            token = token.lstrip("@").rstrip(".,;)")
            if not token or token.startswith(("-", ".venv/", "~", "$", "/")):
                continue
            if any(ch in token for ch in "<>*{}=:"):
                continue
            if token.endswith(_FILE_SUFFIXES) or ("/" in token and token.split("/")[0] in top_level):
                yield token


def test_paths_named_in_claude_md_exist():
    claude_md = ROOT / "CLAUDE.md"
    if not claude_md.exists():
        pytest.skip("CLAUDE.md is absent in this checkout")
    named = set(_repo_paths_named_in(claude_md.read_text(encoding="utf-8")))
    missing = sorted(path for path in named if not (ROOT / path).exists())
    assert not missing, f"CLAUDE.md names paths that do not exist: {missing}"
