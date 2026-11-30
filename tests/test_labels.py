"""``label add`` and ``label remove`` (issue #50): what changes, what is refused, what is audited."""

# ruff: noqa: E501, SLF001

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
from typing import Any

import pytest

from review_run.store import NewRun, Store, default_state_root
from tests.conftest import validate_against
from tests.helpers import run_cli


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    root = default_state_root()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def make(root: Path, *labels: str, state: str = "running") -> str:
    with Store.open(root) as store:
        rid = store.reserve_id()
        store.create_run(
            NewRun(rid, "host/o/r#1", "host/o/r", "a" * 40, "headless", "s", labels=labels)
        )
        if state != "running":
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE runs SET state = ?, phase = NULL, reason = ?, exit_code = ?, finished_at = ?, escalated_at = ? WHERE run_id = ?",
                    (
                        state,
                        None
                        if state == "done"
                        else ("internal" if state == "failed" else "needs_input"),
                        0 if state == "done" else (12 if state == "failed" else 13),
                        None if state == "escalated" else "2026-06-01T00:00:00.000Z",
                        "2026-06-01T00:00:00.000Z" if state == "escalated" else None,
                        rid,
                    ),
                )
    return rid


def stored(root: Path, rid: str) -> list[str]:
    with Store.open(root) as store:
        run = store.get_run(rid)
    assert run is not None
    return list(run.labels)


def audit_records(root: Path) -> list[dict[str, Any]]:
    path = root / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def label_records(root: Path) -> list[dict[str, Any]]:
    return [r for r in audit_records(root) if r["action"] == "label"]


def test_add_appends_in_argument_order_and_prints_a_schema_valid_object(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1")
    res = run_cli(capsys, "--json", "label", "add", rid, "b=2", "c=3")
    assert res.code == 0
    doc = json.loads(res.out)
    validate_against("cli/label.json", doc)
    assert (doc["action"], doc["changed"], doc["applied"], doc["skipped"], doc["dry_run"]) == (
        "add",
        True,
        ["b=2", "c=3"],
        [],
        False,
    )
    assert doc["run"]["labels"] == ["a=1", "b=2", "c=3"] == stored(state, rid)


def test_add_is_idempotent_and_skips_present_pairs_even_repeated_ones(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1", "a=1")
    res = run_cli(capsys, "--json", "label", "add", rid, "a=1", "b=2", "b=2")
    doc = json.loads(res.out)
    assert (doc["applied"], doc["skipped"]) == (["b=2"], ["a=1"])
    again = json.loads(run_cli(capsys, "--json", "label", "add", rid, "a=1", "b=2").out)
    assert (again["changed"], again["applied"], again["skipped"]) == (False, [], ["a=1", "b=2"])
    assert stored(state, rid) == ["a=1", "a=1", "b=2"]


def test_remove_deletes_every_occurrence_keeps_order_and_is_idempotent(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1", "b=2", "a=1", "c=3")
    doc = json.loads(run_cli(capsys, "--json", "label", "remove", rid, "a=1", "z=9").out)
    validate_against("cli/label.json", doc)
    assert (doc["applied"], doc["skipped"], doc["changed"]) == (["a=1"], ["z=9"], True)
    assert stored(state, rid) == ["b=2", "c=3"]
    res = run_cli(capsys, "--json", "label", "remove", rid, "a=1")
    assert res.code == 0 and json.loads(res.out)["changed"] is False


def test_remove_matches_the_exact_pair_only(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1", "a=2")
    run_cli(capsys, "label", "remove", rid, "a=1")
    assert stored(state, rid) == ["a=2"]
    res = run_cli(capsys, "--json", "label", "remove", rid, "a")  # a bare key is not a pair
    assert res.code == 2 and stored(state, rid) == ["a=2"]


def test_an_added_label_is_found_by_list_and_a_removed_one_is_not(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state)
    run_cli(capsys, "label", "add", rid, "team=x")
    listed = json.loads(run_cli(capsys, "--json", "list", "--label", "team=x").out)
    assert [r["run_id"] for r in listed["runs"]] == [rid]
    run_cli(capsys, "label", "remove", rid, "team=x")
    assert json.loads(run_cli(capsys, "--json", "list", "--label", "team").out)["runs"] == []


@pytest.mark.parametrize("run_state", ["running", "escalated"])
def test_live_runs_accept_changes_and_leave_their_state_alone(
    state: Path, capsys: pytest.CaptureFixture[str], run_state: str
) -> None:
    rid = make(state, state=run_state)
    with Store.open(state) as store:
        before = store.get_run(rid)
    assert run_cli(capsys, "label", "add", rid, "k=v").code == 0
    with Store.open(state) as store:
        after = store.get_run(rid)
    assert before is not None and after is not None
    assert after.labels == ("k=v",)
    assert after.updated_at is not None and before.updated_at is not None
    assert after.updated_at > before.updated_at
    assert {**after.__dict__, "labels": (), "updated_at": None} == {
        **before.__dict__,
        "labels": (),
        "updated_at": None,
    }


@pytest.mark.parametrize("run_state", ["done", "failed"])
@pytest.mark.parametrize("op", ["add", "remove"])
def test_terminal_runs_are_refused_with_exit_20_and_unchanged(
    state: Path, capsys: pytest.CaptureFixture[str], run_state: str, op: str
) -> None:
    rid = make(state, "a=1", state=run_state)
    res = run_cli(capsys, "--json", "label", op, rid, "a=1")
    assert res.code == 20
    validate_against("cli/error.json", res.envelope())
    err = res.envelope()["error"]
    assert (err["code"], err["reason"], err["details"]) == (
        "refused",
        "run_terminal",
        {"state": run_state},
    )
    assert stored(state, rid) == ["a=1"] and label_records(state) == []


def test_unknown_ambiguous_and_malformed_runs(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(capsys, "label", "add", "rr-aaaaaaaa", "k=v").code == 10
    assert run_cli(capsys, "label", "add", "../x", "k=v").code == 2
    assert run_cli(capsys, "label", "add", "rr-a", "k=v").code == 2


def test_a_unique_prefix_resolves(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rid = make(state)
    assert run_cli(capsys, "label", "add", rid[:7], "k=v").code == 0
    assert stored(state, rid) == ["k=v"]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "novalue",
        "=v",
        "UPPER=v",
        "k=has space",
        "k=é",
        "k=v\n",
        "k=" + "x" * 257,
        "a" * 65 + "=v",
        "-k=v",
        "k=$(id)`x`",
        "zz=" + "é" * 3,
    ],
)
def test_a_label_outside_the_grammar_is_usage_and_never_echoed(
    state: Path, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    rid = make(state)
    res = run_cli(capsys, "--json", "label", "add", rid, bad)
    assert res.code == 2
    validate_against("cli/error.json", res.envelope())
    assert len(bad) < 8 or bad not in res.err + res.out
    assert stored(state, rid) == []


@pytest.mark.parametrize("key", ["owner", "run", "pr", "repo", "agent", "kind"])
@pytest.mark.parametrize("op", ["add", "remove"])
def test_reserved_keys_are_label_reserved(
    state: Path, capsys: pytest.CaptureFixture[str], key: str, op: str
) -> None:
    rid = make(state)
    res = run_cli(capsys, "--json", "label", op, rid, f"{key}=x")
    assert res.code == 2 and res.envelope()["error"]["reason"] == "label_reserved"


def test_the_bound_of_60_holds_in_total_and_nothing_is_added_past_it(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, *(f"k{i}=v" for i in range(59)))
    res = run_cli(capsys, "--json", "label", "add", rid, "x=1", "y=2")
    assert res.code == 2
    err = res.envelope()["error"]
    assert (err["reason"], err["details"]) == ("too_many_labels", {"max": 60})
    assert len(stored(state, rid)) == 59 and label_records(state) == []
    assert run_cli(capsys, "label", "add", rid, "x=1").code == 0
    assert len(stored(state, rid)) == 60
    assert run_cli(capsys, "label", "add", rid, "x=1").code == 0  # a present pair needs no room


def test_more_than_60_arguments_is_too_many_labels_before_state_is_read(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    res = run_cli(capsys, "--json", "label", "add", "rr-aaaaaaaa", *(f"k{i}=v" for i in range(61)))
    assert res.code == 2 and res.envelope()["error"]["reason"] == "too_many_labels"


def test_no_label_argument_is_usage(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rid = make(state)
    assert run_cli(capsys, "label", "add", rid).code == 2
    assert run_cli(capsys, "label", "bogus", rid, "k=v").code == 2


def test_dry_run_reports_and_writes_nothing(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1")
    doc = json.loads(run_cli(capsys, "--json", "label", "add", rid, "b=2", "--dry-run").out)
    validate_against("cli/label.json", doc)
    assert (doc["dry_run"], doc["changed"], doc["applied"]) == (True, False, ["b=2"])
    assert doc["run"]["labels"] == ["a=1"] == stored(state, rid)
    assert label_records(state) == []


def test_a_change_writes_one_closed_audit_record_and_a_noop_none(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1")
    run_cli(
        capsys, "label", "add", rid, "b=2", "a=1", "--actor", "human:amy", "--decision-id", "d1"
    )
    run_cli(capsys, "label", "add", rid, "b=2")  # no-op
    run_cli(capsys, "label", "remove", rid, "a=1")
    records = label_records(state)
    assert len(records) == 2
    first = records[0]
    assert (first["actor"], first["decision_id"], first["labels"]) == ("human:amy", ["d1"], [])
    assert first["target"] == {"run_id": rid, "pr": "host/o/r#1"}
    assert first["inputs"] == {"op": "add", "labels": ["b=2"]}
    assert first["result"] == {"status": "done", "applied": 1}
    assert records[1]["inputs"] == {"op": "remove", "labels": ["a=1"]}
    exported = run_cli(capsys, "export")
    assert (
        exported.code == 0
        and exported.out.count('"action": "label"') + exported.out.count('"action":"label"') == 2
    )


def test_audit_records_validate_against_the_schema(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state)
    run_cli(capsys, "label", "add", rid, "b=2")
    for record in label_records(state):
        validate_against("audit.json", record)


def test_an_audit_failure_prints_the_result_exits_12_and_keeps_the_change(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import review_run.labels as mod
    from review_run.errors import ReviewRunError

    def boom(*a: object, **k: object) -> str:
        raise ReviewRunError("failed", "state path is unsafe", reason="state_unsafe")

    monkeypatch.setattr(mod.AuditWriter, "record", boom)
    rid = make(state)
    res = run_cli(capsys, "--json", "label", "add", rid, "k=v")
    assert res.code == 12
    validate_against("cli/label.json", json.loads(res.out))
    assert stored(state, rid) == ["k=v"]


def test_human_output_names_the_action_and_whether_it_changed(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state)
    res = run_cli(capsys, "label", "add", rid, "k=v")
    assert res.code == 0
    assert "action: add" in res.out and "changed: yes" in res.out and "applied: k=v" in res.out
    assert "label: k=v" in res.out
    again = run_cli(capsys, "label", "add", rid, "k=v")
    assert "changed: no" in again.out and "skipped: k=v" in again.out
    dry = run_cli(capsys, "label", "add", rid, "z=1", "--dry-run")
    assert "action: add" in dry.out and "dry run: yes" in dry.out and "changed: no" in dry.out
    assert "would apply: z=1" in dry.out and "applied:" not in dry.out.replace("would apply:", "")
    dry_skip = run_cli(capsys, "label", "add", rid, "k=v", "--dry-run")
    assert "would skip: k=v" in dry_skip.out and "dry run: would" not in dry_skip.out


def test_the_agent_labels_and_run_row_are_not_touched_and_no_sibling_is_called(
    state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    import review_run.hooks as hooks_mod

    def forbidden(*a: object, **k: object) -> None:
        raise AssertionError("a sibling tool or a hook was called")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(hooks_mod, "deliver_pending", forbidden)
    rid = make(state, state="escalated")
    with Store.open(state) as store:
        before = store.get_run(rid)
        events_before = store.pending_events()
    assert run_cli(capsys, "label", "add", rid, "k=v").code == 0
    with Store.open(state) as store:
        run = store.get_run(rid)
        events_after = store.pending_events()
    assert (
        before is not None
        and run is not None
        and (run.state, run.reason, run.exit_code)
        == (
            "escalated",
            "needs_input",
            13,
        )
    )
    assert {**run.__dict__, "labels": (), "updated_at": None} == {
        **before.__dict__,
        "labels": (),
        "updated_at": None,
    }
    assert events_before == events_after == []


def test_prune_deletes_the_labels_with_the_run(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import datetime as dt

    from review_run.prune import PruneOptions, prune

    live = make(state, "a=1")
    rid = make(state, "a=1", state="done")
    with Store.open(state) as store:
        assert store.get_run(rid) is not None
    # an escalated run keeps taking labels; the done run is aged and pruned for real
    run_cli(capsys, "label", "add", live, "b=2")
    later = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
    result = prune(state, PruneOptions(dt.timedelta(days=30), "30d", now=lambda: later))
    assert result.deleted == 1
    with Store.open(state) as store:
        assert store.get_run(rid) is None
        assert store.get_run(live) is not None
        left = store._conn.execute("SELECT run_id, COUNT(*) FROM labels GROUP BY run_id").fetchall()
    assert [tuple(r) for r in left] == [(live, 2)]


def test_dry_run_on_a_terminal_run_is_refused_with_exit_20(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1", state="done")
    assert run_cli(capsys, "--json", "label", "add", rid, "b=2", "--dry-run").code == 20
    assert stored(state, rid) == ["a=1"]


def test_dry_run_exceeding_60_is_too_many_labels(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, *(f"k{i}=v" for i in range(59)))
    res = run_cli(capsys, "--json", "label", "add", rid, "x=1", "y=2", "--dry-run")
    assert res.code == 2 and res.envelope()["error"]["reason"] == "too_many_labels"
    assert len(stored(state, rid)) == 59


def test_removing_makes_room_for_a_following_add(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, *(f"k{i}=v" for i in range(60)))
    assert run_cli(capsys, "label", "add", rid, "x=1").code == 2
    assert run_cli(capsys, "label", "remove", rid, "k0=v").code == 0
    assert run_cli(capsys, "label", "add", rid, "x=1").code == 0
    assert len(stored(state, rid)) == 60 and stored(state, rid)[-1] == "x=1"


def test_a_terminal_runs_stored_outbox_payload_is_unchanged(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state, "a=1", state="done")
    payload = json.dumps({"labels": ["a=1"], "state": "done"})
    with Store.open(state) as store, store.transaction() as conn:
        conn.execute(
            "INSERT INTO events (event_id, run_id, hook, payload, audit, created_at) VALUES (?, ?, 'post-run', ?, '[]', '2026-06-01T00:00:00.000Z')",
            (f"{rid}-post-run-1", rid, payload),
        )
    assert run_cli(capsys, "label", "add", rid, "b=2").code == 20
    assert run_cli(capsys, "label", "remove", rid, "a=1").code == 20
    with Store.open(state) as store:
        row = store._conn.execute("SELECT payload FROM events WHERE run_id = ?", (rid,)).fetchone()
    assert row[0] == payload


def test_an_oserror_or_valueerror_from_the_audit_writer_exits_12_and_keeps_the_change(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import review_run.labels as mod

    for exc in (OSError("disk full"), ValueError("bad record")):

        def boom(*a: object, _exc: Exception = exc, **k: object) -> str:
            raise _exc

        monkeypatch.setattr(mod.AuditWriter, "record", boom)
        rid = make(state)
        res = run_cli(capsys, "--json", "label", "add", rid, "k=v")
        assert res.code == 12
        validate_against("cli/label.json", json.loads(res.out))
        assert stored(state, rid) == ["k=v"]


def test_61_identical_arguments_are_one_label(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = make(state)
    res = run_cli(capsys, "--json", "label", "add", rid, *(["k=v"] * 61))
    assert res.code == 0 and json.loads(res.out)["applied"] == ["k=v"]
    assert stored(state, rid) == ["k=v"]


def test_a_run_pruned_right_after_the_commit_is_still_audited(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import review_run.labels as mod

    real = mod._apply

    def apply_then_prune(*a: Any, **k: Any) -> Any:
        out = real(*a, **k)
        with Store.open(state) as store, store.transaction() as conn:
            conn.execute("DELETE FROM labels WHERE run_id = ?", (a[1],))
            conn.execute("DELETE FROM runs WHERE run_id = ?", (a[1],))
        return out

    monkeypatch.setattr(mod, "_apply", apply_then_prune)
    rid = make(state)
    res = run_cli(capsys, "--json", "label", "add", rid, "k=v")
    assert res.code == 0
    (record,) = label_records(state)
    assert record["inputs"]["labels"] == ["k=v"]


def _worker(root: str, rid: str, label: str, barrier: Any) -> None:
    from review_run.audit import Caller
    from review_run.labels import LabelOptions, change_labels

    barrier.wait(10)
    change_labels(
        Path(root),
        rid,
        "add",
        [label],
        LabelOptions(caller=Caller.resolve("auto:t", stdin_tty=False)),
    )


def test_concurrent_adds_each_land_once_and_positions_do_not_collide(state: Path) -> None:
    rid = make(state)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    procs = [
        ctx.Process(target=_worker, args=(str(state), rid, f"k{i}=v", barrier)) for i in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    assert sorted(stored(state, rid)) == [f"k{i}=v" for i in range(4)]


def test_a_run_that_ends_while_labels_change_is_refused_not_edited(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the state is re-read inside the transaction: ending the run first makes the add a refusal
    rid = make(state)
    with Store.open(state) as store, store.transaction() as conn:
        conn.execute(
            "UPDATE runs SET state='failed', phase=NULL, reason='internal', exit_code=12, finished_at='2026-06-01T00:00:00.000Z' WHERE run_id=?",
            (rid,),
        )
    assert run_cli(capsys, "label", "add", rid, "k=v").code == 20
    assert stored(state, rid) == []


def test_the_longest_legal_label_is_added_and_audited(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    longest = "k" * 64 + "=" + "v" * 256
    rid = make(state)
    assert run_cli(capsys, "label", "add", rid, longest).code == 0
    (record,) = label_records(state)
    assert record["inputs"]["labels"] == [longest]
    validate_against("audit.json", record)
