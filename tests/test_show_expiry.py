"""``escalation_ttl`` in a refreshing ``show`` (issue #134).

``show`` (not ``--no-refresh``) judges an ``escalated`` run exactly as ``reconcile`` does: the same
rules (age strictly above the TTL, a live agent skipped, a newer finished run finalized instead),
the same closed outcome (``failed``, ``expired``, exit 12), one terminal transaction, then one
teardown, then one ``post-run`` delivery. Every case runs the real pipeline over the fake siblings,
the real store, audit, outbox and hooks (``DoneWorld``); the process under test is ``refresh_run``
as ``show`` calls it. Read-only entry points (``show --no-refresh``, ``list``, ``list
--read-only``) never expire.
"""

# ruff: noqa: E501

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_run import procid
from review_run.ending import Ender
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.recovery import RecoverOptions, recover_run
from review_run.store import Run, Store, default_state_root, lease_name
from review_run.waiting import refresh_for_show
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    audit_with_event,
    escalated_run,
    events_of,
    hook_lines,
    leave_lease_of_dead_holder,
    poke,
)
from tests.run_helpers import World
from tests.test_reconcile import old, sleeper

OLD = 30  # days: older than the default ttl of 7d


def stored(world: World, run_id: str) -> Run:
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None
    return row


def show(world: World, done: DoneWorld, run_id: str) -> None:
    """What ``show`` (refreshing) does to the stored run, as the CLI calls it."""
    refresh_for_show(world.root, run_id, config_path=done.config_path)


def aged(world: World, config: str | None = None) -> tuple[DoneWorld, str]:
    if config is not None:
        world.config_text = f"skill: review-run:review-pr\n{config}"
    done = DoneWorld(world)
    run_id, _ = escalated_run(world, done)
    poke(world.root, run_id, escalated_at=old(OLD))
    return done, run_id


def teardowns(world: World) -> int:
    return len(world.fb.calls("agent-spawn", "teardown"))


def reconcile_pass(world: World, done: DoneWorld) -> Any:
    return reconcile(world.root, ReconcileOptions(config_path=done.config_path, shell=PY_SHELL))


def assert_expired_once(world: World, done: DoneWorld, run_id: str) -> None:
    row = stored(world, run_id)
    assert (row.state, row.reason, row.exit_code, row.teardown) == ("failed", "expired", 12, "done")
    event_id = f"{run_id}-post-run-1"
    post = [e for e in events_of(world.root, run_id) if e["hook"] == "post-run"]
    assert [(e["event_id"], e["delivered"], e["audit_pending"]) for e in post] == [(event_id, 1, 0)]
    assert hook_lines(done.out) == [event_id]  # one delivery
    assert [r["action"] for r in audit_with_event(world.root, event_id)] == ["finalize"]
    assert teardowns(world) == 1
    assert world.fb.state()["agents"][row.agent_id]["status"] == "torn_down"


# -- the rules ---------------------------------------------------------------------------------------


def test_a_refreshing_show_expires_an_old_escalated_run_once(world: World) -> None:
    done, run_id = aged(world)
    show(world, done, run_id)
    assert_expired_once(world, done, run_id)
    audit = audit_with_event(world.root, f"{run_id}-post-run-1")
    assert audit[0]["inputs"]["cause"] == "expired" and audit[0]["inputs"]["finalized_by"] == "show"
    show(world, done, run_id)  # idempotent
    assert reconcile_pass(world, done).changes == []
    assert_expired_once(world, done, run_id)


def test_show_then_reconcile_and_reconcile_then_show_end_the_run_once(world: World) -> None:
    done, run_id = aged(world)
    assert [c.kind for c in reconcile_pass(world, done).changes] == ["expired"]
    show(world, done, run_id)
    assert_expired_once(world, done, run_id)


def test_a_young_escalated_run_is_left_alone(world: World) -> None:
    done, run_id = aged(world)
    poke(world.root, run_id, escalated_at=old(1))
    before = stored(world, run_id)
    show(world, done, run_id)
    assert stored(world, run_id) == before
    assert teardowns(world) == 0 and hook_lines(done.out) == []


def test_a_null_ttl_never_expires_in_show(world: World) -> None:
    done, run_id = aged(world, "escalation_ttl: null\n")
    show(world, done, run_id)
    assert stored(world, run_id).state == "escalated" and teardowns(world) == 0


def test_a_zero_ttl_expires_in_show_at_the_first_look(world: World) -> None:
    done, run_id = aged(world, 'escalation_ttl: "0"\n')
    show(world, done, run_id)
    assert stored(world, run_id).reason == "expired"


def test_a_live_agent_is_never_expired_by_show(world: World) -> None:
    done, run_id = aged(world)
    agent = stored(world, run_id).agent_id or ""
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", never_ends=True)
    assert world.fb.run("agent-spawn", "resume", agent, "--json").returncode == 0  # a human answers
    show(world, done, run_id)
    assert stored(world, run_id).state == "escalated"
    assert world.fb.calls("agent-spawn", "stop") == [] and teardowns(world) == 0
    assert hook_lines(done.out) == []


def test_a_newer_finished_run_is_finalized_by_show_not_expired(world: World) -> None:
    done, run_id = aged(world)
    agent = stored(world, run_id).agent_id or ""
    resumed = world.fb.run("agent-spawn", "resume", agent, "--wait", "--json")
    assert resumed.returncode == 0, resumed.stderr  # the resumed run finished ``done``
    show(world, done, run_id)
    row = stored(world, run_id)
    assert (row.state, row.reason, row.exit_code) == ("done", None, 0)


def test_a_missing_agent_spawn_leaves_the_run_unchanged(world: World) -> None:
    done, run_id = aged(world)
    world.router.missing.add("agent-spawn")
    before = stored(world, run_id)
    errors: list[Any] = []
    refresh_for_show(
        world.root, run_id, config_path=done.config_path, on_refresh_error=errors.append
    )
    assert [e.code for e in errors] == ["failed"]
    assert stored(world, run_id) == before


def test_a_config_that_does_not_load_means_no_expiry_in_show(world: World, tmp_path: Path) -> None:
    _, run_id = aged(world)
    refresh_for_show(world.root, run_id, config_path=tmp_path / "missing.yaml")
    assert stored(world, run_id).state == "escalated"


def test_a_lease_held_by_a_live_process_makes_show_skip_and_reconcile_finish(
    world: World,
) -> None:
    done, run_id = aged(world)
    proc, ident = sleeper()
    try:
        with Store.open(world.root) as store:
            lease = store.acquire_lease(lease_name(run_id), holder=ident)
            assert lease is not None
            show(world, done, run_id)
            assert store.get_run(run_id).state == "escalated"  # type: ignore[union-attr]
            assert teardowns(world) == 0
            store.release_lease(lease)
    finally:
        proc.kill()
        proc.wait()
    show(world, done, run_id)
    assert_expired_once(world, done, run_id)
    assert procid.identity_of(proc.pid) is None


# -- read-only entry points never expire --------------------------------------------------------------


def cli_root(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the CLI's default state root at the world's, so ``run_cli`` sees its runs."""
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    world.root = default_state_root()


def test_no_refresh_list_and_read_only_list_never_expire(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.helpers import run_cli

    cli_root(world, monkeypatch)
    done, run_id = aged(world)
    cfg = str(done.config_path)
    calls_before = list(world.router.calls)
    shown = run_cli(capsys, "--config", cfg, "--json", "show", "--no-refresh", run_id)
    assert shown.code == 0 and shown.envelope()["state"] == "escalated"
    draft = run_cli(capsys, "--config", cfg, "--json", "show", "--no-refresh", "--draft", run_id)
    assert draft.code == 10 and draft.envelope()["error"]["code"] == "not_found"  # no draft yet
    for flags in ((), ("--read-only",)):
        listed = run_cli(capsys, "--config", cfg, "--json", "list", *flags)
        assert listed.code == 0
        assert [r["state"] for r in listed.envelope()["runs"]] == ["escalated"]
    assert stored(world, run_id).state == "escalated"
    assert world.router.calls == calls_before  # not one sibling call
    assert teardowns(world) == 0 and hook_lines(done.out) == []


def test_the_refreshing_show_command_prints_the_expired_run_and_delivers_once(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.helpers import run_cli

    cli_root(world, monkeypatch)
    done, run_id = aged(world)
    res = run_cli(capsys, "--config", str(done.config_path), "--json", "show", run_id)
    assert res.code == 0, res.err  # show exits 0 whenever it printed; the outcome is in the object
    doc = res.envelope()
    assert (doc["state"], doc["reason"], doc["exit_code"]) == ("failed", "expired", 12)
    assert_expired_once(world, done, run_id)  # one post-run delivery, one teardown


# -- the age boundary and the lease re-read ---------------------------------------------------------

TTL = dt.timedelta(days=7)
SINCE = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)


def judge_at(world: World, done: DoneWorld, run_id: str, now: dt.datetime) -> None:
    """The refreshing pass of ``show`` with an injected clock and the ttl of 7 days."""
    opts = RecoverOptions(
        by="show",
        config_path=done.config_path,
        ttl=TTL,
        now=lambda: now,
        judge_escalated=True,
        shell=PY_SHELL,
    )
    recover_run(world.root, run_id, opts, escalated=True)


def test_the_age_boundary_is_strict_equal_to_the_ttl_is_not_expired(world: World) -> None:
    done, run_id = aged(world)
    poke(world.root, run_id, escalated_at=SINCE.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    judge_at(world, done, run_id, SINCE + TTL)  # age == ttl
    assert stored(world, run_id).state == "escalated" and teardowns(world) == 0
    judge_at(world, done, run_id, SINCE + TTL + dt.timedelta(seconds=1))  # age == ttl + 1 s
    assert_expired_once(world, done, run_id)


def test_the_lease_holder_reads_the_agent_again_before_the_terminal_transaction(
    world: World,
) -> None:
    done, run_id = aged(world)
    agent = stored(world, run_id).agent_id or ""
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", never_ends=True)
    plain = world.router.run
    fired: list[bool] = []
    unheld: list[bool] = []  # a ``show`` made without the lease: the first decision

    def run(argv: Any, **kw: Any) -> Any:
        is_show = str(argv[0]).endswith("agent-spawn") and list(argv[1:2]) == ["show"]
        if is_show and not fired:
            with Store.open(world.root) as store:
                held = store.lease_info(lease_name(run_id)) is not None
            if not held:
                unheld.append(True)
            elif unheld:  # the next look under the lease: a human answers just now
                assert world.fb.run("agent-spawn", "resume", agent, "--json").returncode == 0
                fired.append(True)
        return plain(argv, **kw)

    world.router.run = run  # type: ignore[method-assign]
    show(world, done, run_id)
    assert fired == [True]  # the lease path was reached and the agent changed under it
    assert stored(world, run_id).state == "escalated"
    assert teardowns(world) == 0 and world.fb.calls("agent-spawn", "stop") == []
    assert hook_lines(done.out) == []


# -- crash points ---------------------------------------------------------------------------------------


def _before(owner: Any, name: str, mp: pytest.MonkeyPatch) -> None:
    def wrapped(*args: Any, **kw: Any) -> Any:
        raise Crash

    mp.setattr(owner, name, wrapped)


POINTS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "before-the-terminal-transaction": lambda mp: _before(Store, "end_run", mp),
    "after-the-transaction-before-delivery": lambda mp: _before(Ender, "deliver", mp),
    "after-delivery-before-teardown": lambda mp: _before(Ender, "finish_teardown", mp),
}


@pytest.mark.parametrize("held_by_dead", [False, True], ids=["lease-released", "dead-holder"])
@pytest.mark.parametrize("point", sorted(POINTS))
def test_a_crash_in_show_while_expiring_converges_to_one_expiry(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str, held_by_dead: bool
) -> None:
    done, run_id = aged(world)
    with monkeypatch.context() as mp:
        POINTS[point](mp)
        with pytest.raises(Crash):
            show(world, done, run_id)
        if held_by_dead:
            leave_lease_of_dead_holder(world.root, run_id)
    row = stored(world, run_id)
    assert row.state in ("escalated", "failed")
    reconcile_pass(world, done)
    assert reconcile_pass(world, done).changes == []  # a second pass changes nothing
    assert_expired_once(world, done, run_id)
