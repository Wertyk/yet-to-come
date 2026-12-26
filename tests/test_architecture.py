"""Check domain imports without importing or executing a domain module."""

import ast
import sys
from pathlib import Path

import pytest

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
ALLOWED_STDLIB = sys.stdlib_module_names - {
    "asyncio",
    "http",
    "io",
    "os",
    "pathlib",
    "random",
    "secrets",
    "socket",
    "sqlite3",
    "subprocess",
    "time",
    "urllib",
}


def forbidden_domain_imports(source: str, domain: str) -> set[str]:
    """Return import names outside the allowed standard library and this domain."""
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add("." * node.level + (node.module or ""))

    return {
        module
        for module in modules
        if module.partition(".")[0] not in ALLOWED_STDLIB and module != domain and not module.startswith(f"{domain}.")
    }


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
    assert forbidden_domain_imports(source, "keeper.domain") == expected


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
    ],
)
def test_domain_rejects_external_state(module: str) -> None:
    assert forbidden_domain_imports(f"import {module}", "ghost.domain") == {module}


def test_ghost_can_import_its_own_domain() -> None:
    assert forbidden_domain_imports("from ghost.domain import loop", "ghost.domain") == set()


@pytest.mark.parametrize(
    ("domain", "path"),
    [
        pytest.param(f"{package}.domain", path, id=path.relative_to(PACKAGES).as_posix())
        for package in ("keeper", "ghost")
        for path in sorted((PACKAGES / package / "src" / package / "domain").rglob("*"))
        if path.suffix in {".py", ".pyi"}
    ],
)
def test_domain_imports_only_the_standard_library(domain: str, path: Path) -> None:
    assert not forbidden_domain_imports(path.read_text(encoding="utf-8"), domain)
