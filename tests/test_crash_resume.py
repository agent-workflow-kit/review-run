"""``resume`` interrupted at each step, then repaired (issue #31).

An escalated run is resumed with a new answer; the process dies (``Crash``) before the move, right
after the move, in front of the ``agent-spawn resume`` call, after agent-spawn started the run but
before it was stored, and while waiting. The repair is ``reconcile`` (a move that never reached
agent-spawn is reverted exactly; a run agent-spawn did start is adopted and finalized once) plus,
for the first three, a second ``resume``. In every case the run ends ``done`` once: one
``post-run`` delivery, ``post-escalate`` delivered once for the first escalation only, the agent
resumed once and torn down once.
"""

# ruff: noqa: E501

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_run.reconcile import ReconcileOptions, reconcile
from review_run.resume import ResumeFlow, ResumeOptions, resume_run
from review_run.store import Store
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    agent_status,
    audit_with_event,
    events_of,
    hook_cmd,
    hook_lines,
    kill_runner,
    on_call,
)
from tests.run_helpers import CALLER, World
from tests.test_meta import artifact_text

Install = Callable[[World, pytest.MonkeyPatch], None]


def _before(owner: Any, name: str) -> Install:
    def install(world: World, mp: pytest.MonkeyPatch) -> None:
        def die(*args: Any, **kw: Any) -> Any:
            raise Crash

        mp.setattr(owner, name, die)

    return install


def _after(owner: Any, name: str) -> Install:
    def install(world: World, mp: pytest.MonkeyPatch) -> None:
        real = getattr(owner, name)

        def wrapped(*args: Any, **kw: Any) -> Any:
            real(*args, **kw)
            raise Crash

        mp.setattr(owner, name, wrapped)

    return install


# (where it dies, whether agent-spawn was asked to resume, whether the move reached the row)
POINTS: dict[str, tuple[Install, bool, bool]] = {
    "step-5-before-the-move": (_before(Store, "begin_resume"), False, False),
    "step-5-after-the-move": (_after(Store, "begin_resume"), False, True),
    "step-6-before-the-agent-spawn-call": (
        lambda w, mp: on_call(w, "agent-spawn", "resume"),
        False,
        True,
    ),
    "step-7-after-agent-spawn-started-before-it-is-stored": (
        _before(Store, "resume_started"),
        True,
        True,
    ),
    "step-7-after-the-store-before-the-wait": (_before(ResumeFlow, "wait_for_session"), True, True),
}


def escalated_run(world: World, done: DoneWorld) -> tuple[str, Path]:
    escalations = world.tmp / "post-escalate-deliveries.txt"
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    run = world.run(flag_hooks=(*done.flag_hooks, f"post-escalate={hook_cmd(escalations)}"))
    assert run.state == "escalated"
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", artifact_text=artifact_text())
    return run.run_id, escalations


def resume(world: World, done: DoneWorld, run_id: str) -> Any:
    answer = world.tmp / "answer.txt"
    answer.write_text("the answer")
    opts = ResumeOptions(
        caller=CALLER, sleep=world.sleeps.append, shell=PY_SHELL, config_path=done.config_path
    )
    return resume_run(world.root, run_id, str(answer), opts)


@pytest.mark.parametrize("point", sorted(POINTS))
def test_a_resume_interrupted_at_each_step_ends_done_once(
    world: World, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    install, asked_agent_spawn, moved = POINTS[point]
    done = DoneWorld(world)
    run_id, escalations = escalated_run(world, done)
    agent = world.only_run().agent_id
    assert agent is not None
    with monkeypatch.context() as mp:
        install(world, mp)
        with pytest.raises(Crash):
            resume(world, done, run_id)
        world.router.on_run = None
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None
    assert (row.state == "running") is moved  # the move is the first effect, and only it
    assert len(world.fb.calls("agent-spawn", "resume")) == (1 if asked_agent_spawn else 0)

    later = lambda: dt.datetime.now(dt.UTC) + dt.timedelta(seconds=200)  # noqa: E731 - the launch window passed
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=later)
    if moved:
        kill_runner(world.root, run_id)
    reconcile(world.root, options)
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None
    if asked_agent_spawn:
        # agent-spawn did start the run: it is the agent's to finish, then one finalization
        assert row.state == "running"
        assert agent_status(world, agent) in ("launching", "live")
        world.fb.run("agent-spawn", "wait", agent, "--json")
        reconcile(world.root, options)
    else:
        # nothing reached agent-spawn: the run is back as it was, then answered again
        assert row.state == "escalated" and row.escalation_at is None
        assert row.reason == "needs_input" and row.exit_code == 13
        resume(world, done, run_id)
    reconcile(world.root, options)  # teardown retry and the outbox

    with Store.open(world.root) as store:
        final = store.get_run(run_id)
    assert final is not None
    assert (final.state, final.phase, final.reason, final.exit_code) == ("done", None, None, 0)
    assert final.teardown == "done" and agent_status(world, agent) == "torn_down"
    assert final.awaited_run == 2 and final.finalized_run == 2 and final.escalated_run == 1
    events = events_of(world.root, run_id)
    assert [(e["event_id"], e["delivered"], e["audit_pending"]) for e in events] == [
        (f"{run_id}-post-escalate-1", 1, 0),
        (f"{run_id}-post-run-1", 1, 0),
    ]
    assert hook_lines(escalations) == [f"{run_id}-post-escalate-1"]
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]
    assert len(audit_with_event(world.root, f"{run_id}-post-run-1")) == 1
    assert len(world.fb.calls("agent-spawn", "resume")) == 1  # the agent was resumed once
    assert len(world.fb.calls("agent-spawn", "teardown")) == 1
