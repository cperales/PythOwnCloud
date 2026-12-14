"""
The domain and application layers import nothing from the web framework, the
database driver or the server's infrastructure (issue #24), so they can be used
as a library and tested without HTTP.
"""

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parent.parent / "pythowncloud"
FORBIDDEN = (
    "fastapi", "starlette", "aiosqlite", "sqlite3", "pydantic", "pydantic_settings",
    "cachetools", "jinja2", "uvicorn",
    "pythowncloud.config", "pythowncloud.db", "pythowncloud.infrastructure",
    "pythowncloud.routers", "pythowncloud.helpers", "pythowncloud.main",
)
MODULES = sorted(
    p for layer in ("domain", "application") for p in (PACKAGE / layer).rglob("*.py")
)


def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module


def test_layers_exist():
    assert MODULES


@pytest.mark.parametrize("module", MODULES, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_no_framework_imports(module):
    bad = [
        name for name in _imports(module)
        if any(name == f or name.startswith(f + ".") for f in FORBIDDEN)
    ]
    assert bad == []
