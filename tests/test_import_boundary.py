"""Module-boundary guard: nothing under ``src/core/`` may touch the AWS SDK.

The single most important structural rule in design.md ("Module boundaries") is
that AWS never appears below the adapter layer. ``core`` is pure Python with
zero ``boto3``/``botocore`` imports so its logic can be unit- and
property-tested over in-memory data in milliseconds.

This test parses every ``.py`` file under ``src/core/`` and fails if any of them
imports ``boto3`` or ``botocore`` (directly or as a submodule). It is the
authoritative, path-scoped enforcement of the boundary; ruff provides a
complementary style-level check.

Validates: Requirement 9.1 (all totals arithmetic is integer minor-unit and
lives in the pure core layer, independent of any AWS SDK).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

BANNED_ROOTS = {"boto3", "botocore"}

CORE_DIR = Path(__file__).resolve().parent.parent / "src" / "core"


def _core_modules() -> list[Path]:
    return sorted(CORE_DIR.rglob("*.py"))


def _banned_imports(tree: ast.AST) -> list[str]:
    """Return the names of any banned modules imported in ``tree``."""
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in BANNED_ROOTS:
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            # node.module is None for "from . import x"; skip those.
            if node.module:
                root = node.module.split(".", 1)[0]
                if root in BANNED_ROOTS:
                    offenders.append(node.module)
    return offenders


def test_core_dir_exists() -> None:
    assert CORE_DIR.is_dir(), f"expected core package at {CORE_DIR}"


@pytest.mark.parametrize("module_path", _core_modules(), ids=lambda p: p.name)
def test_core_module_does_not_import_aws_sdk(module_path: Path) -> None:
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))
    offenders = _banned_imports(tree)
    assert not offenders, (
        f"{module_path} imports forbidden AWS SDK module(s): {', '.join(offenders)}. "
        "Modules under src/core/ must stay pure (no boto3 / botocore)."
    )
