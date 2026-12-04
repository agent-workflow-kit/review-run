"""``prune`` (issue #37): what it deletes, what it never deletes, and how."""

# ruff: noqa: E501, SLF001

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from review_run.prune import (
    MAX_DELETE,
    PruneOptions,
    RemoveError,
    prune,
    remove_run_dir,
)
from review_run.store import PRUNE_LEASE, NewRun, Store, format_time, lease_name
from tests.conftest import validate_against
from tests.golden_harness import check_golden
from tests.helpers import run_cli

NOW = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)
OLD = NOW - dt.timedelta(days=40)
RECENT = NOW - dt.timedelta(days=5)
DAY30 = dt.timedelta(days=30)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def opts(**kw: Any) -> PruneOptions:
    return PruneOptions(DAY30, "30d", now=lambda: NOW, **kw)


def make(
    root: Path,
    *,
    state: str = "done",
    finished: dt.datetime | str | None = OLD,
    teardown: str | None = "done",
    agent: str | None = None,
    files: bool = True,
    run_id: str | None = None,
    throwaway: str | None = None,
) -> str:
    with Store.open(root, now=lambda: NOW) as store:
        rid = run_id or store.reserve_id()
        if run_id is not None:
            with store.transaction() as conn:
                conn.execute("INSERT INTO ids (run_id, reserved_at) VALUES (?, ?)", (rid, "x"))
        store.create_run(
            NewRun(rid, "host/o/r#1", "host/o/r", "a" * 40, "headless", "s", labels=("k=v",))
        )
        stamp = finished if isinstance(finished, str | type(None)) else format_time(finished)
        with store.transaction() as conn:
            conn.execute(
                "UPDATE runs SET state = ?, phase = ?, reason = ?, exit_code = ?, finished_at = ?,"
                " teardown = ?, agent_id = ?, throwaway_id = ? WHERE run_id = ?",
                (
                    state,
                    "session" if state == "running" else None,
                    None if state == "done" else ("internal" if state == "failed" else "x"),
                    0 if state == "done" else 12,
                    stamp,
                    teardown,
                    agent,
                    throwaway,
                    rid,
                ),
            )
    if files:
        base = root / "runs" / rid
        (base / "inputs" / "deep").mkdir(parents=True, mode=0o700)
        (base / "review.json").write_text("{}")
        (base / "inputs" / "deep" / "f").write_text("x")
    return rid


def event(root: Path, rid: str, *, delivered: int = 1, audit_pending: int = 0) -> str:
    eid = f"ev-{rid[3:]}-{delivered}{audit_pending}"
    with Store.open(root) as store, store.transaction() as conn:
        conn.execute(
            "INSERT INTO events (event_id, run_id, hook, payload, audit_pending, delivered, created_at)"
            " VALUES (?, ?, 'post-run', '{}', ?, ?, 'x')",
            (eid, rid, audit_pending, delivered),
        )
    return eid


def rows(root: Path, sql: str, *args: object) -> list[tuple[Any, ...]]:
    with Store.open(root) as store:
        return [tuple(r) for r in store._conn.execute(sql, args).fetchall()]


def exists(root: Path, rid: str) -> bool:
    return bool(rows(root, "SELECT 1 FROM runs WHERE run_id = ?", rid))


def outcome(res: Any) -> dict[str, tuple[str, str | None]]:
    return {r.run_id: (r.result, r.reason) for r in res.results}


# ---------------------------------------------------------------- selection


def test_deletes_an_old_terminal_run_with_its_directory_and_rows(root: Path) -> None:
    rid = make(root)
    other = make(root, state="failed")
    event(root, rid)
    with Store.open(root) as s, s.transaction() as conn:
        conn.executemany(
            "INSERT INTO repair_attempts VALUES (?, ?, 3)",
            [
                ("teardown", rid),
                ("teardown", f"sweep:{rid}"),
                ("audit", f"ev-{rid[3:]}-10"),
                ("teardown", other + "x"),
            ],
        )
    res = prune(root, opts())
    assert outcome(res) == {rid: ("deleted", None), other: ("deleted", None)}
    assert not (root / "runs" / rid).exists() and not exists(root, rid)
    assert rows(root, "SELECT * FROM events") == [] and rows(root, "SELECT * FROM labels") == []
    assert rows(root, "SELECT key FROM repair_attempts") == [(other + "x",)]
    assert len(rows(root, "SELECT run_id FROM ids WHERE run_id IN (?, ?)", rid, other)) == 2
    assert rows(root, "SELECT * FROM leases") == []


def test_never_touches_running_or_escalated_or_recent_runs(root: Path) -> None:
    live = make(root, state="running")
    esc = make(root, state="escalated")
    recent = make(root, finished=RECENT)
    res = prune(root, opts())
    assert res.results == []
    assert all(exists(root, r) for r in (live, esc, recent))
    assert (root / "runs" / live).is_dir()


def test_boundary_is_strict_future_and_clock_backwards(root: Path) -> None:
    exact = make(root, finished=NOW - DAY30)
    just = make(root, finished=NOW - DAY30 - dt.timedelta(milliseconds=1))
    future = make(root, finished=NOW + dt.timedelta(days=400))
    res = prune(root, opts())
    assert outcome(res) == {just: ("deleted", None)}
    assert exists(root, exact) and exists(root, future)
    # the clock went backwards: nothing is old any more
    early = PruneOptions(DAY30, "30d", now=lambda: NOW - dt.timedelta(days=365))
    assert prune(root, early).results == []


def test_zero_retention_deletes_every_finished_run(root: Path) -> None:
    rid = make(root, finished=NOW - dt.timedelta(seconds=1))
    res = prune(root, PruneOptions(dt.timedelta(0), "0", now=lambda: NOW))
    assert outcome(res) == {rid: ("deleted", None)}


@pytest.mark.parametrize("teardown", ["pending", "failed"])
def test_skips_a_run_whose_teardown_is_not_done(root: Path, teardown: str) -> None:
    rid = make(root, teardown=teardown, agent="ag-aaaaaaaa")
    res = prune(root, opts())
    assert outcome(res) == {rid: ("skipped", "teardown_pending")}
    assert exists(root, rid) and (root / "runs" / rid / "review.json").exists()
    assert res.warnings() == []


def test_skips_a_null_teardown_with_an_agent_but_not_without(root: Path) -> None:
    held = make(root, teardown=None, agent="ag-aaaaaaaa")
    free = make(root, teardown=None, agent=None)
    res = prune(root, opts())
    assert outcome(res) == {held: ("skipped", "teardown_pending"), free: ("deleted", None)}


@pytest.mark.parametrize(("delivered", "audit"), [(0, 0), (1, 1), (0, 1)])
def test_skips_a_run_with_pending_events(root: Path, delivered: int, audit: int) -> None:
    rid = make(root)
    event(root, rid, delivered=1, audit_pending=0)  # a finished event does not matter
    event(root, rid, delivered=delivered, audit_pending=audit)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("skipped", "events_pending")}
    assert exists(root, rid) and len(rows(root, "SELECT 1 FROM events")) == 2


def test_skipped_runs_do_not_starve_deletions(root: Path) -> None:
    kept = [make(root, teardown="pending", agent="ag-aaaaaaaa") for _ in range(3)]
    gone = make(root, finished=NOW - dt.timedelta(days=39))
    res = prune(root, opts())
    assert outcome(res)[gone] == ("deleted", None)
    assert all(outcome(res)[k] == ("skipped", "teardown_pending") for k in kept)


@pytest.mark.parametrize("bad", [None, "0000-bad", "garbage", "5"])
def test_an_unreadable_finished_at_is_a_failure_not_a_crash(root: Path, bad: str | None) -> None:
    rid = make(root, finished=bad)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "row_unreadable")}
    assert res.warnings() == ["prune_failed"] and exists(root, rid)
    assert outcome(prune(root, opts(dry_run=True))) == {rid: ("failed", "row_unreadable")}


def test_finished_at_with_an_offset_is_compared_as_a_time_not_as_text(root: Path) -> None:
    # cutoff is 2026-05-02T12:00:00.000Z
    older_but_sorts_after = make(root, finished="2026-05-02T12:30:00.000+05:00")  # 07:30Z
    newer_but_sorts_before = make(root, finished="2026-05-02T11:00:00.000-05:00")  # 16:00Z
    older_plain_offset = make(root, finished="2026-04-01T00:00:00.000+05:00")
    res = prune(root, opts())
    assert outcome(res) == {
        older_but_sorts_after: ("deleted", None),
        older_plain_offset: ("deleted", None),
    }
    assert exists(root, newer_but_sorts_before)


def test_a_hostile_run_id_is_never_used_to_build_a_path(root: Path) -> None:
    hostile = "rr-ABCDEFGH"
    (root / "runs" / hostile).mkdir(parents=True)
    (root / "runs" / hostile / "keep").write_text("x")
    good = make(root)
    with Store.open(root) as s:
        s._conn.execute("PRAGMA foreign_keys = OFF")
        with s.transaction() as conn:
            conn.execute("UPDATE runs SET run_id = ? WHERE run_id = ?", (hostile, good))
    res = prune(root, opts())
    assert res.results == []
    assert (root / "runs" / hostile / "keep").exists() and exists(root, hostile)


def test_a_run_whose_lease_is_held_is_skipped(root: Path) -> None:
    rid = make(root)
    with Store.open(root) as s:
        lease = s.acquire_lease(lease_name(rid))
        assert lease is not None
        res = prune(root, opts())
    assert outcome(res) == {rid: ("skipped", "run_busy")}
    assert exists(root, rid) and (root / "runs" / rid / "review.json").exists()


def test_a_missing_directory_is_finished_by_the_next_prune(root: Path) -> None:
    """The crash-safe order: directory first; a row whose directory is gone is deleted next time."""
    rid = make(root)
    remove_run_dir(root, rid)
    assert exists(root, rid)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}
    assert prune(root, opts()).results == []  # idempotent


def test_a_database_failure_after_the_directory_leaves_the_row_for_retry(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = make(root)
    import review_run.prune as mod

    def boom(*a: object, **k: object) -> None:
        raise RemoveError("lease_lost")

    with monkeypatch.context() as failing:  # ends only this patch, never the autouse isolation
        failing.setattr(mod, "_delete_rows", boom)
        res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "lease_lost")}
    assert exists(root, rid)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}


# ---------------------------------------------------------------- dry run, lease, limits, audit


def test_dry_run_changes_nothing_and_takes_no_lease(root: Path) -> None:
    rid = make(root)
    res = prune(root, opts(dry_run=True))
    assert outcome(res) == {rid: ("would_delete", None)} and res.dry_run
    assert exists(root, rid) and (root / "runs" / rid / "review.json").exists()
    assert rows(root, "SELECT * FROM leases") == []
    assert not (root / "audit.jsonl").exists() and not (root / "log.jsonl").exists()


def test_dry_run_without_a_database_creates_nothing(tmp_path: Path) -> None:
    empty = tmp_path / "nothing"
    res = prune(empty, opts(dry_run=True))
    assert res.results == [] and not empty.exists()


def test_another_prune_holding_the_lease_means_already_running(root: Path) -> None:
    rid = make(root)
    with Store.open(root) as s:
        assert s.acquire_lease(PRUNE_LEASE) is not None
        res = prune(root, opts())
    assert res.already_running and res.results == [] and exists(root, rid)


def test_the_lease_is_released_after_a_pass(root: Path) -> None:
    make(root)
    prune(root, opts())
    assert rows(root, "SELECT * FROM leases") == []


def test_at_most_max_delete_runs_per_invocation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_DELETE", 2)
    ids = [make(root, finished=OLD - dt.timedelta(days=i), files=False) for i in range(3)]
    res = prune(root, opts())
    assert [r.run_id for r in res.results] == [ids[2], ids[1]]  # oldest first
    assert exists(root, ids[0])
    assert any(
        json.loads(line).get("code") == "prune_limit"
        for line in (root / "log.jsonl").read_text().splitlines()
    )
    assert MAX_DELETE == 500


def test_one_audit_record_for_a_pass_that_deleted(root: Path) -> None:
    make(root)
    make(root)
    prune(root, opts())
    records = [json.loads(x) for x in (root / "audit.jsonl").read_text().splitlines()]
    assert len(records) == 1
    rec = records[0]
    assert (rec["action"], rec["target"], rec["inputs"], rec["result"]) == (
        "prune",
        {"run_id": None, "pr": None},
        {"older_than": "30d"},
        {"status": "done", "deleted_runs": 2},
    )
    prune(root, opts())  # nothing to delete: no new record
    assert len((root / "audit.jsonl").read_text().splitlines()) == 1


def test_audit_and_log_files_stay(root: Path) -> None:
    make(root)
    prune(root, opts())
    assert (root / "audit.jsonl").exists()


# ---------------------------------------------------------------- directory removal


def test_symlinks_inside_a_run_dir_are_unlinked_never_followed(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("x")
    rid = make(root)
    base = root / "runs" / rid
    (base / "link-dir").symlink_to(outside, target_is_directory=True)
    (base / "inputs" / "link-file").symlink_to(outside / "precious")
    (base / "dangling").symlink_to("/nonexistent/zzz")
    assert remove_run_dir(root, rid) is True
    assert not base.exists()
    assert (outside / "precious").read_text() == "x"


def test_fifos_and_sockets_are_unlinked_not_opened(root: Path) -> None:
    rid = make(root)
    base = root / "runs" / rid
    os.mkfifo(base / "fifo")
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.bind(str(base / "s"))
    finally:
        sock.close()
    assert remove_run_dir(root, rid) is True and not base.exists()


def test_a_run_dir_that_is_a_symlink_is_refused_and_its_target_kept(
    root: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("x")
    rid = make(root, files=False)
    (root / "runs").mkdir(exist_ok=True)
    (root / "runs" / rid).symlink_to(target, target_is_directory=True)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "unsafe_path")}
    assert (target / "keep").exists() and exists(root, rid)


def test_a_symlinked_runs_dir_is_refused(root: Path, tmp_path: Path) -> None:
    real = tmp_path / "real-runs"
    (real / "rr-aaaaaaaa").mkdir(parents=True)
    (root / "runs").symlink_to(real, target_is_directory=True)
    with pytest.raises(RemoveError) as err:
        remove_run_dir(root, "rr-aaaaaaaa")
    assert err.value.code == "unsafe_path" and (real / "rr-aaaaaaaa").exists()


def test_a_symlinked_state_root_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "runs" / "rr-aaaaaaaa").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(RemoveError):
        remove_run_dir(link, "rr-aaaaaaaa")
    assert (real / "runs" / "rr-aaaaaaaa").exists()


def test_remove_run_dir_refuses_names_that_are_not_run_ids(root: Path) -> None:
    for bad in ("..", "rr-../x", "rr-AAAAAAAA", "rr-aaaaaaaa/", "", "rr-aaaaaaa1"):
        with pytest.raises(ValueError):
            remove_run_dir(root, bad)


def test_an_unremovable_directory_is_a_closed_failure(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    rid = make(root)

    def refuse(*a: object, **k: object) -> None:
        raise PermissionError(13, "denied")

    with monkeypatch.context() as failing:  # ends only this patch, never the autouse isolation
        failing.setattr(mod.os, "rmdir", refuse)
        res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "delete_failed")}
    assert exists(root, rid) and res.warnings() == ["prune_failed"]
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
@pytest.mark.parametrize("mode", [0o000, 0o500, 0o100])
def test_a_run_dir_owned_by_us_without_access_is_made_accessible_and_deleted(
    root: Path, mode: int
) -> None:
    rid = make(root)
    base = root / "runs" / rid
    (base / "inputs" / "deep").chmod(mode)
    (base / "inputs").chmod(0o500)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}
    assert not base.exists() and not exists(root, rid)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_the_top_run_dir_with_mode_000_is_deleted(root: Path) -> None:
    rid = make(root)
    (root / "runs" / rid).chmod(0o000)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}
    assert not (root / "runs" / rid).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_a_link_to_an_unreadable_dir_is_never_chmodded(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("x")
    outside.chmod(0o000)
    try:
        rid = make(root)
        (root / "runs" / rid / "ln").symlink_to(outside, target_is_directory=True)
        assert outcome(prune(root, opts())) == {rid: ("deleted", None)}
        assert (outside.stat().st_mode & 0o777) == 0o000
    finally:
        outside.chmod(0o700)
    assert (outside / "f").exists()


def swap_for_link_before_chmod(
    monkeypatch: pytest.MonkeyPatch, victim: Path, outside: Path
) -> None:
    import review_run.prune as mod

    real = mod._chmod_directory

    def swapped(*args: Any) -> None:
        victim.rmdir()  # the race: the entry becomes a link right before the chmod step
        victim.symlink_to(outside, target_is_directory=True)
        real(*args)

    monkeypatch.setattr(mod, "_chmod_directory", swapped)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_an_entry_swapped_for_a_link_before_the_chmod_is_never_chmodded(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o000)
    try:
        rid = make(root)
        victim = root / "runs" / rid / "inputs" / "locked"
        victim.mkdir(mode=0o700)
        victim.chmod(0o000)
        swap_for_link_before_chmod(monkeypatch, victim, outside)
        res = prune(root, opts())
        assert outcome(res) == {rid: ("failed", "unsafe_path")}
        assert (outside.stat().st_mode & 0o777) == 0o000
        assert exists(root, rid)
    finally:
        outside.chmod(0o700)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux chmods through /proc/self/fd; macOS chmods by name (tests/test_non_linux_import.py)",
)
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_without_proc_the_chmod_is_a_closed_failure_with_no_fallback(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = make(root)
    locked = root / "runs" / rid / "inputs" / "locked"
    locked.mkdir(mode=0o700)
    locked.chmod(0o000)
    real = os.chmod

    def no_proc(path: Any, mode: int, **kw: Any) -> None:
        if str(path).startswith("/proc/"):
            raise FileNotFoundError(path)
        real(path, mode, **kw)

    monkeypatch.setattr(os, "chmod", no_proc)
    try:
        assert outcome(prune(root, opts())) == {rid: ("failed", "delete_failed")}
        assert (locked.stat().st_mode & 0o777) == 0o000 and exists(root, rid)
    finally:
        real(locked, 0o700)


def test_a_name_with_odd_characters_inside_is_removed(root: Path) -> None:
    rid = make(root)
    base = root / "runs" / rid
    for name in ("-rf", "*", "a b\n", "é"):
        (base / name).write_text("x")
    assert remove_run_dir(root, rid) is True


def nest(path: Path, levels: int) -> None:
    path.mkdir(mode=0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(levels):
            os.mkdir("d", 0o700, dir_fd=fd)
            nxt = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)


def test_nesting_beyond_the_limit_is_refused_not_a_recursion_error(root: Path) -> None:
    rid = make(root, files=False)
    nest(root / "runs" / rid, 105)
    with pytest.raises(RemoveError) as err:
        remove_run_dir(root, rid)
    assert err.value.code == "unsafe_path"
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "unsafe_path")}


def test_nesting_at_the_old_limit_is_now_removed(root: Path) -> None:
    rid = make(root, files=False)
    nest(root / "runs" / rid, 60)
    assert remove_run_dir(root, rid) is True


def test_a_low_descriptor_limit_is_a_closed_failure_not_a_crash(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    rid = make(root)
    monkeypatch.setattr(mod, "_soft_nofile_limit", lambda: 100)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "delete_failed")} and exists(root, rid)


# ---------------------------------------------------------------- throwaway, starvation, audit failure


@pytest.mark.parametrize("marker", ["pending", "tw-123"])
def test_a_run_with_a_throwaway_is_kept_and_reported(root: Path, marker: str) -> None:
    rid = make(root, throwaway=marker)
    for dry in (True, False):
        res = prune(root, opts(dry_run=dry))
        assert outcome(res) == {rid: ("skipped", "throwaway_pending")}
        assert res.warnings() == []
    assert exists(root, rid) and (root / "runs" / rid / "review.json").exists()
    with Store.open(root) as s:
        assert s.get_run(rid, tolerant=True).throwaway_id == marker  # type: ignore[union-attr]


def test_the_row_guard_refuses_a_throwaway_set_between_judge_and_delete(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    rid = make(root)
    real = mod.remove_run_dir

    def flip(r: Path, run_id: str) -> bool:
        with Store.open(root) as s, s.transaction() as conn:
            conn.execute("UPDATE runs SET throwaway_id = 'pending' WHERE run_id = ?", (run_id,))
        return real(r, run_id)

    monkeypatch.setattr(mod, "remove_run_dir", flip)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "state_changed")}
    assert exists(root, rid)


def failing_run(root: Path, tmp_path: Path, days: int) -> str:
    rid = make(root, finished=OLD - dt.timedelta(days=days), files=False)
    target = tmp_path / f"t-{rid}"
    target.mkdir()
    (root / "runs").mkdir(exist_ok=True)
    (root / "runs" / rid).symlink_to(target, target_is_directory=True)
    return rid


def test_persistently_failing_runs_do_not_starve_a_newer_deletable_run(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_DELETE", 2)
    monkeypatch.setattr(mod, "PAGE", 2)
    bad = [failing_run(root, tmp_path, 100 + i) for i in range(5)]
    good = make(root, finished=OLD)
    res = prune(root, opts())
    assert outcome(res)[good] == ("deleted", None)
    assert all(outcome(res)[b] == ("failed", "unsafe_path") for b in bad)


def test_the_examined_cap_bounds_the_work(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_EXAMINED", 3)
    monkeypatch.setattr(mod, "PAGE", 2)
    for i in range(4):
        failing_run(root, tmp_path, 100 + i)
    good = make(root, finished=OLD)
    res = prune(root, opts())
    assert len(res.results) == 3 and exists(root, good)
    assert any(
        json.loads(line).get("code") == "prune_limit"
        for line in (root / "log.jsonl").read_text().splitlines()
    )


def test_the_deletion_cap_counts_only_successful_deletions(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_DELETE", 1)
    monkeypatch.setattr(mod, "PAGE", 1)
    bad = failing_run(root, tmp_path, 200)
    first = make(root, finished=OLD - dt.timedelta(days=3))
    second = make(root, finished=OLD - dt.timedelta(days=2))
    res = prune(root, opts())
    assert outcome(res) == {bad: ("failed", "unsafe_path"), first: ("deleted", None)}
    assert exists(root, second)


def break_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    import review_run.prune as mod
    from review_run.errors import ReviewRunError

    def boom(*a: object, **k: object) -> str:
        raise ReviewRunError("failed", "state path is unsafe", reason="state_unsafe")

    monkeypatch.setattr(mod.AuditWriter, "record", boom)


def test_an_audit_failure_after_deletions_keeps_the_results(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = make(root)
    break_audit(monkeypatch)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("deleted", None)} and not exists(root, rid)
    assert res.audit_error is not None and res.audit_error.exit_code == 12


def test_an_audit_failure_prints_the_results_then_exits_12(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    from review_run.store import default_state_root

    state = default_state_root()
    state.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(mode=0o700, exist_ok=True)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("retention: 10d\n")
    rid = make(state, finished=dt.datetime.now(dt.UTC) - dt.timedelta(days=400))
    break_audit(monkeypatch)
    res = run_cli(capsys, "--config", str(cfg), "--json", "prune")
    assert res.code == 12
    doc = json.loads(res.out)  # one document on stdout: the results, no envelope
    validate_against("cli/prune.json", doc)
    assert doc["results"] == [{"run_id": rid, "result": "deleted", "reason": None}]
    assert "failed" in res.err and not exists(state, rid)


# ---------------------------------------------------------------- CLI


@pytest.fixture
def cli(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    from review_run.store import default_state_root

    state = default_state_root()
    state.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(mode=0o700, exist_ok=True)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("retention: 10d\n")

    def call(*argv: str):  # type: ignore[no-untyped-def]
        return run_cli(capsys, "--config", str(cfg), *argv)

    call.state = state  # type: ignore[attr-defined]
    return call


def test_cli_json_output_is_schema_valid_and_exits_0(cli) -> None:  # type: ignore[no-untyped-def]
    state: Path = cli.state
    # real time: a run finished 400 days ago is old under the 10d retention of the config
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=400)
    old = make(state, finished=long_ago)
    stuck = make(state, finished=long_ago, teardown="pending", agent="ag-aaaaaaaa")
    res = cli("--json", "prune", "--dry-run")
    assert res.code == 0, res.err
    doc = res.envelope()
    validate_against("cli/prune.json", doc)
    assert doc["older_than"] == "10d" and doc["dry_run"] is True and doc["warnings"] == []
    assert {r["run_id"]: (r["result"], r["reason"]) for r in doc["results"]} == {
        old: ("would_delete", None),
        stuck: ("skipped", "teardown_pending"),
    }
    res = cli("--json", "prune", "--older-than", "0")
    doc = res.envelope()
    validate_against("cli/prune.json", doc)
    assert doc["older_than"] == "0" and not exists(state, old) and exists(state, stuck)
    assert doc["already_running"] is False


def test_cli_human_output_and_quiet(cli) -> None:  # type: ignore[no-untyped-def]
    state: Path = cli.state
    make(state, finished=dt.datetime.now(dt.UTC) - dt.timedelta(days=400))
    res = cli("prune")
    assert res.code == 0 and res.out.startswith("prune: deleted 1 run(s) older than 10d")
    assert cli("--quiet", "prune").out == ""


def test_cli_rejects_a_bad_duration(cli) -> None:  # type: ignore[no-untyped-def]
    for bad in ("soon", "-1d", "1.5d", "10"):
        assert cli("prune", "--older-than", bad).code == 2


# ---------------------------------------------------------------- goldens, ids, reconcile


GOLD_A, GOLD_B, GOLD_C = "rr-aaaaaaaa", "rr-bbbbbbbb", "rr-cccccccc"
LONG_AGO = "2020-01-01T00:00:00.000Z"


def golden_state(cli: Any, tmp_path: Path) -> None:
    state: Path = cli.state
    make(state, finished=LONG_AGO, run_id=GOLD_A)
    make(state, finished=LONG_AGO, teardown="pending", agent="ag-aaaaaaaa", run_id=GOLD_B)
    make(state, finished=LONG_AGO, files=False, run_id=GOLD_C)
    target = tmp_path / "gold-target"
    target.mkdir()
    (state / "runs").mkdir(exist_ok=True)
    (state / "runs" / GOLD_C).symlink_to(target, target_is_directory=True)


def test_golden_mixed_results(cli, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    golden_state(cli, tmp_path)
    res = cli("--json", "prune")
    assert res.code == 0, res.err
    check_golden("prune-mixed.json", "cli/prune.json", res.envelope())


def test_golden_dry_run(cli, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    golden_state(cli, tmp_path)
    res = cli("--json", "prune", "--dry-run")
    check_golden("prune-dry-run.json", "cli/prune.json", res.envelope())


def test_golden_already_running(cli) -> None:  # type: ignore[no-untyped-def]
    with Store.open(cli.state) as s:
        assert s.acquire_lease(PRUNE_LEASE) is not None
        res = cli("--json", "prune")
    assert res.code == 0
    check_golden("prune-already-running.json", "cli/prune.json", res.envelope())


def test_a_pruned_run_id_is_never_allocated_again(root: Path) -> None:
    rid = make(root)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}
    fresh = "rr-bbbbbbbb"
    seq = iter([rid, fresh])
    with Store.open(root, id_generator=lambda: next(seq)) as s:
        assert s.reserve_id() == fresh


def test_reconcile_reports_a_stuck_teardown_for_a_run_prune_skipped(
    root: Path, tmp_path: Path
) -> None:
    from review_run.reconcile import ReconcileOptions, reconcile

    rid = make(root, teardown="failed", agent="ag-aaaaaaaa")
    with Store.open(root) as s, s.transaction() as conn:
        conn.execute("INSERT INTO repair_attempts VALUES ('teardown', ?, 5)", (rid,))
    assert outcome(prune(root, opts())) == {rid: ("skipped", "teardown_pending")}
    cfg = tmp_path / "config.yaml"
    cfg.write_text("retention: 30d\n")
    out = reconcile(root, ReconcileOptions(config_path=cfg, dry_run=True, now=lambda: NOW))
    assert out.stuck_teardowns == 1 and out.warnings == ["teardown_stuck"]


def limit_notes(root: Path) -> list[str]:
    path = root / "log.jsonl"
    if not path.exists():
        return []
    return [
        line
        for line in path.read_text().splitlines()
        if json.loads(line).get("code") == "prune_limit"
    ]


def test_no_limit_note_when_the_deletion_cap_is_hit_with_nothing_left(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_DELETE", 2)
    for i in range(2):
        make(root, finished=OLD - dt.timedelta(days=i), files=False)
    assert prune(root, opts()).deleted == 2
    assert limit_notes(root) == []


def test_no_limit_note_when_the_examined_cap_is_hit_with_nothing_left(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_EXAMINED", 2)
    for i in range(2):
        make(root, finished=OLD - dt.timedelta(days=i), files=False)
    assert prune(root, opts()).deleted == 2
    assert limit_notes(root) == []


def test_unreadable_rows_do_not_eat_the_examined_budget_of_a_deletable_run(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import review_run.prune as mod

    monkeypatch.setattr(mod, "MAX_EXAMINED", 2)
    monkeypatch.setattr(mod, "PAGE", 2)
    bad = [make(root, finished=b, files=False) for b in (None, "garbage", "0000-bad")]
    good = make(root, finished=OLD)
    res = prune(root, opts())
    assert outcome(res)[good] == ("deleted", None)
    assert not exists(root, good) and all(exists(root, b) for b in bad)
