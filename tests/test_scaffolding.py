"""Placeholder scaffolding test.

Confirms the repository layout and test tooling are wired up before any core
logic exists. Real unit and property tests replace the need for this file as
the modules in src/core/ land.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_DIRS = [
    "src/core",
    "src/adapters",
    "src/handlers",
    "src/obs",
    "tests/properties",
    "tests/integration",
    "tests/fixtures",
    "web",
]


def test_repository_layout_exists() -> None:
    missing = [d for d in EXPECTED_DIRS if not (REPO_ROOT / d).is_dir()]
    assert not missing, f"missing expected directories: {missing}"


def test_pyproject_present() -> None:
    assert (REPO_ROOT / "pyproject.toml").is_file()
