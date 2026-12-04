"""The ``run --no-wait`` caller contract of interface.md, section ``run`` (issue #135).

One test per statement of the contract table; statements already pinned elsewhere are pinned by
a test named in the interface text, and the ones pinned here are asserted through the CLI (the
caller's view: stdout, exit code, and the store as ``list``/``show`` read it).
"""

from __future__ import annotations

import json
import re

import pytest

from review_run.store import Store, default_state_root
from tests.conftest import validate_against
from tests.helpers import Result, run_cli
from tests.run_helpers import PR_URL, World
from tests.test_meta import artifact_text
from tests.test_outcome import python_shell


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    world.config()
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())

    def call(*argv: str) -> Result:
        return run_cli(capsys, "--config", str(world.tmp / "config.yaml"), *argv)

    return call


def stored(run_id: str):  # type: ignore[no-untyped-def]
    with Store.open(default_state_root()) as store:
        return store.get_run(run_id)


def run_rows() -> int:
    with Store.open(default_state_root()) as store:
        ids, _ = store.list_run_ids()
    return len(ids)


# -- what is printed ---------------------------------------------------------------------------------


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


# -- the run continues detached; the process finalizes nothing -----------------------------------------


def test_the_runner_does_not_wait_or_finalize_and_a_refreshing_show_does(  # type: ignore[no-untyped-def]
    world: World, cli
) -> None:
    run_id = cli("--json", "run", PR_URL, "--no-wait").envelope()["run_id"]
    assert world.fb.calls("agent-spawn", "wait") == []  # review-run never waited
    assert world.fb.calls("agent-spawn", "teardown") == []
    agent = stored(run_id).agent_id
    assert world.fb.run("agent-spawn", "wait", agent, "--json").returncode == 0  # the session ends
    assert cli("--json", "show", "--no-refresh", run_id).envelope()["state"] == "running"
    waited = cli("--json", "wait", run_id, "--timeout", "30s")
    assert waited.code == 0 and waited.envelope()["state"] == "done"


def test_wait_exits_with_the_outcome_of_the_run(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    run_id = cli("--json", "run", PR_URL, "--no-wait").envelope()["run_id"]
    world.fb.run("agent-spawn", "wait", stored(run_id).agent_id, "--json")
    res = cli("--json", "wait", run_id, "--timeout", "30s")
    assert res.code == 13 and res.envelope()["state"] == "escalated"


# -- exit 0 is not the only exit ------------------------------------------------------------------------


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
    assert missing.code == 12 and missing.envelope()["error"]["code"] == "failed"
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


# -- finding the run, and duplicates ---------------------------------------------------------------------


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
