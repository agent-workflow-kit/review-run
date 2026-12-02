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
from review_run.ending import Ender
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Store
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
from tests.run_helpers import World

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
