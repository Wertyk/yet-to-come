"""Check layer dependencies and calls without importing or executing project code."""

import ast
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
EXTERNAL_STATE = {
    "ctypes",
    "glob",
    "http",
    "importlib",
    "io",
    "os",
    "pathlib",
    "random",
    "secrets",
    "shutil",
    "socket",
    "sqlite3",
    "ssl",
    "subprocess",
    "tempfile",
    "time",
    "urllib",
    "uuid",
}
DOMAIN_STDLIB = (
    sys.stdlib_module_names - EXTERNAL_STATE - {"asyncio", "logging", "multiprocessing", "signal", "threading"}
)
BUILTINS = {"open", "input", "print", "eval", "exec", "compile", "__import__", "breakpoint"}
CLOCK_TYPES = {"datetime.date", "datetime.datetime"}
FORBIDDEN_CALLS = {f"builtins.{name}" for name in BUILTINS} | {
    f"{cls}.{method}" for cls in CLOCK_TYPES for method in ("now", "utcnow", "today")
}
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _scope_nodes(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Visit definitions' headers here and leave their bodies in their own scopes."""
    for node in nodes:
        children = ast.iter_child_nodes(node)
        if isinstance(node, SCOPES):
            body = {node.body} if isinstance(node, ast.Lambda) else set(node.body)
            yield from _scope_nodes(child for child in children if child not in body)
            yield node
            continue
        yield node
        if isinstance(node, COMPREHENSIONS):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            yield from _scope_nodes((node.value,))
            children = (child for child in children if child is not node.value)
        yield from _scope_nodes(children)


def _qualified_name(expr: ast.expr, names: dict[str, str]) -> str:
    if isinstance(expr, ast.Name):
        return names.get(expr.id, "")
    if isinstance(expr, ast.Attribute):
        return f"{_qualified_name(expr.value, names)}.{expr.attr}"
    if isinstance(expr, ast.Call) and (cls := _qualified_name(expr.func, names)) in CLOCK_TYPES:
        return cls
    return ""


def _record_import(node: ast.Import | ast.ImportFrom, names: dict[str, str], modules: set[str]) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            root = alias.name.partition(".")[0]
            names[alias.asname or root] = alias.name if alias.asname else root
            modules.add(alias.name)
    else:
        module = "." * node.level + (node.module or "")
        for alias in node.names:
            if alias.name == "*":
                exports = {"datetime": ("datetime", "date"), "builtins": BUILTINS}.get(module, ())
                names.update((name, f"{module}.{name}") for name in exports)
            else:
                names[alias.asname or alias.name] = f"{module}.{alias.name}"
        modules.add(module)


def _inspect_scope(
    nodes: Iterable[ast.AST],
    names: dict[str, str],
    modules: set[str],
    violations: set[str],
    *,
    class_parent: dict[str, str] | None = None,
) -> None:
    nested = []
    for node in _scope_nodes(nodes):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _record_import(node, names, modules)
        elif isinstance(node, ast.Call):
            called = _qualified_name(node.func, names)
            if called in FORBIDDEN_CALLS:
                violations.add(called)
        elif isinstance(node, COMPREHENSIONS):
            steps: list[ast.AST] = []
            for clause in node.generators:
                steps.extend((clause.iter, clause.target, *clause.ifs))
            steps.extend(child for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr))
            _inspect_scope(steps, names.copy(), modules, violations)
        elif isinstance(node, SCOPES):
            nested.append(node)
            if not isinstance(node, ast.Lambda):
                names.pop(node.name, None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.pop(node.id, None)

    # A function can refer to an import later in its enclosing module.
    # Methods resolve free names in the enclosing function or module, skipping the class namespace.
    enclosing = names if class_parent is None else class_parent
    for scope in nested:
        local = enclosing.copy()
        if not isinstance(scope, ast.ClassDef):
            for arg in ast.iter_child_nodes(scope.args):
                if isinstance(arg, ast.arg):
                    local.pop(arg.arg, None)
        body = (scope.body,) if isinstance(scope, ast.Lambda) else scope.body
        _inspect_scope(
            body, local, modules, violations, class_parent=enclosing if isinstance(scope, ast.ClassDef) else None
        )


def layer_violations(source: str, layer: str) -> set[str]:
    modules: set[str] = set()
    violations: set[str] = set()
    _inspect_scope(ast.parse(source).body, {name: f"builtins.{name}" for name in BUILTINS}, modules, violations)
    if layer.endswith(".domain"):
        violations.update(
            module
            for module in modules
            if module.partition(".")[0] not in DOMAIN_STDLIB and module != layer and not module.startswith(f"{layer}.")
        )
    else:
        violations.update(module for module in modules if module.partition(".")[0] in EXTERNAL_STATE)
    return violations


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import dataclasses, httpx as client", {"httpx"}),
        ("from ytc_contract.messages import Reply", {"ytc_contract.messages"}),
        ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import pydantic", {"pydantic"}),
        ("def read():\n    from urllib.parse import urlparse", {"urllib.parse"}),
        ("from keeper.application import ports", {"keeper.application"}),
        ("import keeper.domain_extra", {"keeper.domain_extra"}),
        ("from ghost.domain import loop", {"ghost.domain"}),
        ("from .. import adapters", {".."}),
        ("from .models import World", {".models"}),
        ("from datetime import datetime\nimport collections.abc", set()),
        ("import keeper.domain\nfrom keeper.domain.world import World", set()),
    ],
)
def test_domain_import_examples(source: str, expected: set[str]) -> None:
    assert layer_violations(source, "keeper.domain") == expected


@pytest.mark.parametrize(
    "module",
    [
        "os",
        "io",
        "pathlib",
        "socket",
        "subprocess",
        "sqlite3",
        "random",
        "secrets",
        "time",
        "asyncio",
        "urllib",
        "http",
        "shutil",
        "tempfile",
        "glob",
        "ssl",
        "uuid",
        "importlib",
        "ctypes",
        "threading",
        "multiprocessing",
        "signal",
        "logging",
    ],
)
def test_domain_rejects_external_state(module: str) -> None:
    assert layer_violations(f"import {module}", "ghost.domain") == {module}


def test_ghost_can_import_its_own_domain() -> None:
    assert layer_violations("from ghost.domain import loop", "ghost.domain") == set()


@pytest.mark.parametrize(
    "module",
    [
        "os",
        "io",
        "pathlib",
        "shutil",
        "tempfile",
        "glob",
        "socket",
        "ssl",
        "sqlite3",
        "subprocess",
        "urllib",
        "http",
        "random",
        "secrets",
        "uuid",
        "time",
        "importlib",
        "ctypes",
    ],
)
def test_application_rejects_external_state(module: str) -> None:
    assert layer_violations(f"import {module} as dependency", "keeper.application") == {module}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from urllib.parse import urlparse", {"urllib.parse"}),
        ("async def run():\n    from importlib import import_module", {"importlib"}),
        ("import asyncio as tasks\nfrom typing import Protocol\nimport datetime", set()),
        ("from ghost.domain import loop\nfrom ghost.application import ports", set()),
    ],
)
def test_application_import_examples(source: str, expected: set[str]) -> None:
    assert layer_violations(source, "ghost.application") == expected


@pytest.mark.parametrize("layer", ["keeper.domain", "ghost.application"])
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import datetime\ndatetime.datetime.now()", {"datetime.datetime.now"}),
        ("import datetime as dt\ndt.datetime.utcnow()", {"datetime.datetime.utcnow"}),
        ("from datetime import datetime\ndatetime.today()", {"datetime.datetime.today"}),
        ("from datetime import date as Day\nDay.today()", {"datetime.date.today"}),
        ("import datetime as d\nd.date.today()", {"datetime.date.today"}),
        ("def run():\n    from datetime import datetime as When\n    return When.now()", {"datetime.datetime.now"}),
        ("def run():\n    return When.now()\nfrom datetime import datetime as When", {"datetime.datetime.now"}),
        ("from datetime import *\ndate.today()", {"datetime.date.today"}),
        ("import datetime as dt\ndt.date(2026, 12, 28)\ndt.datetime.fromisoformat('2026-12-28')", set()),
        ("def run(clock, reader, log):\n    clock.now()\n    clock.today()\n    reader.open()\n    log.print()", set()),
        ("from datetime import date as clock\ndef check(clock):\n    return clock.today()", set()),
        ("def one():\n    import datetime as clock\ndef two(clock):\n    return clock.datetime.now()", set()),
        ("from datetime import date as day\nday = day.today()", {"datetime.date.today"}),
        ("from datetime import datetime as clock\n[clock.now() for clock in ports]", set()),
        (
            "from datetime import date as clock\nclass View:\n"
            "    clock = port\n    def render(self): return clock.today()",
            {"datetime.date.today"},
        ),
    ],
)
def test_layer_clock_examples(layer: str, source: str, expected: set[str]) -> None:
    assert layer_violations(source, layer) == expected


@pytest.mark.parametrize("layer", ["ghost.domain", "keeper.application"])
@pytest.mark.parametrize("name", ["open", "input", "print", "eval", "exec", "compile", "__import__", "breakpoint"])
def test_layers_reject_builtin_calls(layer: str, name: str) -> None:
    for source in (
        f"{name}()",
        f"import builtins as b\nb.{name}()",
        f"from builtins import {name} as action\naction()",
    ):
        assert layer_violations(source, layer) == {f"builtins.{name}"}
    assert layer_violations(f"port.{name}()", layer) == set()
    assert layer_violations(f"def run({name}):\n    {name}()", layer) == set()


@pytest.mark.parametrize(
    ("layer", "path"),
    [
        pytest.param(f"{package}.{layer}", path, id=path.relative_to(PACKAGES).as_posix())
        for package in ("keeper", "ghost")
        for layer in ("domain", "application")
        for path in sorted((PACKAGES / package / "src" / package / layer).rglob("*"))
        if path.suffix in {".py", ".pyi"}
    ],
)
def test_layer_dependencies_and_calls(layer: str, path: Path) -> None:
    assert not layer_violations(path.read_text(encoding="utf-8"), layer)
