"""``prune`` (issue #37): what it deletes, what it never deletes, and how."""

# ruff: noqa: E501, SLF001

from __future__ import annotations

import datetime as dt
import json
import os
import socket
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
                " teardown = ?, agent_id = ? WHERE run_id = ?",
                (
                    state,
                    "session" if state == "running" else None,
                    None if state == "done" else ("internal" if state == "failed" else "x"),
                    0 if state == "done" else 12,
                    stamp,
                    teardown,
                    agent,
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


def test_a_corrupt_finished_at_is_a_failure_not_a_crash(root: Path) -> None:
    rid = make(root, finished="0000-bad")
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "row_unreadable")}
    assert res.warnings() == ["prune_failed"] and exists(root, rid)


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

    monkeypatch.setattr(mod, "_delete_rows", boom)
    res = prune(root, opts())
    assert outcome(res) == {rid: ("failed", "lease_lost")}
    assert exists(root, rid)
    monkeypatch.undo()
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


def test_an_unremovable_directory_is_a_closed_failure(root: Path) -> None:
    rid = make(root)
    sub = root / "runs" / rid / "inputs"
    sub.chmod(0o500)
    try:
        if os.geteuid() == 0:
            pytest.skip("root ignores modes")
        res = prune(root, opts())
        assert outcome(res) == {rid: ("failed", "delete_failed")}
        assert exists(root, rid) and res.warnings() == ["prune_failed"]
    finally:
        sub.chmod(0o700)
    assert outcome(prune(root, opts())) == {rid: ("deleted", None)}


def test_a_name_with_odd_characters_inside_is_removed(root: Path) -> None:
    rid = make(root)
    base = root / "runs" / rid
    for name in ("-rf", "*", "a b\n", "é"):
        (base / name).write_text("x")
    assert remove_run_dir(root, rid) is True


def test_nesting_beyond_the_limit_is_refused_not_a_recursion_error(root: Path) -> None:
    rid = make(root, files=False)
    path = root / "runs" / rid
    path.mkdir(mode=0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(40):
            os.mkdir("d", 0o700, dir_fd=fd)
            nxt = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)
    with pytest.raises(RemoveError) as err:
        remove_run_dir(root, rid)
    assert err.value.code == "unsafe_path"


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
