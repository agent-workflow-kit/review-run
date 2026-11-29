"""``updated_at`` on the run (schema version 3; interface.md, Run object; design D-39)."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_run import runs
from review_run.store import Expect, NewEvent, NewRun, Store, format_time, lease_name
from review_run.store_schema import MIGRATIONS, SCHEMA_VERSION, check_additive

HEAD = "a" * 40
START = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)
MS = dt.timedelta(milliseconds=1)


class Clock:
    def __init__(self, at: dt.datetime = START) -> None:
        self.t = at

    def __call__(self) -> dt.datetime:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Iterator[Store]:
    ids = iter(f"rr-{c * 8}" for c in "abcdefghijklmnop")
    with Store.open(tmp_path / "state", now=clock, id_generator=lambda: next(ids)) as s:
        yield s


def make(store: Store) -> str:
    run_id = store.reserve_id()
    store.create_run(NewRun(run_id, "host/o/r#1", "host/o/r", HEAD, "headless", "review-run:s"))
    return run_id


def stamp(store: Store, run_id: str) -> str:
    row = store._conn.execute(  # noqa: SLF001
        "SELECT updated_at FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    return str(row[0])


def test_the_schema_is_version_3_and_the_migration_is_additive() -> None:
    assert SCHEMA_VERSION == 3
    check_additive(MIGRATIONS[2])
    assert any("updated_at" in sql for sql in MIGRATIONS[2])


def test_a_new_run_has_updated_at_equal_to_created_at(store: Store) -> None:
    run = store.get_run(make(store))
    assert run is not None
    assert run.updated_at == run.created_at == "2026-01-01T12:00:00.000Z"


def lifecycle(store: Store, run_id: str) -> Iterator[str]:
    """Every kind of write to one run's row; yields the name of the step after it ran."""
    lease = store.acquire_lease(lease_name(run_id))
    assert lease is not None
    key = Expect("running", "prefetch", None)
    assert store.update_fields(run_id, key, agent_id="ag-aaaaaaaa", config_sha256="f" * 64)
    yield "update_fields"
    assert store.advance_phase(run_id, key, "session", lease=lease)
    key = Expect("running", "session", None)
    yield "advance_phase"
    assert store.begin_finalize(run_id, key, lease=lease)
    key = Expect("running", "finalize", None)
    yield "begin_finalize"
    assert store.end_run(
        run_id, key, lease=lease, state="escalated", reason="needs_input", exit_code=13
    )
    key = Expect("escalated", None, None)
    yield "end_run (escalated)"
    assert store.begin_resume(run_id, key, lease=lease, awaited_run=1)
    yield "begin_resume"
    assert store.resume_revert(run_id, lease=lease, awaited_run=1)
    yield "resume_revert"
    assert store.begin_resume(run_id, key, lease=lease, awaited_run=1)
    yield "begin_resume again"
    assert store.resume_started(run_id, lease=lease, previous_awaited=1, awaited_run=2)
    yield "resume_started"
    key = Expect("running", "session", 2)
    assert store.end_run(run_id, key, lease=lease, state="done", reason=None, exit_code=0)
    yield "end_run (done)"
    # the writes that follow the terminal transaction
    store.add_warning(run_id, "teardown_failed", lease=lease)
    yield "add_warning on a terminal run"
    assert store.set_teardown(run_id, "failed", lease=lease)
    yield "set_teardown on a terminal run"
    assert store.set_throwaway(run_id, "tw-aaaaaaaa", lease=lease)
    yield "set_throwaway on a terminal run"


def test_every_write_to_the_row_advances_updated_at_by_at_least_a_millisecond(
    store: Store, clock: Clock
) -> None:
    """The clock never moves: every write is still a distinct, later value."""
    run_id = make(store)
    previous = stamp(store, run_id)
    seen = [previous]
    for step in lifecycle(store, run_id):
        now = stamp(store, run_id)
        assert now > previous, step
        seen.append(now)
        previous = now
    expected = [format_time(START + i * MS) for i in range(len(seen))]
    assert seen == expected


def test_a_request_cancel_advances_updated_at(store: Store, clock: Clock) -> None:
    run_id = make(store)
    before = stamp(store, run_id)
    clock.t += dt.timedelta(seconds=5)
    assert store.request_cancel(
        run_id, Expect("running", "prefetch", None), actor="human:me", exit_code=143
    )
    assert stamp(store, run_id) == "2026-01-01T12:00:05.000Z" > before


def test_updated_at_follows_the_clock_when_it_moves_forward(store: Store, clock: Clock) -> None:
    run_id = make(store)
    clock.t += dt.timedelta(minutes=3)
    assert store.update_fields(run_id, Expect("running", "prefetch", None), agent_id="ag-aaaaaaaa")
    assert stamp(store, run_id) == "2026-01-01T12:03:00.000Z"


def test_updated_at_never_goes_back_when_the_clock_does(store: Store, clock: Clock) -> None:
    run_id = make(store)
    clock.t += dt.timedelta(minutes=3)
    key = Expect("running", "prefetch", None)
    assert store.update_fields(run_id, key, agent_id="ag-aaaaaaaa")
    high = stamp(store, run_id)
    clock.t -= dt.timedelta(hours=1)
    assert store.update_fields(run_id, key, config_sha256="f" * 64)
    after = stamp(store, run_id)
    assert after == "2026-01-01T12:03:00.001Z" > high


def test_a_failed_compare_and_set_leaves_updated_at_alone(store: Store) -> None:
    run_id = make(store)
    before = stamp(store, run_id)
    assert not store.update_fields(run_id, Expect("running", "code_run", None), agent_id="ag-x")
    assert stamp(store, run_id) == before


def test_every_update_of_the_runs_table_sets_updated_at(store: Store) -> None:
    statements: list[str] = []
    store._conn.set_trace_callback(statements.append)  # noqa: SLF001
    run_id = make(store)
    steps = list(lifecycle(store, run_id))
    assert store.request_cancel(
        make(store), Expect("running", "prefetch", None), actor="human:me", exit_code=143
    )
    updates = [s for s in statements if s.lstrip().upper().startswith("UPDATE RUNS")]
    assert len(updates) >= len(steps)
    missing = [s[:60] for s in updates if "updated_at" not in s]
    assert missing == []


def test_the_outbox_and_reads_leave_updated_at_alone(store: Store, clock: Clock) -> None:
    run_id = make(store)
    lease = store.acquire_lease(lease_name(run_id))
    assert lease is not None
    key = Expect("running", "prefetch", None)
    event = NewEvent(
        event_id="ev-1", hook="post-run", payload={"run_id": run_id}, audit=({"action": "run"},)
    )
    assert store.end_run(
        run_id, key, lease=lease, state="failed", reason="internal", exit_code=12, events=(event,)
    )
    before = stamp(store, run_id)
    clock.t += dt.timedelta(hours=1)
    store.get_run(run_id)
    store.pending_events(run_id)
    store.list_run_ids()
    store.mark_event("ev-1", delivered=True, audit_done=True)
    store.record_attempt("ev-1")
    assert stamp(store, run_id) == before


def test_the_run_object_carries_updated_at(store: Store, clock: Clock) -> None:
    run_id = make(store)
    clock.t += dt.timedelta(seconds=2)
    assert store.update_fields(run_id, Expect("running", "prefetch", None), agent_id="ag-aaaaaaaa")
    run = store.get_run(run_id)
    assert run is not None
    obj = runs.run_object(run)
    assert obj["created_at"] == "2026-01-01T12:00:00.000Z"
    assert obj["updated_at"] == "2026-01-01T12:00:02.000Z"


def test_a_run_stored_before_version_3_derives_updated_at_then_moves_on(
    tmp_path: Path, clock: Clock
) -> None:
    """No backfill: the row has no value until it is written; the run object takes the latest of
    its known timestamps, and the next write is later than that."""
    root = tmp_path / "old"
    with Store.open(root, now=clock, migrations=MIGRATIONS[:2]) as old:
        old.reserve_id()
        run_id = old.reserve_id()
        with old.transaction() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, pr, repo, head_sha, state, phase, mode, skill,"
                " created_at, finished_at, cancel_requested_at) VALUES (?, 'host/o/r#1',"
                " 'host/o/r', ?, 'running', 'prefetch', 'headless', 's', ?, NULL, ?)",
                (
                    run_id,
                    HEAD,
                    "2026-01-01T12:00:00.000Z",
                    "2026-01-01T12:00:09.000Z",
                ),
            )
    with Store.open(root, now=clock) as s:
        assert s.schema_version() == 3
        assert stamp(s, run_id) == "None"
        run = s.get_run(run_id)
        assert run is not None
        assert run.updated_at is None
        assert runs.run_object(run)["updated_at"] == "2026-01-01T12:00:09.000Z"
        # the clock is behind the row's own timestamps: the next write still moves forward
        assert s.update_fields(run_id, Expect("running", "prefetch", None), agent_id="ag-aaaaaaaa")
        assert stamp(s, run_id) == "2026-01-01T12:00:09.001Z"


@pytest.mark.parametrize("bad", ["", "not a time", "9" * 2000])
def test_an_unreadable_stored_updated_at_falls_back_instead_of_failing(
    store: Store, bad: str
) -> None:
    run_id = make(store)
    with store.transaction() as conn:
        conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (bad, run_id))
    run = store.get_run(run_id, tolerant=True)
    assert run is not None
    assert runs.run_object(run)["updated_at"] == "2026-01-01T12:00:00.000Z"


def test_updated_at_is_never_before_created_at_in_the_run_object(store: Store) -> None:
    run_id = make(store)
    with store.transaction() as conn:
        conn.execute(
            "UPDATE runs SET updated_at = '2000-01-01T00:00:00.000Z' WHERE run_id = ?", (run_id,)
        )
    run = store.get_run(run_id)
    assert run is not None
    assert runs.run_object(run)["updated_at"] == "2026-01-01T12:00:00.000Z"


def test_the_column_is_added_without_rewriting_rows(tmp_path: Path) -> None:
    root = tmp_path / "s"
    with Store.open(root, migrations=MIGRATIONS[:2]):
        pass
    conn = sqlite3.connect(root / "state.db")
    assert "updated_at" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    conn.close()
    with Store.open(root):
        pass
    conn = sqlite3.connect(root / "state.db")
    assert "updated_at" in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    conn.close()


@pytest.mark.parametrize("live_state", ["running", "escalated"])
def test_label_add_and_remove_advance_updated_at_strictly(tmp_path: Path, live_state: str) -> None:
    from review_run.audit import Caller
    from review_run.labels import LabelOptions, change_labels

    root = tmp_path / "state"
    clock = Clock()
    with Store.open(root, now=clock) as s:
        run_id = make(s)
        if live_state == "escalated":
            with s.transaction() as conn:
                conn.execute(
                    "UPDATE runs SET state = 'escalated', phase = NULL, reason = 'needs_input',"
                    " exit_code = 13, escalated_at = ? WHERE run_id = ?",
                    (format_time(START), run_id),
                )
        before = stamp(s, run_id)
    options = LabelOptions(Caller("human:tester", "flag", False), now=clock)

    added = change_labels(root, run_id, "add", ["k=v"], options)
    with Store.open(root, now=clock) as s:
        after_add = stamp(s, run_id)
    assert after_add > before
    assert runs.run_object(added.run)["updated_at"] == after_add

    removed = change_labels(root, run_id, "remove", ["k=v"], options)
    with Store.open(root, now=clock) as s:
        after_remove = stamp(s, run_id)
    assert after_remove > after_add
    assert runs.run_object(removed.run)["updated_at"] == after_remove

    change_labels(root, run_id, "remove", ["k=v"], options)  # a no-op changes nothing
    dry = change_labels(root, run_id, "add", ["x=y"], LabelOptions(options.caller, True, clock))
    assert dry.dry_run
    with Store.open(root, now=clock) as s:
        assert stamp(s, run_id) == after_remove
