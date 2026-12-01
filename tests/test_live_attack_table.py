"""Every row of the plan's spike B attack table has a real-bubblewrap test, and every such test
names a row (issue #36). Runs everywhere: it reads the table and the live module, it needs no
bubblewrap."""

from __future__ import annotations

from pathlib import Path

from tests.live import test_attacks as attacks
from tests.live.harness import ATTACKS

PLAN = Path(__file__).resolve().parent.parent / "docs" / "plan.md"


def table_rows() -> list[str]:
    rows: list[str] = []
    inside = False
    for line in PLAN.read_text(encoding="utf-8").splitlines():
        if line.startswith("| Attack | Expected result |"):
            inside = True
            continue
        if inside:
            if not line.startswith("|"):
                break
            if line.startswith("|---"):
                continue
            rows.append(line.split("|")[1].strip())
    return rows


def test_the_table_is_found() -> None:
    assert len(table_rows()) >= 10


def test_every_row_has_a_live_test_and_every_live_test_a_row() -> None:
    rows = table_rows()
    assert set(rows) - set(ATTACKS) == set(), "rows without a test in tests/live/test_attacks.py"
    assert set(ATTACKS) - set(rows) == set(), "attack tests naming no row of docs/plan.md"
    for name in ATTACKS.values():
        assert callable(getattr(attacks, name))
