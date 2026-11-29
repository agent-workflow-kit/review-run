"""``list --read-only`` (interface.md, list; design D-39)."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_run.store import NewRun, Store, default_state_root
from review_run.store_schema import MIGRATIONS
from tests.conftest import validate_against
from tests.helpers import Result, run_cli

HEAD = "a" * 40


def snapshot(root: Path) -> dict[str, tuple[int, int, int, bytes | None]]:
    """Every path under ``root`` (and the root itself): mode, size, mtime, file bytes."""
    out: dict[str, tuple[int, int, int, bytes | None]] = {}
    paths = [root, *sorted(root.rglob("*"))] if root.exists() else []
    for p in paths:
        info = p.lstat()
        data = p.read_bytes() if stat.S_ISREG(info.st_mode) else None
        out[str(p)] = (stat.S_IMODE(info.st_mode), info.st_size, info.st_mtime_ns, data)
    return out


@pytest.fixture
def root() -> Path:
    return default_state_root()


def populate(root: Path, migrations: tuple[tuple[str, ...], ...] | None = None) -> None:
    """Three runs. A store older than the code gets its rows by SQL (the code writes the newest
    schema only)."""
    if migrations is not None and len(migrations) < len(MIGRATIONS):
        with Store.open(root, migrations=migrations) as s:
            for i in range(3):
                run_id = f"rr-{'abc'[i] * 8}"
                with s.transaction() as conn:
                    conn.execute("INSERT INTO ids (run_id, reserved_at) VALUES (?, 'x')", (run_id,))
                    conn.execute(
                        "INSERT INTO runs (run_id, pr, repo, head_sha, state, phase, mode, skill,"
                        " created_at) VALUES (?, 'host/o/r#1', 'host/o/r', ?, 'running',"
                        " 'prefetch', 'headless', 's', '2026-01-01T12:00:00.000Z')",
                        (run_id, HEAD),
                    )
        return
    kwargs = {} if migrations is None else {"migrations": migrations}
    with Store.open(root, **kwargs) as s:  # type: ignore[arg-type]
        for _ in range(3):
            run_id = s.reserve_id()
            s.create_run(NewRun(run_id, "host/o/r#1", "host/o/r", HEAD, "headless", "s"))


def ro(capsys: pytest.CaptureFixture[str], *argv: str) -> Result:
    return run_cli(capsys, "--json", "list", "--read-only", *argv)


def reason(res: Result) -> tuple[int, str, str | None]:
    err = res.envelope()["error"]
    return res.code, err["code"], err.get("reason")


def test_the_output_is_that_of_list_and_nothing_is_created_or_changed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    plain = run_cli(capsys, "--json", "list").out
    before = snapshot(root)
    assert not list(root.glob("state.db-*"))  # the last connection closed: no side files
    res = ro(capsys)
    assert res.code == 0
    assert res.out == plain
    assert snapshot(root) == before
    assert not list(root.glob("state.db-*"))


def test_filters_and_limit_work_in_read_only_mode(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    doc = ro(capsys, "--limit", "2", "--state", "running").envelope()
    assert len(doc["runs"]) == 2
    assert doc["truncated"] is True
    nxt = ro(capsys, "--limit", "2", "--cursor", doc["next_cursor"]).envelope()
    assert len(nxt["runs"]) == 1


def test_human_output_in_read_only_mode(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    populate(root)
    res = run_cli(capsys, "list", "--read-only")
    assert res.code == 0
    assert res.out.count("rr-") == 3


def test_no_state_root_exits_23_and_creates_nothing(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not root.exists()
    parent_before = snapshot(root.parent)
    res = ro(capsys)
    assert reason(res) == (23, "unavailable", "store_absent")
    validate_against("cli/error.json", res.envelope())
    assert not root.exists()
    assert snapshot(root.parent) == parent_before


def test_a_state_root_without_a_database_exits_23_and_creates_nothing(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root.mkdir(parents=True, mode=0o755)
    before = snapshot(root)
    res = ro(capsys)
    assert reason(res) == (23, "unavailable", "store_absent")
    assert snapshot(root) == before  # not even tightened to 0700
    assert not (root / "runs").exists()


def test_an_empty_database_file_is_absent(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root.mkdir(parents=True)
    (root / "state.db").write_bytes(b"")
    before = snapshot(root)
    assert reason(ro(capsys)) == (23, "unavailable", "store_absent")
    assert snapshot(root) == before


def test_an_older_schema_exits_23_and_is_not_migrated(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root, MIGRATIONS[:2])
    before = snapshot(root)
    res = ro(capsys)
    assert reason(res) == (23, "unavailable", "store_older")
    assert res.envelope()["error"]["details"] == {"found": 2, "known": 3}
    validate_against("cli/error.json", res.envelope())
    assert snapshot(root) == before
    conn = sqlite3.connect(f"file:{root / 'state.db'}?mode=ro", uri=True)
    assert conn.execute("SELECT version FROM schema_version").fetchone() == (2,)
    conn.close()
    # an ordinary command migrates it; the observer then reads it
    assert run_cli(capsys, "--json", "list").code == 0
    assert ro(capsys).code == 0


def test_a_newer_schema_exits_23(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    populate(root, MIGRATIONS + (("ALTER TABLE runs ADD COLUMN note TEXT",),))
    before = snapshot(root)
    res = ro(capsys)
    assert reason(res) == (23, "unavailable", "store_newer")
    assert res.envelope()["error"]["details"] == {"found": 4, "known": 3}
    assert snapshot(root) == before
    assert run_cli(capsys, "--json", "list").code == 12  # unchanged without --read-only


def test_loose_modes_are_not_tightened(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    populate(root)
    os.chmod(root, 0o755)
    os.chmod(root / "state.db", 0o644)
    before = snapshot(root)
    assert ro(capsys).code == 0
    assert snapshot(root) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_a_read_only_directory_and_file_can_be_listed(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    os.chmod(root / "state.db", 0o400)
    os.chmod(root, 0o500)
    try:
        res = ro(capsys)
        assert res.code == 0
        assert len(res.envelope()["runs"]) == 3
        assert not list(root.glob("state.db-*"))
    finally:
        os.chmod(root, 0o700)


def test_with_a_live_connection_the_side_files_are_left_as_they_are(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with Store.open(root) as s:
        run_id = s.reserve_id()
        s.create_run(NewRun(run_id, "host/o/r#1", "host/o/r", HEAD, "headless", "s"))
        assert (root / "state.db-wal").exists()
        names = sorted(p.name for p in root.iterdir())
        res = ro(capsys)
        assert res.code == 0
        assert [r["run_id"] for r in res.envelope()["runs"]] == [run_id]
        assert sorted(p.name for p in root.iterdir()) == names


def test_a_held_write_lock_does_not_block_the_observer(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with Store.open(root) as s:
        run_id = s.reserve_id()
        s.create_run(NewRun(run_id, "host/o/r#1", "host/o/r", HEAD, "headless", "s"))
        with s.transaction() as conn:
            conn.execute("UPDATE runs SET skill = 'x' WHERE run_id = ?", (run_id,))
            res = ro(capsys)  # the writer's uncommitted change is invisible; no wait, no error
            assert res.code == 0
            assert res.envelope()["runs"][0]["skill"] == "s"


def test_a_symlinked_database_is_state_unsafe(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(root)
    real = tmp_path / "elsewhere.db"
    (root / "state.db").rename(real)
    (root / "state.db").symlink_to(real)
    res = ro(capsys)
    assert reason(res) == (12, "failed", "state_unsafe")


def test_a_symlinked_state_root_is_state_unsafe(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(tmp_path / "real")
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(tmp_path / "real")
    assert reason(ro(capsys)) == (12, "failed", "state_unsafe")


def test_a_directory_in_place_of_the_database_is_state_unsafe(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "state.db").mkdir(parents=True)
    assert reason(ro(capsys)) == (12, "failed", "state_unsafe")


def test_garbage_and_foreign_databases_are_internal_errors_not_stores(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root.mkdir(parents=True)
    (root / "state.db").write_bytes(b"this is not a database" * 100)
    before = snapshot(root)
    res = ro(capsys)
    assert res.code == 1
    assert snapshot(root) == before
    (root / "state.db").unlink()
    conn = sqlite3.connect(root / "state.db")
    conn.execute("CREATE TABLE other (x)")
    conn.commit()
    conn.close()
    before = snapshot(root)
    assert ro(capsys).code == 1
    assert snapshot(root) == before


def test_the_flag_belongs_to_list_only(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(capsys, "show", "rr-aaaaaaaa", "--read-only").code == 2


def test_an_invalid_config_is_still_config_invalid(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("no_such_key: 1\n")
    res = run_cli(capsys, "--json", "--config", str(bad), "list", "--read-only")
    assert res.code == 2
    assert not root.exists()


@pytest.fixture(autouse=True)
def _no_leftover(root: Path) -> Iterator[None]:
    yield
    if root.exists() and not os.access(root, os.W_OK):
        os.chmod(root, 0o700)


def test_a_state_root_with_a_leading_double_slash_can_be_read(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    populate(root)
    state_home = os.environ["XDG_STATE_HOME"]
    monkeypatch.setenv("XDG_STATE_HOME", "/" + state_home)
    assert str(default_state_root()).startswith("//")
    res = ro(capsys)
    assert res.code == 0, res.out
    assert len(res.envelope()["runs"]) == 3
