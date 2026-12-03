"""A resume launcher ended by SIGTERM is settled from the agent, never reverted blindly (issue #140).

``agent-spawn resume`` ended by a SIGTERM that review-run did not forward (another process, an
OOM kill) exits 143 with an error envelope (``details.cause: interrupted``) that reaches
``resume`` as the launcher's answer (stdout or ``resume.json``). The new run may already have
started: the envelope says nothing of it. Reverting the run to ``escalated`` then left a live agent
owning a run that was ``escalated`` (a second ``resume`` is refused ``live``, so no second agent
starts, but the resume's own hooks, actor and decision ids were lost and its caller was told it
failed). Like a launch (D-45), ``resume`` now asks ``agent-spawn show`` about the run's own stored
agent (the envelope's ``agent_id`` is untrusted and never used):

* parked on the older run: nothing started, the revert is exact (unchanged);
* the agent's last run is the one this resume awaited (live or already ended): the resume is
  adopted as started and goes on (waits, finalizes, stores its hooks, actor and decision ids);
* a torn-down or look-alike agent: ``agent_gone`` (a look-alike is never touched);
* anything else (a ``show`` that cannot be confirmed, a live agent on an unexpected run): the run
  stays ``running`` for ``reconcile``, never reverted, stopped or torn down.

A real signal of ``resume`` itself (SIGHUP, SIGTERM) never reaches this code: the gateway raises it.
Those two paths are pinned too.
"""

# ruff: noqa: E501

from __future__ import annotations

import datetime as dt
import json
import signal
from collections.abc import Sequence
from typing import Any

import pytest

from review_run import signals
from review_run.errors import ReviewRunError
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.resume import ResumeOptions, resume_run
from review_run.runner import Interrupted
from review_run.store import Store
from tests.crash_helpers import (
    PY_SHELL,
    DoneWorld,
    agent_status,
    escalated_run,
    hook_cmd,
    hook_lines,
)
from tests.run_helpers import CALLER, World
from tests.test_label_recovery import serve
from tests.test_signals import fire

OTHER = "ag-ffffffff"


def interrupted_envelope(agent: str | None) -> dict[str, Any]:
    return {
        "error": {
            "code": "launch_failed",
            "message": "launch interrupted by SIGTERM",
            "agent_id": agent,
            "tool": "agent-spawn",
            "details": {"cause": "interrupted"},
        },
        "exit": 143,
    }


def plain_envelope() -> dict[str, Any]:
    return {"error": {"code": "launch_failed", "message": "failed"}, "exit": 12}


def interrupt_resume(
    world: World, agent: str, how: str, envelope: dict[str, Any] | None = None
) -> None:
    """The first ``agent-spawn resume`` of review-run does ``how`` to the agent (the work the
    killed launcher had done) and then answers with the interrupted envelope. ``how``: ``live``
    (the new run started and is live), ``ended`` (it started and already ended), ``nothing``."""
    fired = [False]

    def probe(argv: Sequence[str]) -> None:
        if argv[1:2] != ["resume"] or fired[0]:
            return
        fired[0] = True
        if how in ("live", "ended"):
            world.fb.run("agent-spawn", "resume", agent, "--json")
        if how == "ended":
            world.fb.run("agent-spawn", "wait", agent, "--json")
        world.fb.script("agent-spawn", "resume", envelope or interrupted_envelope(agent))

    world.router.on_run = probe


class Setup:
    def __init__(self, world: World) -> None:
        self.world = world
        self.done = DoneWorld(world)
        self.run_id, self.escalations = escalated_run(world, self.done)
        agent = world.only_run().agent_id
        assert agent is not None
        self.agent = agent
        self.resume_out = world.tmp / "resume-hook-deliveries.txt"

    def resume(self, **kw: Any) -> Any:
        answer = self.world.tmp / "answer.txt"
        answer.write_text("the answer")
        opts = ResumeOptions(
            caller=CALLER,
            sleep=self.world.sleeps.append,
            shell=PY_SHELL,
            config_path=self.done.config_path,
            flag_hooks=(f"post-run={hook_cmd(self.resume_out)}",),
            **kw,
        )
        return resume_run(self.world.root, self.run_id, str(answer), opts)

    def row(self) -> Any:
        with Store.open(self.world.root) as store:
            row = store.get_run(self.run_id)
        assert row is not None
        return row

    def calls(self, command: str) -> list[Any]:
        return self.world.fb.calls("agent-spawn", command)

    def untouched(self) -> None:
        assert self.calls("stop") == [] and self.calls("teardown") == []

    def agent_runs(self) -> int:
        return int(self.world.fb.state()["agents"][self.agent]["run"])


@pytest.fixture
def setup(world: World) -> Setup:
    return Setup(world)


# -- the new run is live -------------------------------------------------------------------------


def test_an_interrupted_resume_with_a_live_new_run_is_adopted_and_finishes_done(
    setup: Setup,
) -> None:
    interrupt_resume(setup.world, setup.agent, "live")
    run = setup.resume()
    assert (run.state, run.reason, run.exit_code) == ("done", None, 0)
    assert setup.agent_runs() == 2  # the one agent ran once more: no second agent, no third run
    assert setup.calls("stop") == []
    # the resume's own hook, actor and decision ids were stored: that is what a revert lost
    assert hook_lines(setup.resume_out) == [f"{setup.run_id}-post-run-1"]
    assert setup.row().actor == CALLER.actor
    assert agent_status(setup.world, setup.agent) == "torn_down"  # the normal teardown of done


def test_an_interrupted_resume_with_a_live_new_run_and_no_wait_stays_running(
    setup: Setup,
) -> None:
    interrupt_resume(setup.world, setup.agent, "live")
    run = setup.resume(no_wait=True)
    assert (run.state, run.phase, run.awaited_run) == ("running", "session", 2)
    assert agent_status(setup.world, setup.agent) in ("launching", "live")
    setup.untouched()


def test_a_second_resume_after_an_adopted_one_starts_no_second_agent(setup: Setup) -> None:
    interrupt_resume(setup.world, setup.agent, "live")
    setup.resume(no_wait=True)
    with pytest.raises(ReviewRunError) as err:
        setup.resume()
    assert err.value.reason == "not_escalated"
    assert setup.agent_runs() == 2
    setup.untouched()


# -- the new run already ended -------------------------------------------------------------------


def test_an_interrupted_resume_whose_new_run_ended_is_adopted_and_finalized_once(
    setup: Setup,
) -> None:
    interrupt_resume(setup.world, setup.agent, "ended")
    run = setup.resume()
    assert (run.state, run.reason) == ("done", None)
    assert setup.agent_runs() == 2
    assert hook_lines(setup.resume_out) == [f"{setup.run_id}-post-run-1"]
    assert len(setup.calls("teardown")) == 1
    assert setup.calls("stop") == []


# -- nothing started -----------------------------------------------------------------------------


def test_an_interrupted_resume_that_started_nothing_is_reverted_exactly(setup: Setup) -> None:
    interrupt_resume(setup.world, setup.agent, "nothing")
    with pytest.raises(ReviewRunError) as err:
        setup.resume()
    assert (err.value.code, err.value.reason, err.value.exit_code) == ("failed", "lower_failed", 12)
    row = setup.row()
    assert (row.state, row.reason, row.exit_code, row.awaited_run) == (
        "escalated",
        "needs_input",
        13,
        1,
    )
    assert agent_status(setup.world, setup.agent) == "parked"
    setup.untouched()
    # the answer can be given again: the agent was never resumed
    setup.world.fb.script("agent-spawn", "resume")
    run = setup.resume()
    assert run.state == "done" and setup.agent_runs() == 2


# -- the envelope is untrusted -------------------------------------------------------------------


@pytest.mark.parametrize("named", [None, OTHER])
def test_the_agent_the_envelope_names_is_never_used(setup: Setup, named: str | None) -> None:
    interrupt_resume(setup.world, setup.agent, "live", interrupted_envelope(named))
    run = setup.resume()
    assert run.state == "done" and setup.agent_runs() == 2
    for command in ("show", "stop", "teardown"):
        assert all(OTHER not in c.argv for c in setup.calls(command))


# -- the agent cannot be confirmed ---------------------------------------------------------------


@pytest.mark.parametrize("how", ["live", "nothing"])
def test_an_agent_show_cannot_confirm_leaves_the_run_running_and_untouched(
    setup: Setup, how: str
) -> None:
    interrupt_resume(setup.world, setup.agent, how)
    shown = [False]
    plain = setup.world.router.on_run

    def then_unconfirmable(argv: Sequence[str]) -> None:
        assert plain is not None
        plain(argv)
        if argv[1:2] == ["resume"] and not shown[0]:
            shown[0] = True
            serve(setup.world, setup.agent, run=0)  # a run number of 0 is not believed

    setup.world.router.on_run = then_unconfirmable
    with pytest.raises(ReviewRunError) as err:
        setup.resume()
    assert err.value.reason == "lower_failed"
    row = setup.row()
    assert (row.state, row.phase, row.awaited_run) == ("running", "session", 2)  # never reverted
    setup.untouched()


def test_a_look_alike_agent_after_an_interrupted_resume_is_never_touched(setup: Setup) -> None:
    interrupt_resume(setup.world, setup.agent, "live")
    plain = setup.world.router.on_run

    def then_look_alike(argv: Sequence[str]) -> None:
        assert plain is not None
        plain(argv)
        if argv[1:2] == ["resume"]:
            state = setup.world.fb.state()
            state["agents"][setup.agent]["settings"]["labels"] = ["owner=someone-else"]
            (setup.world.fb.dir / "state.json").write_text(json.dumps(state))

    setup.world.router.on_run = then_look_alike
    run = setup.resume()
    assert (run.state, run.reason) == ("failed", "agent_gone")
    setup.untouched()


def test_a_torn_down_agent_after_an_interrupted_resume_ends_agent_gone(setup: Setup) -> None:
    interrupt_resume(setup.world, setup.agent, "nothing")
    plain = setup.world.router.on_run

    def then_torn_down(argv: Sequence[str]) -> None:
        assert plain is not None
        plain(argv)
        if argv[1:2] == ["resume"]:
            setup.world.fb.run("agent-spawn", "teardown", setup.agent, "--json")

    setup.world.router.on_run = then_torn_down
    run = setup.resume()
    assert (run.state, run.reason) == ("failed", "agent_gone")


# -- an envelope that is not an interruption is unchanged -----------------------------------------


def test_a_plain_launch_failure_is_still_reverted(setup: Setup) -> None:
    interrupt_resume(setup.world, setup.agent, "nothing", plain_envelope())
    with pytest.raises(ReviewRunError) as err:
        setup.resume()
    assert err.value.reason == "lower_failed"
    assert setup.row().state == "escalated"
    setup.untouched()


# -- a real signal of resume itself --------------------------------------------------------------


def signal_resume(setup: Setup, signum: int) -> None:
    """The run's new agent is live and the launcher hangs; ``signum`` reaches ``resume``."""
    world = setup.world
    fired = [False]

    def probe(argv: Sequence[str]) -> None:
        if argv[1:2] == ["resume"] and not fired[0]:
            fired[0] = True
            world.fb.run("agent-spawn", "resume", setup.agent, "--json")
            world.fb.use("agent-spawn", "hang", command="resume")

    def started(argv: Sequence[str], pid: int) -> None:
        if argv[1:2] == ["resume"]:
            fire(signum)

    world.router.on_run = probe
    world.router.on_started = started


def test_sighup_with_the_resume_launcher_in_flight_leaves_the_run_for_reconcile(
    setup: Setup,
) -> None:
    signal_resume(setup, signal.SIGHUP)
    with pytest.raises(Interrupted), signals.install():
        setup.resume()
    row = setup.row()
    assert (row.state, row.phase, row.cancel_requested_at) == ("running", "session", None)
    assert agent_status(setup.world, setup.agent) in ("launching", "live")
    later = lambda: dt.datetime.now(dt.UTC) + dt.timedelta(seconds=200)  # noqa: E731
    reconcile(
        setup.world.root,
        ReconcileOptions(config_path=setup.done.config_path, shell=PY_SHELL, now=later),
    )
    assert setup.row().state == "running"  # adopted: never terminal, never reverted
    setup.untouched()


def test_sigterm_with_the_resume_launcher_in_flight_cancels_and_stops_the_agent(
    setup: Setup,
) -> None:
    signal_resume(setup, signal.SIGTERM)
    with signals.install():
        run = setup.resume()
    assert (run.state, run.reason, run.exit_code) == ("failed", "canceled", 143)
    assert len(setup.calls("stop")) == 1
