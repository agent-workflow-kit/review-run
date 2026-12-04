"""The ``run --no-wait`` caller contract of interface.md, section ``run`` (issue #135).

One test per statement of the contract table; statements already pinned elsewhere are pinned by
a test named in the interface text, and the ones pinned here are asserted through the CLI (the
caller's view: stdout, exit code, and the store as ``list``/``show`` read it).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3

import pytest

from review_run import signals
from review_run import store as store_mod
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.runner import run_review
from review_run.store import Run, Store, default_state_root
from tests.conftest import validate_against
from tests.crash_helpers import PY_SHELL, Crash, agent_status, crash_after, kill_runner
from tests.helpers import Result, run_cli
from tests.run_helpers import PR, PR_URL, REPO, World
from tests.test_meta import artifact_text
from tests.test_outcome import python_shell
from tests.test_signals import SIGNALS, assert_canceled, fire


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    world.config()
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())

    def call(*argv: str) -> Result:
        return run_cli(capsys, "--config", str(world.tmp / "config.yaml"), *argv)

    return call


def stored(run_id: str) -> Run:
    with Store.open(default_state_root()) as store:
        run = store.get_run(run_id)
    assert run is not None
    return run


def run_rows() -> int:
    with Store.open(default_state_root()) as store:
        ids, _ = store.list_run_ids()
    return len(ids)


# -- what is printed --------------------------------------------------------------------------


def test_stdout_is_the_run_id_alone_and_exit_0(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("run", PR_URL, "--no-wait")
    assert res.code == 0 and res.err == ""
    assert re.fullmatch(r"rr-[0-9A-Za-z-]+\n", res.out), res.out


def test_json_stdout_is_the_run_object_of_a_started_session(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "run", PR_URL, "--no-wait", "--label", "queue=review", "--label", "k=v")
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/run.json", doc)
    assert doc["state"] == "running" and doc["phase"] == "session"
    assert doc["reason"] is None and doc["exit_code"] is None and doc["finished_at"] is None
    assert doc["artifact"] is None and doc["summary"] is None and doc["failure"] is None
    assert doc["agent_id"] and doc["csession_id"] and doc["head_sha"] and doc["anchor"]
    assert {"k=v", "queue=review"} <= set(doc["labels"])
    assert doc["schema_version"] == 1
    row = stored(doc["run_id"])
    assert (row.agent_id, row.csession_id, row.awaited_run) == (
        doc["agent_id"],
        doc["csession_id"],
        1,
    )  # stored in the same transaction as the id the caller got


# -- the run continues detached; the process finalizes nothing --------------------------------


def test_the_runner_does_not_wait_or_finalize_and_a_refreshing_show_does(  # type: ignore[no-untyped-def]
    world: World, cli
) -> None:
    run_id = cli("--json", "run", PR_URL, "--no-wait").envelope()["run_id"]
    assert world.fb.calls("agent-spawn", "wait") == []  # review-run never waited
    assert world.fb.calls("agent-spawn", "teardown") == []
    agent = stored(run_id).agent_id or ""
    assert world.fb.run("agent-spawn", "wait", agent, "--json").returncode == 0  # the session ends
    assert cli("--json", "show", "--no-refresh", run_id).envelope()["state"] == "running"
    waited = cli("--json", "wait", run_id, "--timeout", "30s")
    assert waited.code == 0 and waited.envelope()["state"] == "done"


def test_wait_exits_with_the_outcome_of_the_run(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    run_id = cli("--json", "run", PR_URL, "--no-wait").envelope()["run_id"]
    world.fb.run("agent-spawn", "wait", stored(run_id).agent_id or "", "--json")
    res = cli("--json", "wait", run_id, "--timeout", "30s")
    assert res.code == 13 and res.envelope()["state"] == "escalated"


# -- exit 0 is not the only exit --------------------------------------------------------------


def test_a_launch_that_fails_is_exit_12_with_the_run_object_not_the_id(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "launch_error")
    res = cli("--json", "run", PR_URL, "--no-wait")
    assert res.code == 12
    doc = res.envelope()
    validate_against("cli/run.json", doc)
    assert (doc["state"], doc["reason"]) == ("failed", "launch_failed")
    human = cli("run", PR_URL, "--no-wait")
    assert human.code == 12 and human.out.count("\n") > 1  # the summary, not the bare id


def test_errors_before_the_store_have_no_run_record(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    usage = cli("--json", "run", PR_URL, "--no-wait", "--label", "run=x")
    assert usage.code == 2 and usage.envelope()["error"]["reason"] == "label_reserved"
    world.router.missing.add("forgectl")
    missing = cli("--json", "run", PR_URL, "--no-wait")
    # the fake gateway cannot reach the preflight's own `tool_missing` (pinned in
    # tests/test_preflight.py); here the lower call fails, which the contract also maps to 12
    error = missing.envelope()["error"]
    assert missing.code == 12 and error["code"] == "failed"
    assert (error["reason"], error["lower_code"]) == ("lower_failed", "tool_missing")
    assert run_rows() == 0


def test_a_pre_run_veto_and_escalation_are_envelopes_with_no_run(  # type: ignore[no-untyped-def]
    world: World, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_shell(monkeypatch, "review_run.cli", "Options")
    veto = cli("--json", "run", PR_URL, "--no-wait", "--hook", "pre-run=raise SystemExit(11)")
    assert veto.code == 11 and veto.envelope()["error"]["code"] == "vetoed"
    esc = cli("--json", "run", PR_URL, "--no-wait", "--hook", "pre-run=raise SystemExit(13)")
    assert esc.code == 13
    doc = esc.envelope()
    assert doc["error"]["code"] == "escalated" and doc["error"]["hook"] == "pre-run"
    assert "run_id" not in doc and run_rows() == 0


# -- finding the run, and duplicates ----------------------------------------------------------


def test_the_run_is_found_by_the_callers_label(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id = cli("--json", "run", PR_URL, "--no-wait", "--label", "job=abc").envelope()["run_id"]
    listed = json.loads(cli("--json", "list", "--label", "job=abc").out)
    assert [r["run_id"] for r in listed["runs"]] == [run_id]


def test_two_runs_of_the_same_pr_coexist_no_deduplication(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    first = cli("--json", "run", PR_URL, "--no-wait").envelope()
    second = cli("--json", "run", PR_URL, "--no-wait").envelope()
    assert first["run_id"] != second["run_id"] and first["agent_id"] != second["agent_id"]
    assert (first["state"], second["state"]) == ("running", "running")
    assert run_rows() == 2


# -- the other exits --------------------------------------------------------------------------


def test_a_launch_that_returns_a_final_session_run_escalates_in_the_command(  # type: ignore[no-untyped-def]
    world: World, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    done = world.fb.run(
        "agent-spawn", "launch", "--kind", "review", "--mode", "headless", "--skill", "p:s",
        "--wait", "--json", "--label", "owner=review-run", "--label", "run=rr-aaaaaaaa",
        "--label", f"pr={PR}", "--label", f"repo={REPO}",
    )  # fmt: skip
    assert done.returncode == 13
    world.fb.script("agent-spawn", "launch", {"json": json.loads(done.stdout), "exit": 13})
    monkeypatch.setattr(store_mod, "generate_run_id", lambda: "rr-aaaaaaaa")
    res = cli("--json", "run", PR_URL, "--no-wait")
    assert res.code == 13
    doc = res.envelope()
    validate_against("cli/run.json", doc)
    assert (doc["state"], doc["reason"], doc["exit_code"]) == ("escalated", "needs_input", 13)


def _store_newer(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    root = default_state_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "runs").mkdir(exist_ok=True, mode=0o700)
    conn = sqlite3.connect(root / "state.db")
    conn.execute("CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (id, version) VALUES (1, 999)")
    conn.commit()
    conn.close()
    (root / "state.db").chmod(0o600)


def _store_unsafe(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    root = default_state_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "runs").mkdir(exist_ok=True, mode=0o700)
    target = world.tmp / "elsewhere.db"
    target.write_bytes(b"")
    (root / "state.db").symlink_to(target)


def _no_tmux(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "dry_run_no_tmux")


def _too_old(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("agent-spawn", "--version", {"version": "0.1.9"})


def _closed(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("forgectl", "closed")


def _not_found(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("forgectl", "not_found")


@pytest.mark.parametrize(
    ("setup", "extra", "code", "reason"),
    [
        (_not_found, (), 10, "not_found"),
        (_closed, (), 20, "not_open"),
        (_too_old, (), 12, "tool_too_old"),
        (_no_tmux, ("--mode", "interactive"), 12, "no_tmux"),
        (_store_newer, (), 12, "schema_newer"),
        (_store_unsafe, (), 12, "state_unsafe"),
    ],
    ids=["not_found", "not_open", "tool_too_old", "no_tmux", "schema_newer", "state_unsafe"],
)
def test_an_error_before_the_run_record_is_an_envelope_with_its_exit_code(  # type: ignore[no-untyped-def]
    world: World, cli, setup, extra: tuple[str, ...], code: int, reason: str
) -> None:
    setup(world, cli)
    res = cli("--json", "run", PR_URL, "--no-wait", *extra)
    assert res.code == code, res.err
    error = res.envelope()["error"]
    assert (error.get("reason") or error["code"]) == reason
    assert "run_id" not in res.envelope()
    assert [c for c in world.fb.calls("agent-spawn", "launch") if "--dry-run" not in c.argv] == []


# -- signals ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("signum", "code"), SIGNALS)
def test_a_signal_in_prefetch_of_a_no_wait_run_cancels_it_as_for_a_blocking_run(
    world: World, signum: int, code: int
) -> None:
    plan = world.plan()
    world.router.on_run = lambda argv: (
        fire(signum) if argv[0] in ("forgectl", "pr-comment") else None
    )
    with signals.install():
        run = run_review(plan, world.root, world.options(no_wait=True))
    assert_canceled(world, run, code)
    assert world.fb.calls("agent-spawn") == []


def test_a_returned_no_wait_run_is_left_running_with_its_agent_untouched(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id = cli("--json", "run", PR_URL, "--no-wait").envelope()["run_id"]
    row = stored(run_id)
    assert (row.state, row.phase, row.cancel_requested_at) == ("running", "session", None)
    assert agent_status(world, row.agent_id or "") in ("launching", "live")
    for command in ("stop", "teardown", "wait"):
        assert world.fb.calls("agent-spawn", command) == []


# -- a runner that died before the store -----------------------------------------------------


def test_a_runner_that_died_before_the_store_leaves_a_row_found_by_label_and_adopted(  # type: ignore[no-untyped-def]
    world: World, cli
) -> None:
    sub = World(world.fb, world.router, default_state_root(), world.plugin, world.tmp)
    crash_after(world, "agent-spawn", "launch")  # started, never stored by the runner
    with pytest.raises(Crash):
        sub.run(request={"labels": ("job=x",)}, no_wait=True)
    world.router.on_run = None
    listed = json.loads(cli("--json", "list", "--label", "job=x").out)["runs"]
    assert len(listed) == 1
    run_id = listed[0]["run_id"]
    shown = cli("--json", "show", "--no-refresh", run_id).envelope()
    assert (shown["state"], shown["agent_id"]) == ("running", None)
    assert "job=x" in shown["labels"]
    kill_runner(sub.root, run_id)

    def later() -> dt.datetime:
        return dt.datetime.now(dt.UTC) + dt.timedelta(seconds=200)

    opts = ReconcileOptions(config_path=world.tmp / "config.yaml", shell=PY_SHELL, now=later)
    assert [c.kind for c in reconcile(sub.root, opts).changes][:1] == ["agent_adopted"]
    row = stored(run_id)
    assert (row.state, row.agent_id is not None) == ("running", True)
    assert "job=x" in cli("--json", "show", "--no-refresh", run_id).envelope()["labels"]


# -- stable fields ----------------------------------------------------------------------------

STABLE = ("run_id", "pr", "repo", "head_sha", "agent_id", "csession_id")


def test_the_identifying_fields_do_not_change_after_the_store(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    first = cli("--json", "run", PR_URL, "--no-wait", "--label", "k=v").envelope()
    run_id = first["run_id"]
    world.fb.run("agent-spawn", "wait", first["agent_id"], "--json")  # the session ends
    cli("--json", "label", "add", run_id, "extra=1")
    final = cli("--json", "wait", run_id, "--timeout", "30s").envelope()
    shown = cli("--json", "show", "--no-refresh", run_id).envelope()
    for later in (final, shown):
        assert {k: later[k] for k in STABLE} == {k: first[k] for k in STABLE}
        assert later["state"] == "done" and later["phase"] != first["phase"]
        assert later["updated_at"] != first["updated_at"]
        assert (first["exit_code"], later["exit_code"]) == (None, 0)  # an outcome field changes
        assert {"k=v", "extra=1"} <= set(later["labels"]) and "extra=1" not in first["labels"]
