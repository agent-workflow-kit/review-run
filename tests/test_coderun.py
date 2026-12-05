"""The throwaway lifecycle of the code run (issue #32): creation, skip reasons, removal on every
path, leaks, reconcile and the flow's integration. The sandbox and runner are #33 and #34 (their
own tests: ``test_sandbox``, ``test_codeexec``); here tests inject runners to see the lifecycle
around them, and the default runner runs against the fake ``bwrap``."""

# ruff: noqa: E501, F811

from __future__ import annotations

import hashlib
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
from review_run.errors import ReviewRunError
from review_run.meta import code_run_of
from review_run.prompt import SKIP_REASONS, CodeRunInput
from review_run.runner import run_review
from tests.fake_scenarios import _err
from tests.run_helpers import REPO, World
from tests.test_outcome import poke
from tests.test_reconcile import cli, kinds, rec  # noqa: F401 (fixtures)

CONFIG = f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n"
SHA = "c" * 40


def ran_with_files(ctx: RunContext, output: str, exit_code: int = 0) -> CodeRunInput:
    """What a real runner leaves for a command that ran: both files and the matching result."""
    sha = hashlib.sha256(output.encode()).hexdigest()
    coderun.write_code_run_file(
        ctx.run_dir,
        {
            "status": "ok" if exit_code == 0 else "failed",
            "reason": None,
            "exit_code": exit_code,
            "signal": None,
            "timed_out": False,
            "truncated": False,
            "bytes": len(output),
            "duration_ms": 1,
            "sandbox": "off",
            "output_sha256": sha,
        },
    )
    return CodeRunInput.ran(output=output, exit_code=exit_code, duration_ms=1)


@pytest.fixture
def code_world(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """A world whose repo configures a code run and whose PATH holds a usable fake ``bwrap``
    (tests that need none remove ``world.fb.bin / "bwrap"`` or script ``usable: false``)."""
    world.fb.install_bwrap()
    monkeypatch.setenv("PATH", str(world.fb.bin))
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


def audit_records(world: World) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (world.root / "audit.jsonl").read_text().splitlines()]


def code_run_audit(world: World) -> dict[str, Any]:
    (record,) = [r for r in audit_records(world) if r["action"] == "code_run"]
    return record


def run_dir_file(world: World, run_id: str, name: str) -> Any:
    return json.loads((world.root / "runs" / run_id / name).read_text())


def seed_leaks(store: store_mod.Store, count: int, *, state: str = "failed") -> None:
    """``count`` terminal runs that still record a throwaway."""
    for i in range(count):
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
                "UPDATE runs SET state=?, phase=?, reason='runner_lost', exit_code=12, throwaway_id=? WHERE run_id=?",
                (
                    state,
                    "code_run" if state == "running" else None,
                    f"wt-aaaaaaa{'abcde'[i % 5]}",
                    run_id,
                ),
            )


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
    assert code_run_of(doc)["status"] == "ok" and doc["sandbox"] == "required"  # the fake bwrap ran


def test_the_phase_and_the_audit_record_of_the_code_run(code_world: World) -> None:
    world = code_world
    run = world.run()
    assert any(
        r["event"] == "phase_change" and r.get("phase") == "code_run" for r in log_lines(world)
    )
    audit = [json.loads(x) for x in (world.root / "audit.jsonl").read_text().splitlines()]
    (code,) = [r for r in audit if r["action"] == "code_run"]
    assert code["target"]["run_id"] == run.run_id
    assert code["inputs"]["throwaway_id"] is not None and code["inputs"]["sandbox"] == "required"
    assert code["result"] == {"status": "ok", "reason": None}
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


def test_a_runner_that_raises_still_gets_its_throwaway_removed(
    code_world: World, linux_probe: None
) -> None:
    world = code_world

    def runner(ctx: RunContext) -> CodeRunInput:
        raise RuntimeError("boom")

    run = world.run(code_runner=runner)
    assert (run.state, run.reason, run.exit_code) == ("failed", "internal", 12)
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None
    audit = code_run_audit(world)  # R11: the attempt is recorded, with a closed reason only
    assert audit["inputs"]["throwaway_id"] == record["id"]
    assert audit["result"] == {"status": "failed", "reason": "internal"}
    assert "boom" not in json.dumps(audit)


def test_a_signal_during_the_runner_removes_the_throwaway_and_cancels(
    code_world: World, linux_probe: None
) -> None:
    world = code_world

    def runner(ctx: RunContext) -> CodeRunInput:
        raise signals.SignalExit(143, signal.SIGTERM)

    run = world.run(code_runner=runner)
    assert (run.state, run.reason, run.exit_code) == ("failed", "canceled", 143)
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None
    audit = code_run_audit(world)  # R11
    assert audit["inputs"]["throwaway_id"] == record["id"]
    assert audit["result"] == {"status": "failed", "reason": "canceled"}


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
    assert wt_calls(world, "list") == []  # R3: a code that leaves nothing needs no lookup
    assert run.throwaway_id is None  # the marker is cleared: nothing was created


def test_a_missing_wtctl_at_create_time_is_wtctl_missing(code_world: World) -> None:
    world = code_world
    world.router.missing.add("wtctl")  # absent from the first preflight call on (R6)
    plan = world.plan()  # preflight does not fail for it: the step is skipped instead
    run = run_review(plan, world.root, world.options())
    assert run.state == "escalated"
    doc = run_dir_file(world, run.run_id, "code-run.json")
    assert (doc["status"], doc["reason"]) == ("skipped", "wtctl_missing")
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
    assert code_run_audit(world)["inputs"]["throwaway_id"] == doc["record"]["id"]  # R9


@pytest.mark.parametrize("failure", ["signal", "store_error"])
def test_a_failure_storing_the_id_of_an_unusable_record_still_removes_it(
    code_world: World, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Round 2: the ``CreateSkip`` handler's own store call is inside the removal path."""
    world = code_world
    doc = make_real_record(world, "rr-aaaaaaaa", "owner=review-run", "run=rr-aaaaaaaa")
    doc["record"]["ref"] = "d" * 40  # fails the verification: a skip that carries the id
    world.fb.script("wtctl", "create", {"json": doc, "exit": 0, "schema": None})
    real = store_mod.Store.set_throwaway

    def failing(self: Any, run_id: str, value: Any, **kw: Any) -> bool:
        if value == doc["record"]["id"]:
            if failure == "signal":
                raise signals.SignalExit(143, signal.SIGTERM)
            raise OSError("disk full")
        return real(self, run_id, value, **kw)

    monkeypatch.setattr(store_mod.Store, "set_throwaway", failing)
    with monkeypatch.context() as mp:
        mp.setattr(store_mod, "generate_run_id", lambda: "rr-aaaaaaaa")
        run = world.run()
    reason = "canceled" if failure == "signal" else "internal"
    assert (run.state, run.reason) == ("failed", reason)
    assert records(world)[doc["record"]["id"]]["state"] == "removed"
    assert code_run_audit(world)["result"] == {"status": "failed", "reason": reason}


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
        assert store.leaked_throwaways(10) == [(run.run_id, "wt-aaaaaaaa")]  # escalated: no runner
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
    assert leak["state"] == "partial"  # the fake leaves it as wtctl does (R8)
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


def test_reconcile_never_removes_by_label_a_record_without_the_runs_labels(
    code_world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    stranger = make_real_record(world, "rr-bbbbbbbb", "owner=review-run", "run=rr-bbbbbbbb")[
        "record"
    ]
    poke(run_id, throwaway_id=throwaway.PENDING)  # only the label lookup is left to decide
    rec(cli)
    assert records(world)[stranger["id"]]["state"] == "active"
    removes = [c.argv[1] for c in wt_calls(world, "remove")]
    assert stranger["id"] not in removes


def test_reconcile_removes_the_stored_id_even_when_the_list_is_empty(
    code_world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    """R4: the stored id came from our own verified create: an empty or incomplete list cannot
    clear the row while that record lives."""
    world = code_world
    run_id = leaked_run(world)
    (leak,) = records(world).values()
    world.fb.script(
        "wtctl", "list", {"json": {"records": [], "foreign": []}, "exit": 0, "schema": None}
    )
    doc = rec(cli)
    assert (run_id, "throwaway_removed") in kinds(doc)
    assert [c.argv[1] for c in wt_calls(world, "remove") if c.argv[1] == leak["id"]]
    assert records(world)[leak["id"]]["state"] == "removed"


def test_reconcile_treats_more_than_the_listed_maximum_as_not_gone(code_world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world = code_world
    run_id = leaked_run(world)
    (leak,) = records(world).values()
    poke(run_id, throwaway_id=throwaway.PENDING)
    many = []
    for i in range(throwaway.MAX_LISTED + 1):
        item = dict(leak, id=f"wt-{'abcdefgh'[i % 8]}{'abcdefgh'[i // 8]}aaaaaa")
        item["labels"] = ["owner=review-run", f"run={run_id}"]
        many.append(item)
    world.fb.script(
        "wtctl", "list", {"json": {"records": many, "foreign": []}, "exit": 0, "schema": None}
    )
    doc = rec(cli)
    assert (run_id, "throwaway_leaked") in kinds(doc)
    with world.store() as store:
        assert store.get_run(run_id).throwaway_id == throwaway.PENDING  # type: ignore[union-attr]
    assert len(wt_calls(world, "remove")) <= 2 + throwaway.MAX_LISTED  # never acts on more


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


# -- round 1 ------------------------------------------------------------------------------------


def test_a_signal_in_the_id_store_after_create_still_removes_the_throwaway(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: the stores around ``create`` sit inside the removal's ``try``."""
    world = code_world
    real = store_mod.Store.set_throwaway

    def interrupted(self: Any, run_id: str, value: Any, **kw: Any) -> bool:
        if isinstance(value, str) and throwaway.ID_RE.match(value):
            raise signals.SignalExit(143, signal.SIGTERM)  # arrives while the id is stored
        return real(self, run_id, value, **kw)

    monkeypatch.setattr(store_mod.Store, "set_throwaway", interrupted)
    run = world.run()
    assert (run.state, run.reason) == ("failed", "canceled")
    (record,) = records(world).values()
    assert record["state"] == "removed" and not os.path.exists(record["path"])
    assert run.throwaway_id in (None, throwaway.PENDING)
    assert code_run_audit(world)["result"] == {"status": "failed", "reason": "canceled"}


def test_a_signal_while_the_marker_is_stored_looks_by_label(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = code_world
    real = store_mod.Store.set_throwaway

    def interrupted(self: Any, run_id: str, value: Any, **kw: Any) -> bool:
        if value == throwaway.PENDING:
            raise signals.SignalExit(143, signal.SIGTERM)
        return real(self, run_id, value, **kw)

    monkeypatch.setattr(store_mod.Store, "set_throwaway", interrupted)
    run = world.run()
    assert (run.state, run.reason) == ("failed", "canceled")
    assert wt_calls(world, "create") == [] and wt_calls(world, "list")


def test_an_escalated_run_with_a_recorded_throwaway_is_counted_and_retried(
    code_world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    """R2: an escalated run has no live runner; its leak is the normal outcome of a failed removal."""
    world = code_world
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")  # ``cli`` set another outcome
    world.fb.use("wtctl", "remove_partial")
    run = world.run()
    assert run.state == "escalated" and run.throwaway_id is not None
    with world.store() as store:
        assert store.leaked_throwaway_count() == 1
        assert store.leaked_throwaways(10) == [(run.run_id, run.throwaway_id)]
    world.fb.script("wtctl", "remove")
    doc = rec(cli)
    assert (run.run_id, "throwaway_removed") in kinds(doc)
    with world.store() as store:
        assert store.get_run(run.run_id).throwaway_id is None  # type: ignore[union-attr]
        assert store.leaked_throwaway_count() == 0


def test_a_running_run_is_not_a_leak(code_world: World) -> None:
    world = code_world
    with world.store() as store:
        seed_leaks(store, 1, state="running")
        assert store.leaked_throwaway_count() == 0 and store.leaked_throwaways(10) == []


def test_escalated_leaks_count_toward_the_cap(code_world: World) -> None:
    world = code_world
    with world.store() as store:
        seed_leaks(store, 5, state="escalated")
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_leaks"


@pytest.mark.parametrize(
    ("step", "listed"),
    [
        (_err(12, "create_failed", "boom"), True),
        (_err(1, "internal", "boom"), True),
        (_err(2, "usage", "bad"), False),
        (_err(12, "fetch_failed", "x"), False),
        (_err(12, "auth_required", "x"), False),
    ],
)
def test_only_codes_known_to_leave_nothing_skip_the_label_lookup(
    code_world: World, step: dict[str, Any], listed: bool
) -> None:
    """R3."""
    world = code_world
    world.fb.script("wtctl", "create", step)
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert bool(wt_calls(world, "list")) is listed
    assert run.throwaway_id is None


def test_a_create_that_failed_but_left_a_partial_record_has_it_removed(code_world: World) -> None:
    world = code_world
    world.fb.use("wtctl", "create_failed_partial")
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    (record,) = records(world).values()
    assert record["state"] == "removed"  # found by its labels, removed by id
    assert [c.argv[1] for c in wt_calls(world, "remove")] == [record["id"]]
    assert run.throwaway_id is None


def test_a_partial_record_that_cannot_be_removed_is_recorded_as_a_leak(code_world: World) -> None:
    world = code_world
    world.fb.use("wtctl", "create_failed_partial")
    world.fb.use("wtctl", "remove_partial")
    run = world.run()
    (record,) = records(world).values()
    assert run.throwaway_id == record["id"] and "throwaway_leaked" in run.warnings


def test_a_not_configured_run_writes_its_code_run_file(world: World) -> None:
    """R5: ``code-run.json`` is written in every case."""
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    run = world.run()
    doc = run_dir_file(world, run.run_id, "code-run.json")
    assert doc["status"] == "not_configured" and doc["reason"] is None
    assert code_run_of(doc)["status"] == "not_configured"
    assert world.fb.calls("wtctl") == []


def test_a_missing_wtctl_does_not_fail_the_run(code_world: World) -> None:
    """R6: the whole run, with wtctl absent from the start, goes on and says so."""
    world = code_world
    world.router.missing.add("wtctl")
    run = world.run()
    assert run.state == "escalated"
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "wtctl_missing"


@pytest.mark.parametrize(
    "reason", ["sandbox_unsupported", "sandbox_failed", "ro_bind_refused", "sandbox_unavailable"]
)
def test_a_runner_skip_reaches_the_file_the_audit_record_and_the_prompt(
    code_world: World, reason: str
) -> None:
    """R8: every runner-side skip reason, and the audit hash of the argv."""
    world = code_world
    seen: dict[str, str] = {}

    def probe(argv: Any) -> None:
        if argv[1:2] == ["launch"]:
            base = Path(argv[argv.index("--prompt-file") + 1]).parent
            seen["prompt"] = (base / "prompt.md").read_text()

    world.router.on_run = probe
    run = world.run(code_runner=lambda ctx: CodeRunInput.skipped(reason))
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == reason
    audit = code_run_audit(world)
    assert audit["result"] == {"status": "skipped", "reason": reason}
    assert audit["inputs"]["argv_sha256"] == hashlib.sha256(b'["make","test"]').hexdigest()
    assert f"No test output exists: the code run was skipped ({reason})." in seen["prompt"]


def test_the_argv_hash_is_over_the_compact_json_of_the_command() -> None:
    assert coderun.argv_sha256(["make", "test"]) == hashlib.sha256(b'["make","test"]').hexdigest()
    assert (
        coderun.argv_sha256(["a b", "\u00e9"]) == hashlib.sha256(b'["a b","\\u00e9"]').hexdigest()
    )


def test_removing_an_unknown_record_is_gone(code_world: World) -> None:
    """R8: exit 10 means there is nothing left to leak."""
    assert throwaway.remove("wt-aaaaaaaa", "human:alice", []) is True


def test_a_failing_label_lookup_keeps_the_marker_and_records_a_leak(code_world: World) -> None:
    world = code_world
    world.fb.script("wtctl", "create", {"stdout_raw": "not json", "schema": None})
    world.fb.script("wtctl", "list", _err(12, "internal", "no"))
    run = world.run()
    assert run.state == "escalated"
    assert run.throwaway_id == throwaway.PENDING and "throwaway_leaked" in run.warnings
    with world.store() as store:
        assert store.leaked_throwaway_count() == 1  # an escalated run's marker is a leak (R2)
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"


def test_a_create_that_hits_the_gateway_timeout_looks_by_label(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = code_world
    monkeypatch.setattr(throwaway, "CREATE_TIMEOUT", 1.0)
    world.fb.use("wtctl", "hang", command="create")
    run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert wt_calls(world, "list") and run.throwaway_id is None


def test_a_busy_removal_that_stays_busy_is_a_leak_after_one_retry(code_world: World) -> None:
    world = code_world
    world.fb.use("wtctl", "remove_busy_always")
    run = world.run()
    assert len(wt_calls(world, "remove")) == 2 and throwaway.RETRY_WAIT in world.sleeps
    assert run.throwaway_id is not None and "throwaway_leaked" in run.warnings


def test_an_unlinked_record_stays_a_counted_leak_retried_by_every_reconcile(
    code_world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    """R14: wtctl cannot remove it; only wtctl's own reconcile or forget (the operator) clears it."""
    world = code_world
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    world.fb.use("wtctl", "remove_unlinked")
    run = world.run()
    assert len(wt_calls(world, "remove")) == 1  # not retried inside the run
    assert run.throwaway_id is not None and "throwaway_leaked" in run.warnings
    for expected in (1, 2):
        before = len(wt_calls(world, "remove"))
        doc = rec(cli)
        assert (run.run_id, "throwaway_leaked") in kinds(doc), expected
        assert len(wt_calls(world, "remove")) > before  # retried again
        with world.store() as store:
            assert store.leaked_throwaway_count() == 1  # still recorded and counted


def test_an_anchor_that_is_not_a_sha_never_reaches_wtctl(code_world: World) -> None:
    """R10."""
    for bad in ("", "main", "C" * 40, "c" * 39, "--force"):
        with pytest.raises(throwaway.CreateSkip) as info:
            throwaway.create(REPO, bad, "rr-aaaaaaaa", "human:alice", [])
        assert info.value.reason == "throwaway_failed" and not info.value.orphan_possible
    assert code_world.fb.calls("wtctl") == []


def test_the_removal_fits_the_documented_kill_grace() -> None:
    """R12: SIGKILL after 5 s, then the removal, within jobsctl's kill_grace of 120 s plus 5 s: one
    removal (two attempts and the wait) and one label lookup."""
    removal = 2 * throwaway.REMOVE_TIMEOUT + throwaway.RETRY_WAIT
    assert 5 + throwaway.LIST_TIMEOUT + removal <= 120 + 5


def test_a_path_below_a_symlinked_ancestor_is_refused(code_world: World, tmp_path: Path) -> None:
    """R13: ``realpath(path)`` must equal the path."""
    world = code_world
    doc = make_real_record(world, "rr-aaaaaaaa", "owner=review-run", "run=rr-aaaaaaaa")
    record = doc["record"]
    link = tmp_path / "link"
    link.symlink_to(Path(record["base_dir"]))
    record["base_dir"] = str(link)
    record["path"] = f"{link}/{record['id']}"
    world.fb.script("wtctl", "create", {"json": doc, "exit": 0, "schema": None})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(store_mod, "generate_run_id", lambda: "rr-aaaaaaaa")
        run = world.run()
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert [c.argv[1] for c in wt_calls(world, "remove")] == [record["id"]]


def test_the_path_must_also_equal_base_dir_slash_id() -> None:
    plain = throwaway._plain_path
    assert plain("/b/wt-bbbbbbbb", "wt-aaaaaaaa", "/b") is None


# -- the sandbox decision (issue #33) -----------------------------------------------------------


def with_sandbox(world: World, mode: str) -> None:
    world.config_text = (
        f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n      sandbox: {mode}\n"
    )


def capture(seen: list[RunContext]) -> Any:
    def runner(ctx: RunContext) -> CodeRunInput:
        seen.append(ctx)
        return CodeRunInput.skipped("sandbox_failed")

    return runner


def test_the_runner_gets_a_profile_the_fake_grammar_accepts(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fakebin import _bwrap

    world = code_world
    monkeypatch.setenv("CANARY_SECRET_VALUE", "canary-1234567890")
    seen: list[RunContext] = []
    parsed: list[_bwrap.Parsed] = []

    def runner(ctx: RunContext) -> CodeRunInput:
        seen.append(ctx)
        assert ctx.sandbox is not None and ctx.sandbox.argv is not None
        parsed.append(_bwrap.parse(ctx.sandbox.argv[1:], check_fds=True))
        return CodeRunInput.skipped("sandbox_failed")

    world.run(code_runner=runner)
    (ctx,) = seen
    assert ctx.sandbox is not None and ctx.sandbox.decision.sandboxed
    assert parsed[0].command == ["make", "test"]
    assert parsed[0].args_of("--bind") == [(ctx.throwaway.path, ctx.throwaway.path)]
    assert "canary-1234567890" not in "".join(ctx.sandbox.env.values())
    assert "canary-1234567890" not in "".join(ctx.sandbox.argv or [])
    # the trial run of the probe is the system part of the same profile
    assert [c.argv[-2:] for c in world.fb.calls("bwrap")] == [["--help"], ["--", "true"]]


def test_a_usable_sandbox_runs_the_command_through_the_default_runner(code_world: World) -> None:
    world = code_world
    run = world.run()
    doc = run_dir_file(world, run.run_id, "code-run.json")
    assert (doc["status"], doc["reason"], doc["exit_code"]) == ("ok", None, 0)
    call = world.fb.calls("bwrap")[-1]  # after the probe's three calls
    assert call.argv[-2:] == ["make", "test"] and "--json-status-fd" in call.argv
    assert (world.root / "runs" / run.run_id / "code-run.txt").exists()


def test_an_unusable_sandbox_skips_and_never_calls_the_runner(code_world: World) -> None:
    world = code_world
    world.fb.configure("bwrap", usable=False)
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert seen == []
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_unavailable"
    (record,) = records(world).values()
    assert record["state"] == "removed" and run.throwaway_id is None
    assert code_run_audit(world)["result"] == {"status": "skipped", "reason": "sandbox_unavailable"}


def test_a_missing_bwrap_skips_as_unavailable(code_world: World) -> None:
    world = code_world
    os.unlink(world.fb.bin / "bwrap")
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert (
        seen == []
        and run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_unavailable"
    )


def test_a_platform_that_is_not_linux_skips_as_unsupported_unless_lowered(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run import sandbox

    world = code_world
    real = sandbox.probe
    monkeypatch.setattr(sandbox, "probe", lambda **kw: real("freebsd14", **kw))
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert (
        seen == []
        and run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_unsupported"
    )
    assert world.fb.calls("bwrap") == []
    for mode in ("preferred", "off"):
        with_sandbox(world, mode)
        run = world.run(code_runner=capture(seen))
        assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_failed"
    assert [c.sandbox is not None and c.sandbox.argv is None for c in seen] == [True, True]


@pytest.mark.parametrize("mode", ["preferred", "required"])
@pytest.mark.parametrize(
    ("state", "reason"),
    [("unsupported", "sandbox_unsupported"), ("unavailable", "sandbox_unavailable")],
)
def test_a_missing_filter_skips_with_a_plain_warning_and_never_runs_unsandboxed(
    code_world: World, monkeypatch: pytest.MonkeyPatch, mode: str, state: str, reason: str
) -> None:
    from review_run import sandbox

    world = code_world
    with_sandbox(world, mode)
    found = sandbox.Probe(state, "/usr/bin/bwrap", "0.10.0", filter_missing=True)
    monkeypatch.setattr(sandbox, "probe", lambda **kw: found)
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert seen == []
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == reason
    assert "sandbox_lowered" not in run.warnings
    lines = [r for r in log_lines(world) if r.get("code") == reason]
    assert len(lines) == 1
    message = str(lines[0].get("message", ""))
    assert "seccomp filter" in message and "not running unsandboxed" in message


def test_required_on_macos_skips_with_sandbox_unsupported_and_never_runs(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run import sandbox

    world = code_world
    with_sandbox(world, "required")
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "darwin"}))
    found = sandbox.Probe("ok", "/usr/bin/sandbox-exec", mechanism="seatbelt")
    monkeypatch.setattr(sandbox, "probe", lambda **kw: found)
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert seen == []
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "sandbox_unsupported"
    assert "sandbox_lowered" not in run.warnings
    assert wt_calls(world, "create") == [] and wt_calls(world, "remove") == []  # no throwaway made


def test_preferred_on_macos_with_a_failed_probe_lowers_and_names_sandbox_exec(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run import sandbox

    world = code_world
    with_sandbox(world, "preferred")
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "darwin"}))
    found = sandbox.Probe("unavailable", "/usr/bin/sandbox-exec", mechanism="seatbelt")
    monkeypatch.setattr(sandbox, "probe", lambda **kw: found)
    seen: list[RunContext] = []

    def runner(ctx: RunContext) -> CodeRunInput:
        seen.append(ctx)
        return ran_with_files(ctx, "ok")

    run = world.run(code_runner=runner)
    assert seen[0].sandbox is not None and seen[0].sandbox.decision.lowered
    assert "sandbox_lowered" in run.warnings
    lines = [r for r in log_lines(world) if r.get("code") == "sandbox_lowered"]
    assert lines and "sandbox-exec" in str(lines[0].get("message", ""))


def test_the_probe_looks_for_bwrap_in_the_environment_given_to_the_step(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run import runner, sandbox
    from review_run.coderun import StepDeps

    world = code_world
    given = {"PATH": "/only/here"}
    seen_env: list[Any] = []

    def recording(platform: str | None = None, host_env: Any = None) -> sandbox.Probe:
        seen_env.append(host_env)
        return sandbox.Probe("unavailable")

    def deps_with_env(*args: Any, **kw: Any) -> StepDeps:
        return StepDeps(*args, **kw, host_env=given)

    monkeypatch.setattr(sandbox, "probe", recording)
    monkeypatch.setattr(runner, "StepDeps", deps_with_env)
    world.run(code_runner=capture([]))
    assert seen_env == [given]


def test_preferred_without_a_sandbox_runs_unsandboxed_with_the_warning_only_when_it_ran(
    code_world: World,
) -> None:
    world = code_world
    with_sandbox(world, "preferred")
    world.fb.configure("bwrap", usable=False)
    seen: list[RunContext] = []

    def runner(ctx: RunContext) -> CodeRunInput:
        seen.append(ctx)
        return ran_with_files(ctx, "ok")

    run = world.run(code_runner=runner)
    assert seen[0].sandbox is not None
    assert seen[0].sandbox.decision.lowered and seen[0].sandbox.argv is None
    assert "sandbox_lowered" in run.warnings
    assert any(r.get("code") == "sandbox_lowered" for r in log_lines(world))


def test_preferred_that_skips_for_another_reason_carries_no_lowered_warning(
    code_world: World,
) -> None:
    world = code_world
    with_sandbox(world, "preferred")
    world.fb.configure("bwrap", usable=False)
    run = world.run(code_runner=lambda ctx: CodeRunInput.skipped("throwaway_failed"))
    assert "sandbox_lowered" not in run.warnings


def test_the_lowered_warning_is_recorded_when_the_command_starts_even_if_the_step_then_fails(
    code_world: World,
) -> None:
    world = code_world
    with_sandbox(world, "preferred")
    world.fb.configure("bwrap", usable=False)

    def runner(ctx: RunContext) -> CodeRunInput:
        ctx.started()
        ctx.started()  # once only
        raise ReviewRunError("internal", "boom")

    run = world.run(code_runner=runner)
    assert run.warnings.count("sandbox_lowered") == 1
    assert sum(r.get("code") == "sandbox_lowered" for r in log_lines(world)) == 1


def test_off_never_probes_and_a_usable_preferred_is_sandboxed(code_world: World) -> None:
    world = code_world
    with_sandbox(world, "off")
    seen: list[RunContext] = []
    world.run(code_runner=capture(seen))
    assert world.fb.calls("bwrap") == []
    assert seen[0].sandbox is not None and not seen[0].sandbox.decision.sandboxed
    with_sandbox(world, "preferred")
    seen.clear()
    run = world.run(code_runner=capture(seen))
    assert seen[0].sandbox is not None and seen[0].sandbox.decision.sandboxed
    assert "sandbox_lowered" not in run.warnings


def test_a_refused_ro_bind_skips_and_the_throwaway_is_removed(
    code_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_run import sandbox

    world = code_world

    def refuse(entries: Any, env: Any = None, workdir: Any = None) -> Any:
        raise sandbox.RoBindRefused("refused location")

    monkeypatch.setattr(sandbox, "open_ro_binds", refuse)
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert seen == []
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "ro_bind_refused"
    (record,) = records(world).values()
    assert record["state"] == "removed"
    assert code_run_audit(world)["result"] == {"status": "skipped", "reason": "ro_bind_refused"}


def _is_closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return True
    return False


def test_descriptors_are_closed_after_the_runner_even_when_it_raises(
    code_world: World, linux_probe: None
) -> None:
    world = code_world
    holder: list[tuple[int, ...]] = []

    def runner(ctx: RunContext) -> CodeRunInput:
        assert ctx.sandbox is not None
        holder.append(ctx.sandbox.pass_fds)
        raise RuntimeError("boom")

    run = world.run(code_runner=runner)
    assert run.reason == "internal"
    assert holder[0] and all(_is_closed(fd) for fd in holder[0])


@pytest.mark.parametrize("mode", ["preferred", "required"])
def test_a_failure_making_the_synthetic_etc_files_skips_and_never_runs_the_command(
    code_world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from review_run import sandbox

    world = code_world
    with_sandbox(world, mode)

    def broken() -> sandbox.OpenedBinds:
        raise OSError(24, "too many open files")

    monkeypatch.setattr(sandbox, "open_synthetic_etc", broken)
    seen: list[RunContext] = []
    run = world.run(code_runner=capture(seen))
    assert seen == []
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == "throwaway_failed"
    assert "sandbox_lowered" not in run.warnings
