"""``cancel`` interrupted at each step, then finished by another cancel or by ``reconcile`` (#31).

The run is live with its agent. ``cancel`` dies (``Crash``) at one point of interface.md ``cancel``
steps 4 to 6: after the cancellation is recorded, around the ``stop``, around the terminal
transaction, the hook delivery and the teardown. Either a second ``cancel`` or ``reconcile`` (the
runner is gone, and the agent has ended when it was still live: ``reconcile`` never stops one)
must leave one ``failed``/``canceled`` run (exit 143, the first actor), one ``post-run`` delivery,
one audit record of the transition and a torn-down agent, and never a terminal run with a live
agent.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from review_run import cancel as cancel_mod
from review_run.cancel import cancel_run
from review_run.ending import Ender
from review_run.errors import ReviewRunError
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Store
from tests.crash_helpers import (
    ALICE,
    BOB,
    PY_SHELL,
    Crash,
    DoneWorld,
    agent_status,
    audit_with_event,
    cancel_options,
    escalated_run,
    events_of,
    hook_lines,
    kill_runner,
    resume_with_answer,
)
from tests.run_helpers import World

LIVE = ("launching", "live")
Install = Callable[[pytest.MonkeyPatch], None]


# where the first cancel died before it stopped the agent (``reconcile`` never stops one)
NOT_STOPPED_YET = ("step-4-recorded-before-any-action", "step-5-before-the-stop")


def _before(owner: Any, name: str) -> Install:
    def install(mp: pytest.MonkeyPatch) -> None:
        def die(*args: Any, **kw: Any) -> Any:
            raise Crash

        mp.setattr(owner, name, die)

    return install


def _after(owner: Any, name: str) -> Install:
    def install(mp: pytest.MonkeyPatch) -> None:
        real = getattr(owner, name)

        def wrapped(*args: Any, **kw: Any) -> Any:
            real(*args, **kw)
            raise Crash

        mp.setattr(owner, name, wrapped)

    return install


POINTS: dict[str, Install] = {
    "step-4-recorded-before-any-action": _after(Store, "request_cancel"),
    "step-5-before-the-stop": _before(cancel_mod, "stop_agent"),
    "step-5-after-the-stop": _after(cancel_mod, "stop_agent"),
    "step-6-before-the-terminal-transaction": _before(Store, "end_run"),
    "step-6-after-the-transaction-before-delivery": _before(Ender, "deliver"),
    "step-6-after-delivery-before-teardown": _before(Ender, "finish_teardown"),
    "step-6-after-the-teardown-call": _before(Store, "set_teardown"),
}


@pytest.mark.parametrize("repair", ["cancel-again", "reconcile"])
@pytest.mark.parametrize("point", sorted(POINTS))
def test_a_cancel_interrupted_at_each_step_is_finished_once(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str, repair: str
) -> None:
    done = DoneWorld(world)
    run = world.run(no_wait=True, flag_hooks=done.flag_hooks)
    run_id, agent = run.run_id, run.agent_id
    assert agent is not None and agent_status(world, agent) in LIVE
    with monkeypatch.context() as mp:
        POINTS[point](mp)
        with pytest.raises(Crash):
            cancel_run(world.root, run_id, cancel_options(done, ALICE))
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and row.cancel_actor == "human:alice"
    if row.state in ("done", "failed"):  # the transaction stood: its agent was not live
        assert agent_status(world, agent) not in LIVE

    if repair == "cancel-again":
        again = cancel_run(world.root, run_id, cancel_options(done, BOB))
        assert again.run.state == "failed"
        if (
            row.state == "failed"
        ):  # the transaction had stood: a cancel of a terminal run is a no-op
            assert (again.changed, again.action) == (False, "none")
        # what a terminal run still owes (teardown, delivery) is reconcile's, as interface.md says
        reconcile(world.root, ReconcileOptions(config_path=done.config_path, shell=PY_SHELL))
    else:
        kill_runner(world.root, run_id)
        opts = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
        reconcile(world.root, opts)
        if agent_status(world, agent) in LIVE:  # reconcile never stops an agent
            with Store.open(world.root) as store:
                assert (store.get_run(run_id) or row).state == "running"
            world.fb.run("agent-spawn", "wait", agent, "--json")  # its session ends by itself
            reconcile(world.root, opts)
        reconcile(world.root, opts)  # teardown retry and outbox

    with Store.open(world.root) as store:
        final = store.get_run(run_id)
    assert final is not None
    assert (final.state, final.reason, final.exit_code, final.phase) == (
        "failed",
        "canceled",
        143,
        None,
    )
    assert final.cancel_actor == "human:alice"  # the first recording stands
    assert final.artifact_path is None
    assert final.teardown == "done" and agent_status(world, agent) == "torn_down"
    event_id = f"{run_id}-post-run-1"
    (event,) = events_of(world.root, run_id)
    assert (event["event_id"], event["delivered"], event["audit_pending"]) == (event_id, 1, 0)
    assert hook_lines(done.out) == [event_id]
    assert len(audit_with_event(world.root, event_id)) == 1
    # the stop is made once: by the interrupted cancel when it got that far, else by the second one
    stopped = repair == "cancel-again" or point not in NOT_STOPPED_YET
    assert len(world.fb.calls("agent-spawn", "stop")) == (1 if stopped else 0)
    assert len(world.fb.calls("agent-spawn", "teardown")) == 1


@pytest.mark.parametrize(
    "point",
    [
        "step-4-recorded-before-any-action",
        "step-6-before-the-terminal-transaction",
        "step-6-after-delivery-before-teardown",
    ],
)
def test_a_resume_after_an_interrupted_cancel_is_refused_and_the_run_ends_canceled_once(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    done = DoneWorld(world)
    run_id, escalations = escalated_run(world, done)
    agent = world.only_run().agent_id
    assert agent is not None
    with monkeypatch.context() as mp:
        POINTS[point](mp)
        with pytest.raises(Crash):
            cancel_run(world.root, run_id, cancel_options(done, ALICE))
    with pytest.raises(ReviewRunError):  # a recorded cancellation wins: nothing is resumed
        resume_with_answer(world, done, run_id)
    assert world.fb.calls("agent-spawn", "resume") == []
    assert agent_status(world, agent) not in LIVE  # never a live agent behind the run
    reconcile(world.root, ReconcileOptions(config_path=done.config_path, shell=PY_SHELL))

    with Store.open(world.root) as store:
        final = store.get_run(run_id)
    assert final is not None
    assert (final.state, final.reason, final.exit_code, final.phase) == (
        "failed",
        "canceled",
        143,
        None,
    )
    assert final.cancel_actor == "human:alice"
    assert final.teardown == "done" and agent_status(world, agent) == "torn_down"
    assert [
        (e["event_id"], e["delivered"], e["audit_pending"]) for e in events_of(world.root, run_id)
    ] == [
        (f"{run_id}-post-escalate-1", 1, 0),
        (f"{run_id}-post-run-1", 1, 0),
    ]
    assert hook_lines(escalations) == [f"{run_id}-post-escalate-1"]
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]
    assert len(world.fb.calls("agent-spawn", "teardown")) == 1


def test_a_cancel_killed_with_its_audit_pair_open_leaves_a_consistent_trail(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-process crash closes the pair of the cancel it interrupts (``except BaseException``
    of ``cancel_run``); a ``SIGKILL`` does not. The closing record is removed here, and the next
    cancel must leave the opening record alone and write its own complete pair."""
    done = DoneWorld(world)
    run = world.run(no_wait=True, flag_hooks=done.flag_hooks)
    run_id = run.run_id
    with monkeypatch.context() as mp:
        POINTS["step-5-after-the-stop"](mp)
        with pytest.raises(Crash):
            cancel_run(world.root, run_id, cancel_options(done, ALICE))
    path = world.root / "audit.jsonl"
    records = [json.loads(x) for x in path.read_text().splitlines()]
    (killed,) = {r["attempt_id"] for r in records if r["action"] == "cancel"}
    kept = [r for r in records if r["attempt_id"] != killed or r["result"]["status"] == "attempted"]
    assert len(kept) == len(records) - 1  # the one closing record of the killed cancel
    path.write_text("".join(json.dumps(r) + "\n" for r in kept))

    again = cancel_run(world.root, run_id, cancel_options(done, BOB))
    reconcile(world.root, ReconcileOptions(config_path=done.config_path, shell=PY_SHELL))
    assert again.run.state == "failed"

    cancels = [r for r in map(json.loads, path.read_text().splitlines()) if r["action"] == "cancel"]
    by_attempt: dict[str, list[str]] = {}
    for record in cancels:
        by_attempt.setdefault(record["attempt_id"], []).append(record["result"]["status"])
    assert by_attempt.pop(killed) == ["attempted"]  # left open, never closed after the fact
    ((_, second),) = by_attempt.items()
    assert second == ["attempted", "failed"]  # the next cancel's own complete pair
    assert [r["result"]["reason"] for r in cancels][-1] == "canceled"
    event_id = f"{run_id}-post-run-1"
    assert [r["action"] for r in audit_with_event(world.root, event_id)] == ["finalize"]
    teardowns = [
        r for r in map(json.loads, path.read_text().splitlines()) if r["action"] == "teardown"
    ]
    assert len(teardowns) == 1 and len(world.fb.calls("agent-spawn", "teardown")) == 1
