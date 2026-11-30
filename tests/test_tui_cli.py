"""``review-run tui``: flags, refusals and the read-only store path (interface.md, TUI; D-43)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from review_run import cli, tui
from review_run.store import Store, default_state_root
from review_run.store_schema import MIGRATIONS
from tests.helpers import run_cli
from tests.test_list_read_only import populate, snapshot


@pytest.fixture
def root() -> Path:
    return default_state_root()


class Tty:
    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """stdin and stdout are terminals; the curses driver is replaced by a recorder, so what runs
    is everything before the screen: flags, the terminal check and the first read."""
    calls: list[Any] = []
    check = tui.check_terminal
    monkeypatch.setattr(tui, "check_terminal", lambda _i, _o, env: check(Tty(), Tty(), env))
    monkeypatch.setenv("TERM", "xterm")

    def fake_run(t: tui.Tui, refresh_s: float, **_: Any) -> int:
        calls.append((t, refresh_s))
        return 0

    monkeypatch.setattr(tui, "run_curses", fake_run)
    return calls


# ---- refusals ---------------------------------------------------------------------------


def test_not_a_terminal_is_a_usage_error_and_reads_nothing(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    before = snapshot(root)
    res = run_cli(capsys, "tui")
    assert res.code == 2
    assert res.err.startswith("review-run: usage: tui needs a terminal")
    assert snapshot(root) == before


def test_not_a_terminal_with_no_store_creates_nothing(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    res = run_cli(capsys, "tui")
    assert res.code == 2
    assert not root.exists()


def test_dumb_terminal_is_a_usage_error(
    terminal: list[Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TERM", "dumb")
    assert run_cli(capsys, "tui").code == 2
    monkeypatch.delenv("TERM")
    assert run_cli(capsys, "tui").code == 2
    assert terminal == []


def test_json_is_a_usage_error(terminal: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    res = run_cli(capsys, "--json", "tui")
    assert res.code == 2
    assert res.envelope()["error"]["code"] == "usage"
    assert run_cli(capsys, "tui", "--json").code == 2
    assert terminal == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--page-size", "0"],
        ["--page-size", "501"],
        ["--page-size", "x"],
        ["--page-size", "-1"],
        ["--refresh", "500ms"],
        ["--refresh", "fast"],
        ["--refresh", "-1s"],
        ["--refresh", "2d"],
        ["--refresh", "30d"],
        ["--limit", "5"],
        ["--head", "a" * 40],
        ["--since", "yesterday"],
        ["--state", "bogus"],
        ["--dry-run"],
        ["--actor", "human:x"],
        ["--hook", "pre-run=true"],
        ["--read-only"],
        ["--pr", "x"],
        ["--cursor", "x"],
        ["extra"],
    ],
)
def test_bad_flags_are_usage_errors(
    argv: list[str], terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(capsys, "tui", *argv).code == 2
    assert terminal == []


def test_an_invalid_config_is_config_invalid(
    terminal: list[Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("not: [valid\n")
    res = run_cli(capsys, "--config", str(bad), "tui")
    assert res.code == 2
    assert terminal == []


def test_too_many_label_filters_is_a_usage_error_before_the_screen(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    argv = [x for i in range(51) for x in ("--label", f"k{i}=v")]
    assert run_cli(capsys, "tui", *argv).code == 2
    assert terminal == []


# ---- the store is read like list --read-only ---------------------------------------------


def test_a_missing_store_exits_23_before_the_screen_and_creates_nothing(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    res = run_cli(capsys, "tui")
    assert res.code == 23
    assert res.err.startswith("review-run: unavailable:")
    assert terminal == []
    assert not root.exists()


def test_an_older_store_exits_23_and_is_not_migrated(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root, MIGRATIONS[:2])
    before = snapshot(root)
    assert run_cli(capsys, "tui").code == 23
    assert snapshot(root) == before
    conn = sqlite3.connect(f"file:{root / 'state.db'}?mode=ro", uri=True)
    assert conn.execute("SELECT version FROM schema_version").fetchone() == (2,)
    conn.close()
    assert terminal == []


def test_a_newer_store_exits_23(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root, MIGRATIONS + (("ALTER TABLE runs ADD COLUMN note TEXT",),))
    before = snapshot(root)
    assert run_cli(capsys, "tui").code == 23
    assert snapshot(root) == before


def test_a_readable_store_starts_the_view_and_changes_nothing(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    before = snapshot(root)
    res = run_cli(capsys, "tui", "--page-size", "2", "--refresh", "0", "--state", "running")
    assert res.code == 0
    ((t, refresh_s),) = terminal
    assert refresh_s == 0
    assert len(t.page.runs) == 2
    assert t.page.next_cursor is not None
    assert t.filters_text == "state=running"
    assert snapshot(root) == before
    assert not list(root.glob("state.db-*"))


def test_one_day_is_the_largest_refresh(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    assert run_cli(capsys, "tui", "--refresh", "1d").code == 0
    assert terminal[0][1] == 86400.0


def test_defaults(root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    populate(root)
    assert run_cli(capsys, "tui").code == 0
    ((_, refresh_s),) = terminal
    assert refresh_s == 5.0
    args = cli.build_parser().parse_args(["tui"])
    assert args.page_size == 50


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_a_read_only_directory_and_file_can_be_viewed(
    root: Path, terminal: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    os.chmod(root / "state.db", 0o400)
    os.chmod(root, 0o500)
    try:
        assert run_cli(capsys, "tui").code == 0
        assert len(terminal[0][0].page.runs) == 3
        assert not list(root.glob("state.db-*"))
    finally:
        os.chmod(root, 0o700)


# ---- the loader ---------------------------------------------------------------------------


def test_the_loader_walks_every_run_once_by_cursor_and_reads_a_run(root: Path) -> None:
    populate(root)
    before = snapshot(root)
    loader = tui.StoreLoader(root, tui.Filters(), 2)
    first = loader.page(None)
    assert len(first.runs) == 2 and first.next_cursor
    second = loader.page(first.next_cursor)
    assert len(second.runs) == 1 and second.next_cursor is None
    ids = [r["run_id"] for r in first.runs + second.runs]
    assert len(set(ids)) == 3
    shown = loader.run(ids[0])
    assert shown is not None and shown["run_id"] == ids[0]
    assert loader.run("rr-zzzzzzzz") is None
    assert snapshot(root) == before


def test_the_loader_refuses_a_malformed_cursor_without_echoing_it(root: Path) -> None:
    populate(root)
    loader = tui.StoreLoader(root, tui.Filters(), 2)
    with pytest.raises(ValueError) as info:
        loader.page("\x1b[31mevil")
    assert "evil" not in str(info.value)


def test_the_loader_applies_filters(root: Path) -> None:
    with Store.open(root) as s:
        from review_run.store import NewRun

        for i, label in enumerate(("a", "b", "a")):
            rid = s.reserve_id()
            s.create_run(
                NewRun(
                    rid,
                    f"host/o/r#{i + 1}",
                    "host/o/r",
                    "a" * 40,
                    "headless",
                    "s",
                    labels=(f"k={label}",),
                )
            )
    f = tui.Filters(labels=("k=a",), repo="host/o/r", states=("running",))
    assert len(tui.StoreLoader(root, f, 10).page(None).runs) == 2
    assert tui.StoreLoader(root, tui.Filters(states=("done",)), 10).page(None).runs == []
