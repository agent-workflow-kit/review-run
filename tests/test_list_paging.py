"""``list --cursor`` and ``next_cursor`` (interface.md, list, Paging; design D-38)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Any

import pytest

from review_run.store import NewRun, Store, default_state_root
from tests.golden_harness import check_golden
from tests.helpers import run_cli

HEAD = "a" * 40
START = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)
ALPHA = "abcdefghijklmnopqrstuvwxyz"


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> dt.datetime:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(clock: Clock) -> Iterator[Store]:
    ids = iter(f"rr-{c * 8}" for c in ALPHA)
    with Store.open(default_state_root(), now=clock, id_generator=lambda: next(ids)) as s:
        yield s


def make(store: Store, *, pr: str = "host/o/r#1") -> str:
    run_id = store.reserve_id()
    store.create_run(NewRun(run_id, pr, "host/o/r", HEAD, "headless", "review-run:s"))
    return run_id


def page(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    res = run_cli(capsys, "--json", "list", *argv)
    assert res.code == 0, res.out
    return res.envelope()


def walk(capsys: pytest.CaptureFixture[str], limit: int, *extra: str) -> list[str]:
    ids: list[str] = []
    cursor: str | None = None
    for _ in range(100):
        args = ["--limit", str(limit), *extra]
        if cursor is not None:
            args += ["--cursor", cursor]
        doc = page(capsys, *args)
        ids += [r["run_id"] for r in doc["runs"]]
        cursor = doc["next_cursor"]
        assert (cursor is not None) == doc["truncated"]
        if cursor is None:
            return ids
    raise AssertionError("the walk does not end")


def populate(store: Store, clock: Clock, groups: list[int]) -> list[str]:
    """Runs in creation order; each group shares one created_at (the clock moves between)."""
    made: list[str] = []
    for size in groups:
        for _ in range(size):
            made.append(make(store))
        clock.t += dt.timedelta(milliseconds=1)
    return made


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 7, 50])
def test_a_walk_returns_every_run_once_in_list_order(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str], limit: int
) -> None:
    populate(store, clock, [3, 1, 4, 1, 2])  # ties inside a millisecond straddle pages
    full = [r["run_id"] for r in page(capsys, "--limit", "100")["runs"]]
    assert len(full) == 11
    assert walk(capsys, limit) == full
    assert len(set(full)) == 11


def test_the_last_page_has_a_null_cursor_and_the_golden_matches(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(store, clock, [1, 1, 1])
    first = page(capsys, "--limit", "2")
    assert first["truncated"] is True
    assert first["next_cursor"] == "2026-01-01T12:00:00.001Z,rr-bbbbbbbb"
    check_golden("list-cursor-first-page.json", "cli/list.json", first)
    last = page(capsys, "--limit", "2", "--cursor", first["next_cursor"])
    assert [r["run_id"] for r in last["runs"]] == ["rr-aaaaaaaa"]
    assert (last["truncated"], last["next_cursor"]) == (False, None)


def test_a_page_that_fits_has_a_null_cursor(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    make(store)
    assert page(capsys)["next_cursor"] is None
    assert page(capsys, "--limit", "1")["next_cursor"] is None  # exactly full is not truncated


def test_the_empty_store_has_a_null_cursor(capsys: pytest.CaptureFixture[str]) -> None:
    doc = page(capsys)
    assert (doc["runs"], doc["next_cursor"]) == ([], None)


def test_runs_created_during_a_walk_are_neither_duplicated_nor_break_it(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(store, clock, [2, 2, 2])
    before = [r["run_id"] for r in page(capsys)["runs"]]
    first = page(capsys, "--limit", "2")
    seen = [r["run_id"] for r in first["runs"]]
    clock.t += dt.timedelta(seconds=1)
    for _ in range(3):  # inserted between pages: newer than the cursor
        make(store)
    cursor = first["next_cursor"]
    while cursor is not None:
        doc = page(capsys, "--limit", "2", "--cursor", cursor)
        seen += [r["run_id"] for r in doc["runs"]]
        cursor = doc["next_cursor"]
    assert seen == before


def test_a_run_inserted_behind_the_cursor_appears_once(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    """A clock that stepped backwards: the late run sorts after the cursor and is seen once."""
    populate(store, clock, [1, 1, 1, 1])
    first = page(capsys, "--limit", "2")
    clock.t = START - dt.timedelta(days=1)
    late = make(store)
    rest = walk_from(capsys, first["next_cursor"])
    assert rest.count(late) == 1
    assert len(rest) == len(set(rest))


def walk_from(capsys: pytest.CaptureFixture[str], cursor: str | None) -> list[str]:
    ids: list[str] = []
    while cursor is not None:
        doc = page(capsys, "--limit", "2", "--cursor", cursor)
        ids += [r["run_id"] for r in doc["runs"]]
        cursor = doc["next_cursor"]
    return ids


def test_state_changes_between_pages_do_not_move_runs(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = populate(store, clock, [1, 1, 1, 1, 1])
    first = page(capsys, "--limit", "2")
    clock.t += dt.timedelta(hours=1)
    row = store.get_run(ids[0])
    assert row is not None
    assert store.update_fields(ids[0], row.key, agent_id="ag-aaaaaaaa")
    rest = walk_from(capsys, first["next_cursor"])
    assert [r["run_id"] for r in first["runs"]] + rest == list(reversed(ids))


def test_a_cursor_survives_the_prune_of_its_run(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = populate(store, clock, [1, 1, 1, 1])
    first = page(capsys, "--limit", "2")
    gone = first["runs"][-1]["run_id"]
    with store.transaction() as conn:
        conn.execute("DELETE FROM runs WHERE run_id = ?", (gone,))
    rest = walk_from(capsys, first["next_cursor"])
    assert rest == [ids[1], ids[0]]


def test_filters_apply_with_a_cursor(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    for i in range(6):
        make(store, pr=f"host/o/r#{1 + i % 2}")
        clock.t += dt.timedelta(milliseconds=1)
    every = [r["run_id"] for r in page(capsys, "--pr", "host/o/r#1")["runs"]]
    assert len(every) == 3
    assert walk(capsys, 1, "--pr", "host/o/r#1") == every


def test_since_and_cursor_both_apply(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    populate(store, clock, [1, 1, 1, 1, 1])
    first = page(capsys, "--limit", "2")
    cutoff = "2026-01-01T12:00:00.002Z"
    doc = page(capsys, "--since", cutoff, "--cursor", first["next_cursor"])
    assert [r["run_id"] for r in doc["runs"]] == ["rr-cccccccc"]


def test_the_limit_above_the_maximum_is_clamped_not_refused(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    make(store)
    for text in ("1000000", "1000001", "999999999"):
        assert len(page(capsys, "--limit", text)["runs"]) == 1


BAD_CURSORS = [
    "",
    "x",
    "rr-aaaaaaaa",
    "2026-01-01T12:00:00.000Z",
    "2026-01-01T12:00:00.000Z,",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaa",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaaaa",
    "2026-01-01T12:00:00.000Z,rr-AAAAAAAA",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaa1",
    "2026-01-01T12:00:00.000Z, rr-aaaaaaaa",
    " 2026-01-01T12:00:00.000Z,rr-aaaaaaaa",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaaa\n",
    "2026-01-01T12:00:00Z,rr-aaaaaaaa",
    "2026-01-01T12:00:00.000+00:00,rr-aaaaaaaa",
    "2026-02-30T12:00:00.000Z,rr-aaaaaaaa",
    "2026-13-01T12:00:00.000Z,rr-aaaaaaaa",
    "2026-01-01T25:00:00.000Z,rr-aaaaaaaa",
    "0000-01-01T00:00:00.000Z,rr-aaaaaaaa",
    "٢026-01-01T12:00:00.000Z,rr-aaaaaaaa",
    "٢٠٢٦-01-01T12:00:00.000Z,rr-aaaaaaaa",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaaa,x",
    "2026-01-01T12:00:00.000Z,rr-aaaaaaaa" + "0" * 4096,
    "' OR 1=1 --",
    "\x00",
    "é" * 70,
]


@pytest.mark.parametrize("bad", BAD_CURSORS)
def test_a_malformed_cursor_is_a_usage_error_that_never_echoes_it(
    store: Store, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    make(store)
    res = run_cli(capsys, "--json", "list", "--cursor", bad)
    assert res.code == 2
    err = res.envelope()["error"]
    assert err["code"] == "usage"
    assert bad.strip() not in res.out + res.err or bad.strip() in ("", "x")
    human = run_cli(capsys, "list", "--cursor", bad)
    assert human.code == 2
    assert "OR 1=1" not in human.out + human.err
    assert "é" not in human.out + human.err


def test_the_boundary_cursor_is_accepted(store: Store, capsys: pytest.CaptureFixture[str]) -> None:
    make(store)
    doc = page(capsys, "--cursor", "9999-12-31T23:59:59.999Z,rr-zzzzzzzz")
    assert len(doc["runs"]) == 1  # everything is older than the far future


def test_a_cursor_at_the_oldest_key_returns_nothing(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    make(store)
    doc = page(capsys, "--cursor", "2026-01-01T12:00:00.000Z,rr-aaaaaaaa")
    assert (doc["runs"], doc["truncated"], doc["next_cursor"]) == ([], False, None)


def test_a_cursor_is_not_a_filter_on_other_runs_of_the_same_millisecond(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [make(store) for _ in range(3)]  # one created_at; order is by run id ascending
    doc = page(capsys, "--cursor", f"2026-01-01T12:00:00.000Z,{ids[0]}")
    assert [r["run_id"] for r in doc["runs"]] == ids[1:]


def test_rows_without_a_cursor_valid_key_never_break_a_limit_one_walk(
    store: Store, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    valid = populate(store, clock, [1, 1, 1])
    other = make(store)
    store._conn.execute("PRAGMA ignore_check_constraints = ON")
    store._conn.execute("UPDATE runs SET created_at = 'zzz' WHERE run_id = ?", (other,))
    store._conn.execute("INSERT INTO ids (run_id, reserved_at) VALUES ('rr-BAD', 'x')")
    store._conn.execute(
        "INSERT INTO runs (run_id, pr, repo, head_sha, state, phase, mode, skill, created_at)"
        " VALUES ('rr-BAD', 'host/o/r#1', 'host/o/r', ?, 'running', 'prefetch', 'headless', 's',"
        " '2099-01-01T00:00:00.000Z')",
        (HEAD,),
    )
    store._conn.execute("PRAGMA ignore_check_constraints = OFF")
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(20):
        args = ["--limit", "1"] + (["--cursor", cursor] if cursor else [])
        doc = page(capsys, *args)
        assert (doc["next_cursor"] is not None) == doc["truncated"]
        seen += [r["run_id"] for r in doc["runs"]]
        cursor = doc["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(valid)
    assert len(seen) == len(set(seen))


# ---------------------------------------------------------------- predicate vs cursor grammar

_EDGE_TIMES = [
    "2024-01-01T00:00:00.000Z",
    "2024-01-01T23:59:59.999Z",
    "2024-02-29T12:00:00.000Z",
    "2023-02-29T12:00:00.000Z",
    "1900-02-29T12:00:00.000Z",
    "2100-02-29T12:00:00.000Z",
    "2000-02-29T12:00:00.000Z",
    "2024-04-31T12:00:00.000Z",
    "0000-01-01T00:00:00.000Z",
    "0001-01-01T00:00:00.000Z",
    "9999-12-31T23:59:59.999Z",
    "2024-01-01T24:00:00.000Z",
    "2024-00-10T12:00:00.000Z",
    "2024-13-10T12:00:00.000Z",
    "2024-01-00T12:00:00.000Z",
    "2024-01-32T12:00:00.000Z",
    "2024-01-01T00:60:00.000Z",
    "2024-01-01T00:00:60.000Z",
    "2024-01-01T00:00:61.000Z",
    "2024-01-01T00:00:00Z",
    "2024-01-01t00:00:00.000Z",
    "2024-01-01T00:00:00.000z",
    "2024-01-01T00:00:00.000Zx",
    " 2024-01-01T00:00:00.000Z",
    "zzz",
]
_RUN_IDS = [
    "rr-abcdefgh",
    "rr-abcdefg1",
    "rr-abcdefgH",
    "rr-abcdefg",
    "rr-abcdefghi",
    "xx-abcdefgh",
]


def _sql_valid(store: Store, run_id: str, created_at: str) -> bool:
    from review_run.store import _KEY_VALID_SQL

    row = store._conn.execute(
        f"SELECT {_KEY_VALID_SQL} FROM (SELECT ? AS run_id, ? AS created_at)",  # noqa: S608
        (run_id, created_at),
    ).fetchone()
    return bool(row[0])


@pytest.mark.parametrize("created_at", _EDGE_TIMES)
@pytest.mark.parametrize("run_id", _RUN_IDS)
def test_the_sql_key_predicate_agrees_with_parse_cursor(
    store: Store, created_at: str, run_id: str
) -> None:
    from review_run.runs import parse_cursor

    try:
        parse_cursor(f"{created_at},{run_id}")
        expected = True
    except ValueError:
        expected = False
    assert _sql_valid(store, run_id, created_at) is expected


def _insert_raw(store: Store, run_id: str, created_at: str) -> None:
    store._conn.execute("PRAGMA ignore_check_constraints = ON")
    store._conn.execute("INSERT INTO ids (run_id, reserved_at) VALUES (?, 'x')", (run_id,))
    store._conn.execute(
        "INSERT INTO runs (run_id, pr, repo, head_sha, state, phase, mode, skill, created_at)"
        " VALUES (?, 'host/o/r#1', 'host/o/r', ?, 'running', 'prefetch', 'headless', 's', ?)",
        (run_id, HEAD, created_at),
    )
    store._conn.execute("PRAGMA ignore_check_constraints = OFF")


_IMPOSSIBLE = [
    "2024-13-01T00:00:00.000Z",
    "2024-01-01T00:60:00.000Z",
    "2024-01-01T00:00:60.000Z",
    "2024-01-00T00:00:00.000Z",
    "2024-01-01T24:00:00.000Z",
]


def test_impossible_times_are_left_out_and_counted(store: Store, clock: Clock) -> None:
    from review_run.runs import list_runs

    valid = populate(store, clock, [1, 1])
    for i, created_at in enumerate(_IMPOSSIBLE):
        _insert_raw(store, f"rr-{'a' * 7}{'234567'[i]}", created_at)
    seen: list[int] = []
    doc = list_runs(store, on_corrupt=seen.append)
    assert sorted(r["run_id"] for r in doc["runs"]) == sorted(valid)
    assert seen == [len(_IMPOSSIBLE)]


def test_the_unlistable_count_honors_since(store: Store, clock: Clock) -> None:
    from review_run.runs import list_runs

    populate(store, clock, [1])
    _insert_raw(store, "rr-aaaaaaa2", "1999-01-01T00:00:00Z")  # old, no millis
    _insert_raw(store, "rr-aaaaaaa3", "zzz")  # sorts after any time: inside the window
    seen: list[int] = []
    list_runs(store, since=dt.datetime(2025, 1, 1, tzinfo=dt.UTC), on_corrupt=seen.append)
    assert seen == [1]


def test_a_truncated_page_without_a_cursor_is_an_error_not_a_silent_drop(
    store: Store, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run.errors import ReviewRunError
    from review_run.runs import list_runs

    populate(store, clock, [1])
    monkeypatch.setattr(store, "list_run_keys", lambda **_: ([("rr-abcdefgh", "bad")], True))
    with pytest.raises(ReviewRunError):
        list_runs(store)
