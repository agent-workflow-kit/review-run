"""``tests/linux_only.py`` names real tests: a renamed test must not drop out of it silently."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.linux_only import LINUX_ONLY

ROOT = Path(__file__).resolve().parent.parent


def test_every_listed_test_exists() -> None:
    missing: list[str] = []
    for node_id in LINUX_ONLY:
        file, _, name = node_id.partition("::")
        tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
        defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        if name not in defined:
            missing.append(node_id)
    assert not missing


def test_every_entry_has_a_reason() -> None:
    assert all(len(reason) > 20 for reason in LINUX_ONLY.values())
