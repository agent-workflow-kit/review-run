"""The throwaway lifecycle of the code run (issue #32): creation, skip reasons, removal on every
path, leaks, reconcile and the flow's integration. The sandbox and runner are #33 and #34: the
default runner reports ``skipped(sandbox_unavailable)`` and tests inject runners to see the
lifecycle around them."""

# ruff: noqa: E501, F811

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from review_run import coderun, signals, throwaway
from review_run import store as store_mod
from review_run.audit import Caller
from review_run.coderun import RunContext
from review_run.meta import code_run_of
from review_run.prompt import SKIP_REASONS, CodeRunInput
from review_run.runner import run_review
from tests.fake_scenarios import _err
from tests.run_helpers import REPO, World
from tests.test_outcome import poke
from tests.test_reconcile import cli, kinds, rec  # noqa: F401 (fixtures)

CONFIG = f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n"
SHA = "c" * 40


@pytest.fixture
def code_world(world: World) -> World:
    world.config_text = CONFIG
    world.root = world.tmp / "xdg-state" / "review-run"  # where the ``cli`` fixture looks
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    return world


def records(world: World) -> dict[str, Any]:
    return world.fb.state().get("wtctl", {}).get("records", {})


def wt_calls(world: World, command: str) -> list[Any]:
    return world.fb.calls("wtctl", command)


def log_lines(world: World) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (world.root / "log.jsonl").read_text().splitlines()]


def run_dir_file(world: World, run_id: str, name: str) -> Any:
    return json.loads((world.root / "runs" / run_id / name).read_text())


# -- the default flow ---------------------------------------------------------------------------


def test_a_configured_run_creates_skips_and_removes_the_throwaway(code_world: World) -> None:
    world = code_world
    run = world.run()
    assert run.state == "escalated" and run.reason != "internal"
    (create,) = wt_calls(world, "create")
    argv = create.argv
    assert argv[:3] == ["create", "--throwaway", "--repo"] or "--throwaway" in argv
    assert argv[argv.index("--repo") + 1] == REPO
    assert run.anchor is not None
    assert argv[argv.index("--ref") + 1] == run.anchor["head_sha"]
    assert argv[argv.index("--source") + 1] == "auto"
    labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
    assert labels == ["owner=review-run", f"run={run.run_id}"]
    assert argv[argv.index("--actor") + 1] == "human:alice"
    (remove,) = wt_calls(world, "remove")
    (record,) = records(world).values()
    assert remove.argv[1] == record["id"] and record["state"] == "removed"
    assert not os.path.exists(record["path"])
    assert run.throwaway_id is None
    doc = run_dir_file(world, run.run_id, "code-run.json")
    assert code_run_of(doc)["status"] == "skipped" and doc["reason"] == "sandbox_unavailable"


def test_the_phase_and_the_audit_record_of_the_code_run(code_world: World) -> None:
    world = code_world
    run = world.run()
    assert any(
        r["event"] == "phase_change" and r.get("phase") == "code_run" for r in log_lines(world)
    )
    audit = [json.loads(x) for x in (world.root / "audit.jsonl").read_text().splitlines()]
    (code,) = [r for r in audit if r["action"] == "code_run"]
    assert code["target"]["run_id"] == run.run_id
    assert code["inputs"]["throwaway_id"] is not None and code["inputs"]["sandbox"] is None
    assert code["result"] == {"status": "skipped", "reason": "sandbox_unavailable"}
    assert "make" not in json.dumps(code)  # a hash, never the argv


def test_a_repo_without_run_pr_code_never_calls_wtctl(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    world.run()
    assert world.fb.calls("wtctl") == []


def test_decision_ids_are_passed_to_create_and_remove(code_world: World) -> None:
    world = code_world
    world.run(caller=Caller("human:alice", "flag", False, ("d1",), ()))
    for command in ("create", "remove"):
        argv = wt_calls(world, command)[0].argv
        assert argv[argv.index("--decision-id") + 1] == "d1"


# -- the runner seam ----------------------------------------------------------------------------


def test_the_runner_sees_a_verified_throwaway_and_it_is_removed_after(code_world: World) -> None:
    world = code_world
    seen: list[RunContext] = []

    def runner(ctx: RunContext) -> CodeRunInput:
        assert os.path.isdir(ctx.throwaway.path) and not os.path.islink(ctx.throwaway.path)
        assert world.store().get_run(ctx.run_id).throwaway_id == ctx.throwaway.id  # type: ignore[union-attr]
        assert world.store().get_run(ctx.run_id).phase == "code_run"  # type: ignore[union-attr]
        assert ctx.config["command"] == ["make", "test"]
        seen.append(ctx)
        return CodeRunInput.skipped("sandbox_failed")

    run = world.run(code_runner=runner)
    assert len(seen) == 1
    assert not os.path.exists(seen[0].throwaway.path) and run.throwaway_id is None
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_failed"


def test_a_runner_that_raises_still_gets_its_throwaway_removed(code_world: World) -> None:
    world = code_world

    def runner(ctx: RunContext) -> CodeRunInput:
        raise RuntimeError("boom")

    run = world.run(code_runner=runner)
    assert (run.state, run.reason, run.exit_code) == ("failed", "internal", 12)
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None


def test_a_signal_during_the_runner_removes_the_throwaway_and_cancels(code_world: World) -> None:
    world = code_world

    def runner(ctx: RunContext) -> CodeRunInput:
        raise signals.SignalExit(143, signal.SIGTERM)

    run = world.run(code_runner=runner)
    assert (run.state, run.reason, run.exit_code) == ("failed", "canceled", 143)
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None


def test_a_signal_during_create_removes_what_carries_the_labels(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = code_world
    real = throwaway.create

    def interrupted(repo: str, sha: str, run_id: str, actor: str, ids: Any) -> Any:
        real(repo, sha, run_id, actor, ids)  # wtctl created it, then the signal arrived
        raise signals.SignalExit(143, signal.SIGTERM)

    monkeypatch.setattr(coderun, "create", interrupted)
    run = world.run()
    assert (run.state, run.reason) == ("failed", "canceled")
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None


# -- skip reasons -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("ref_not_found", "ref_unavailable"),
        ("create_vetoed", "throwaway_refused"),
        ("create_escalated", "throwaway_refused"),
        ("fetch_failed", "throwaway_failed"),
        ("auth_required", "throwaway_failed"),
    ],
)
def test_a_failed_create_is_a_closed_skip_reason(
    code_world: World, scenario: str, reason: str
) -> None:
    world = code_world
    world.fb.use("wtctl", scenario)
    run = world.run()
    assert run.state == "escalated"
    doc = run_dir_file(world, run.run_id, "code-run.json")
    assert (doc["status"], doc["reason"]) == ("skipped", reason)
    assert code_run_of(doc)["reason"] == reason
    assert wt_calls(world, "remove") == [] and records(world) == {}
    assert run.throwaway_id is None  # the marker is cleared: nothing was created


def test_a_missing_wtctl_at_create_time_is_wtctl_missing(code_world: World) -> None:
    world = code_world
    plan = world.plan()
    world.router.missing.add("wtctl")
    run = run_review(plan, world.root, world.options())
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "wtctl_missing"
    assert run.throwaway_id is None
    audit = (world.root / "audit.jsonl").read_text()
    assert '"code_run"' not in audit  # never attempted


def test_wtctl_printing_nonsense_is_throwaway_failed_and_looks_by_label(code_world: World) -> None:
    world = code_world
    world.fb.script("wtctl", "create", {"stdout_raw": "not json", "schema": None})
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert wt_calls(world, "list")  # the label lookup for an orphan
    assert run.throwaway_id is None


def make_real_record(world: World, run_id: str, *labels: str) -> dict[str, Any]:
    done = world.fb.run(
        "wtctl", "create", "--throwaway", "--repo", REPO, "--ref", SHA,
        *[x for lab in labels for x in ("--label", lab)], "--actor", "human:alice", "--json",
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_record_without_our_labels_is_never_removed(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = code_world
    doc = make_real_record(world, "rr-bbbbbbbb", "owner=other", "run=rr-bbbbbbbb")
    world.fb.script("wtctl", "create", {"json": doc, "exit": 0, "schema": None})
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert wt_calls(world, "remove") == []
    assert records(world)[doc["record"]["id"]]["state"] == "active"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(path=r["path"] + "/../" + r["id"]),
        lambda r: r.update(path="relative/" + r["id"]),
        lambda r: r.update(state="creating"),
        lambda r: r.update(ref="d" * 40),
        lambda r: r.update(base_dir="/elsewhere"),
    ],
)
def test_a_record_of_ours_that_fails_a_check_is_removed_by_id_and_skipped(
    code_world: World, mutate: Any
) -> None:
    world = code_world
    run_label = "run=rr-aaaaaaaa"
    doc = make_real_record(world, "rr-aaaaaaaa", "owner=review-run", run_label)
    mutate(doc["record"])
    world.fb.script("wtctl", "create", {"json": doc, "exit": 0, "schema": None})
    # the run's own id differs from the label of the scripted record: pin it
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(store_mod, "generate_run_id", lambda: "rr-aaaaaaaa")
        run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert [c.argv[1] for c in wt_calls(world, "remove")] == [doc["record"]["id"]]
    assert run.throwaway_id is None


def test_a_symlinked_directory_is_refused(code_world: World, tmp_path: Path) -> None:
    world = code_world
    doc = make_real_record(world, "rr-aaaaaaaa", "owner=review-run", "run=rr-aaaaaaaa")
    path = Path(doc["record"]["path"])
    path.rmdir()
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    path.symlink_to(target)
    world.fb.script("wtctl", "create", {"json": doc, "exit": 0, "schema": None})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(store_mod, "generate_run_id", lambda: "rr-aaaaaaaa")
        run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert target.is_dir()  # nothing followed


# -- removal and leaks --------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["remove_in_use", "remove_busy"])
def test_a_removal_that_is_in_use_or_busy_is_retried_once_after_a_wait(
    code_world: World, scenario: str
) -> None:
    world = code_world
    world.fb.use("wtctl", scenario)
    run = world.run()
    assert len(wt_calls(world, "remove")) == 2
    assert throwaway.RETRY_WAIT in world.sleeps
    assert run.throwaway_id is None and "throwaway_leaked" not in run.warnings


@pytest.mark.parametrize("scenario", ["remove_in_use_always", "remove_partial"])
def test_a_second_failure_records_a_leak_and_the_run_goes_on(
    code_world: World, scenario: str
) -> None:
    world = code_world
    world.fb.use("wtctl", scenario)
    run = world.run()
    assert run.state == "escalated"  # a leak never fails the run
    assert len(wt_calls(world, "remove")) == 2
    assert run.throwaway_id is not None and "throwaway_leaked" in run.warnings
    assert any(r["event"] == "throwaway_leaked" and r["tool"] == "wtctl" for r in log_lines(world))


def test_any_other_removal_failure_is_not_retried(code_world: World) -> None:
    world = code_world
    world.fb.script("wtctl", "remove", _err(20, "refused", "x", reason="unlinked"))
    run = world.run()
    assert len(wt_calls(world, "remove")) == 1 and run.throwaway_id is not None


def test_a_hostile_remove_answer_counts_as_a_leak(code_world: World) -> None:
    world = code_world
    world.fb.script("wtctl", "remove", {"stdout_raw": "{}", "schema": None})
    run = world.run()
    assert run.throwaway_id is not None and "throwaway_leaked" in run.warnings


def test_five_recorded_leaks_skip_the_code_run(code_world: World) -> None:
    world = code_world
    with world.store() as store:
        for i in range(5):
            run_id = store.reserve_id()
            store.create_run(
                store_mod.NewRun(
                    run_id=run_id,
                    pr="github.com/o/r#9",
                    repo=REPO,
                    head_sha=SHA,
                    mode="headless",
                    skill="p:s",
                )
            )
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE runs SET state='failed', phase=NULL, reason='runner_lost', exit_code=12, throwaway_id=? WHERE run_id=?",
                    (f"wt-aaaaaaa{'abcde'[i]}", run_id),
                )
        assert store.leaked_throwaway_count() == 5
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_leaks"
    assert world.fb.calls("wtctl") == []
    assert run.throwaway_id is None


def test_four_leaks_do_not_skip(code_world: World) -> None:
    world = code_world
    with world.store() as store:
        for i in range(4):
            run_id = store.reserve_id()
            store.create_run(
                store_mod.NewRun(
                    run_id=run_id,
                    pr="github.com/o/r#9",
                    repo=REPO,
                    head_sha=SHA,
                    mode="headless",
                    skill="p:s",
                )
            )
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE runs SET state='failed', phase=NULL, reason='runner_lost', exit_code=12, throwaway_id=? WHERE run_id=?",
                    (f"wt-aaaaaaa{'abcde'[i]}", run_id),
                )
    world.run()
    assert wt_calls(world, "create")


# -- the store ----------------------------------------------------------------------------------


def test_only_terminal_runs_with_a_recorded_throwaway_are_leaks(code_world: World) -> None:
    world = code_world
    run = world.run()  # escalated, throwaway removed
    with world.store() as store:
        assert store.leaked_throwaways(10) == []
        lease = store.acquire_lease(store_mod.lease_name(run.run_id))
        assert lease is not None
        assert store.set_throwaway(run.run_id, "wt-aaaaaaaa", lease=lease)
        assert store.leaked_throwaways(10) == []  # a live run's is its own business
        assert not store.set_throwaway(run.run_id, None, lease=lease, only_if="wt-bbbbbbbb")
        assert store.set_throwaway(run.run_id, None, lease=lease, only_if="wt-aaaaaaaa")
        store.release_lease(lease)


# -- reconcile ----------------------------------------------------------------------------------


def leaked_run(world: World) -> str:
    """A run that ended with its throwaway still recorded (its removal failed)."""
    world.fb.use("wtctl", "remove_partial")
    run = world.run()
    assert run.throwaway_id is not None
    poke(run.run_id, state="failed", reason="runner_lost", exit_code=12)
    world.fb.script("wtctl", "remove")  # the next calls succeed
    return run.run_id


def test_reconcile_removes_a_recorded_leak(code_world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    (leak,) = records(world).values()
    # wtctl's tombstone is not listed: re-create the leaked state (the fake removed nothing)
    assert leak["state"] == "active"
    doc = rec(cli)
    assert (run_id, "throwaway_removed") in kinds(doc)
    assert "throwaway_leaked" not in doc["warnings"]
    assert records(world)[leak["id"]]["state"] == "removed"
    with world.store() as store:
        assert store.get_run(run_id).throwaway_id is None  # type: ignore[union-attr]
    assert not [c for c in kinds(rec(cli)) if c[1].startswith("throwaway")]


def test_reconcile_reports_a_leak_that_remains_with_the_warning(code_world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    world.fb.use("wtctl", "remove_partial")
    doc = rec(cli)
    assert (run_id, "throwaway_leaked") in kinds(doc)
    assert doc["warnings"] == ["throwaway_leaked"]
    with world.store() as store:
        assert store.get_run(run_id).throwaway_id is not None  # type: ignore[union-attr]


def test_reconcile_never_removes_a_record_without_the_runs_labels(code_world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    stranger = make_real_record(world, "rr-bbbbbbbb", "owner=review-run", "run=rr-bbbbbbbb")[
        "record"
    ]
    poke(run_id, throwaway_id=stranger["id"])  # the row names someone else's throwaway
    with world.store() as store:
        row = store.get_run(run_id)
    assert row is not None
    rec(cli)
    assert records(world)[stranger["id"]]["state"] == "active"
    removes = [c.argv[1] for c in wt_calls(world, "remove")]
    assert stranger["id"] not in removes


def test_reconcile_finds_a_throwaway_by_label_for_the_creation_marker(
    code_world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    poke(run_id, throwaway_id=throwaway.PENDING)
    doc = rec(cli)
    assert (run_id, "throwaway_removed") in kinds(doc)
    (change,) = [c for c in doc["changes"] if c["kind"] == "throwaway_removed"]
    assert change["details"] == {"throwaway_id": None}


def test_reconcile_dry_run_plans_and_calls_nothing(code_world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    before = len(world.fb.calls("wtctl"))
    doc = rec(cli, "--dry-run")
    assert (run_id, "throwaway_removed") in kinds(doc)
    assert len(world.fb.calls("wtctl")) == before


def test_reconcile_ends_a_runner_lost_code_run_and_removes_its_throwaway(
    code_world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    """A runner killed in phase code_run: the run is ended runner_lost and, in the same pass,
    the throwaway it recorded is removed."""
    world = code_world
    from tests.test_cancel import live_run_without_agent

    run_id = live_run_without_agent(world)
    made = make_real_record(world, run_id, "owner=review-run", f"run={run_id}")["record"]
    poke(run_id, throwaway_id=made["id"], phase="code_run")
    doc = rec(cli)
    assert (run_id, "runner_lost") in kinds(doc) and (run_id, "throwaway_removed") in kinds(doc)
    assert records(world)[made["id"]]["state"] == "removed"


# -- the pure parts -----------------------------------------------------------------------------


@pytest.mark.parametrize("reason", sorted(SKIP_REASONS))
def test_skipped_docs_are_valid_code_run_files(reason: str) -> None:
    assert code_run_of(coderun.skipped_doc(reason))["reason"] == reason


def test_create_argv_has_exactly_the_documented_flags() -> None:
    argv = throwaway.create_argv(REPO, SHA, "rr-aaaaaaaa", "human:alice", ["d1", "d2"])
    assert argv == [
        "create", "--throwaway", "--repo", REPO, "--ref", SHA, "--source", "auto",
        "--label", "owner=review-run", "--label", "run=rr-aaaaaaaa",
        "--actor", "human:alice", "--decision-id", "d1", "--decision-id", "d2", "--json",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "wt-AAAAAAAA",
        "wt-aaaaaaa",
        "../wt-aaaaaaaa",
        "wt-aaaaaaaa\n",
        "--force",
        "wt-aaaaaaaa/x",
    ],
)
def test_only_an_id_of_wtctls_grammar_is_ever_passed_to_remove(bad: str) -> None:
    assert throwaway.remove(bad, "human:alice", []) is False


def test_the_path_must_be_one_component_below_the_base() -> None:
    plain = throwaway._plain_path
    assert plain("/b/wt-aaaaaaaa", "wt-aaaaaaaa", "/b") == "/b/wt-aaaaaaaa"
    for path, base in [
        ("/b/../wt-aaaaaaaa", "/b/.."),
        ("/b//wt-aaaaaaaa", "/b/"),
        ("/b/x/wt-aaaaaaaa", "/b"),
        ("/b/wt-aaaaaaaa\n", "/b"),
        ("/b/wt-aaaaaaaa\x00", "/b"),
    ]:
        assert plain(path, "wt-aaaaaaaa", base) is None
