"""A crash at each finalize step, then ``reconcile`` converges (issue #31).

Every case runs the real pipeline (fake siblings, real store, audit, outbox and hooks): a run is
left ``running`` with an ended agent, a finalizer dies at one point (``Crash``), and one more
``reconcile`` pass must leave exactly one terminal transition, one delivery of the ``post-run``
hook, one audit record of the transition and one teardown. Each case runs twice: the dying
finalizer released its lease (its ``finally`` ran), or left it held by a holder that is gone (what
a ``SIGKILL`` leaves; the next finalizer takes it over at once).
"""

# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from review_run import finalize as fin
from review_run.audit import AuditWriter, Caller, LogWriter
from review_run.ending import Ender
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.settings import load_run_settings
from review_run.store import Store, lease_name
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    audit_with_event,
    events_of,
    hook_lines,
    leave_lease_of_dead_holder,
    on_call,
)
from tests.run_helpers import PY, World

Install = Callable[[World, pytest.MonkeyPatch], None]


def _after(owner: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Crash right after ``owner.name`` returned."""
    real = getattr(owner, name)

    def wrapped(*args: Any, **kw: Any) -> Any:
        real(*args, **kw)
        raise Crash

    monkeypatch.setattr(owner, name, wrapped)


def _before(owner: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def wrapped(*args: Any, **kw: Any) -> Any:
        raise Crash

    monkeypatch.setattr(owner, name, wrapped)


def _after_teardown_call(world: World, mp: pytest.MonkeyPatch) -> None:
    # agent-spawn tore the agent down; the process died before it wrote that down
    _before(Store, "set_teardown", mp)


# step number of interface.md Finalize -> where the process dies
POINTS: dict[str, Install] = {
    "begin-finalize-before-step-2": lambda w, mp: _before(fin, "_finalize_done", mp),
    "step-4-before-the-copy": lambda w, mp: _before(fin, "copy_artifact", mp),
    "step-4-after-the-copy": lambda w, mp: _after(fin, "copy_artifact", mp),
    "step-5-skill-check-call": lambda w, mp: on_call(w, "claude-session", "status"),
    "step-10-draft-check-call": lambda w, mp: on_call(w, "pr-comment", "draft"),
    "step-11-end-head-call": lambda w, mp: on_call(w, "forgectl", "show"),
    "step-13-after-review-json": lambda w, mp: _after(fin, "write_private_file", mp),
    "step-14-before-the-terminal-transaction": lambda w, mp: _before(Store, "end_run", mp),
    "step-14-after-the-transaction-before-delivery": lambda w, mp: _before(Ender, "deliver", mp),
    "step-14-after-delivery-before-teardown": lambda w, mp: _before(Ender, "finish_teardown", mp),
    "step-14-after-the-teardown-call": _after_teardown_call,
}


@pytest.mark.parametrize(
    "held_by_dead", [False, True], ids=["lease-released", "lease-of-dead-holder"]
)
@pytest.mark.parametrize("point", sorted(POINTS))
def test_a_crash_at_each_finalize_step_converges_to_one_terminal_transition(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str, held_by_dead: bool
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    with monkeypatch.context() as mp:
        POINTS[point](world, mp)
        with pytest.raises(Crash):
            fin.finalize_agent(
                world.root, run_id, fin.AgentFinalize(finalized_by="show", shell=PY_SHELL)
            )
        world.router.on_run = None
        if held_by_dead:
            leave_lease_of_dead_holder(world.root, run_id)
    # nothing that died half way ended the run twice or at all before its terminal transaction
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
        assert row is not None
        if row.state == "running":
            assert row.phase in ("session", "finalize")
    # one more pass of the one repair command; a second pass must change nothing
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
    first = reconcile(world.root, options)
    second = reconcile(world.root, options)
    assert second.changes == [], (point, first.changes, second.changes)

    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None
    assert (row.state, row.phase, row.reason, row.exit_code) == ("done", None, None, 0)
    assert row.teardown == "done"
    assert row.artifact_path is not None
    event_id = f"{run_id}-post-run-1"
    (event,) = events_of(world.root, run_id)
    assert (event["event_id"], event["hook"], event["delivered"], event["audit_pending"]) == (
        event_id,
        "post-run",
        1,
        0,
    )
    assert hook_lines(done.out) == [event_id]  # one delivery of the hook
    records = audit_with_event(world.root, event_id)
    assert [r["action"] for r in records] == ["finalize"]  # one record of the one transition
    assert records[0]["result"]["status"] == "done"
    assert len(world.fb.calls("agent-spawn", "teardown")) == 1  # one teardown of the agent
    assert world.fb.state()["agents"][row.agent_id]["status"] == "torn_down"


def _order_probe(world: World, order: list[str]) -> None:
    def probe(argv: Any) -> None:
        if list(argv[:2]) == [PY, "-c"]:
            order.append("hook")
        elif str(argv[0]).endswith("agent-spawn") and list(argv[1:2]) == ["teardown"]:
            order.append("teardown")

    world.router.on_run = probe


def test_the_hook_is_delivered_after_the_transaction_and_before_the_teardown(world: World) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    order: list[str] = []
    _order_probe(world, order)
    fin.finalize_agent(world.root, run_id, fin.AgentFinalize(finalized_by="show", shell=PY_SHELL))
    assert order == ["hook", "teardown"]


def test_a_finalizer_that_dies_before_the_teardown_has_delivered_the_hook_already(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    with monkeypatch.context() as mp:
        _before(Ender, "finish_teardown", mp)
        with pytest.raises(Crash):
            fin.finalize_agent(
                world.root, run_id, fin.AgentFinalize(finalized_by="show", shell=PY_SHELL)
            )
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.teardown) == ("done", "pending")
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]  # before any repair pass
    assert world.fb.calls("agent-spawn", "teardown") == []


@pytest.mark.parametrize("point", sorted(POINTS))
def test_a_crash_at_each_finalize_step_delivers_each_entry_of_the_hook_once(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """The ``post-run`` hook has two entries (one of the config, one of the run's ``--hook``)."""
    done = DoneWorld(world, config_hook=True)
    run_id = done.parked()
    with monkeypatch.context() as mp:
        POINTS[point](world, mp)
        with pytest.raises(Crash):
            fin.finalize_agent(
                world.root,
                run_id,
                fin.AgentFinalize(
                    finalized_by="show", shell=PY_SHELL, hooks_config=done.config_hooks
                ),
            )
        world.router.on_run = None
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
    reconcile(world.root, options)
    assert reconcile(world.root, options).changes == []
    event_id = f"{run_id}-post-run-1"
    assert hook_lines(done.out2) == [event_id], point  # the config's entry
    assert hook_lines(done.out) == [event_id], point  # the run's entry
    (event,) = events_of(world.root, run_id)
    assert (event["delivered"], event["audit_pending"]) == (1, 0)


def test_a_done_result_for_an_agent_that_is_live_changes_nothing(world: World) -> None:
    """``finalize_session`` never finalizes (copies, ends, delivers, tears down) a live agent,
    whatever outcome it is handed: the ownership read is the last check before the move."""
    done = DoneWorld(world)
    run_id = done.parked()
    with Store.open(world.root) as store:
        run = store.get_run(run_id)
        assert run is not None and run.agent_id is not None
        code, doc = fin.show_agent(run.agent_id) or (None, {})
        assert code == 0
        result = fin.outcome_from_show(run, doc)
        assert result is not None and result.final  # a done outcome of the awaited run
        world.fb.seed_state({"agents": {run.agent_id: {"status": "live"}}})
        lease = store.acquire_lease(lease_name(run_id))
        assert lease is not None
        ender = Ender(
            store,
            run_id,
            lease,
            AuditWriter(world.root),
            LogWriter(world.root),
            Caller.finalizer(),
            load_run_settings(store.run_dir(run_id)),
            shell=PY_SHELL,
        )
        after = fin.finalize_session(ender, result, fin.AgentFinalize(finalized_by="show").seams)
        assert (after.state, after.phase) == ("running", "session")
        assert store.get_run(run_id) == run  # not one column of the row moved
    assert not (world.root / "runs" / run_id / "review.json").exists()
    assert hook_lines(done.out) == [] and events_of(world.root, run_id) == []
    assert world.fb.calls("agent-spawn", "teardown") == []
