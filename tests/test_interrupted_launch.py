"""A launch the runner's own signal cut short is recovered, never ``launch_failed`` (issue #138).

``agent-spawn launch`` ended by SIGTERM (what ``run`` forwards on SIGHUP with the launcher in
flight) writes an error envelope into ``launch.json``: ``code: launch_failed``, ``tool:
agent-spawn``, ``details.cause: interrupted`` and the ``agent_id`` it had allocated (observed live,
docs/live-tests.md). Read from the file the envelope has no exit code, so it was mapped as a failed
launch even when the agent was live (a session already running), ending the run terminal with its
agent unowned. The agent is now looked at: a live one is adopted, a parked one that never had a
session ends the run ``runner_lost`` and is torn down, any other parked one is adopted and
finalized. A real launch failure (a parked agent, no ``interrupted`` cause) is still
``launch_failed``.
"""

# ruff: noqa: E501, F811

from __future__ import annotations

import json
import signal
from collections.abc import Sequence
from typing import Any

import pytest

from review_run import launch as lc
from review_run import signals
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.runner import Interrupted, run_review
from review_run.store import default_state_root
from tests.proc_guard import ProcTracker
from tests.run_helpers import World
from tests.test_label_recovery import serve
from tests.test_meta import artifact_text
from tests.test_outcome import live, poke, started, stored
from tests.test_reconcile import calls, cli, kinds, old, rec  # noqa: F401
from tests.test_signals import ORIG_KILL, alive, fire, run_guarded, wait_for_file


def write_launch_file(run_id: str, agent: str | None, *, cause: str | None = "interrupted") -> None:
    envelope = {
        "code": "launch_failed",
        "message": "launch interrupted by SIGTERM",
        "reason": None,
        "agent_id": agent,
        "tool": "agent-spawn",
        "lower_code": None,
        "lower_error": None,
        "details": {} if cause is None else {"cause": cause},
        "candidates": [],
        "hook": None,
        "hook_stderr": None,
        "decision_ids": [],
    }
    (default_state_root() / "runs" / run_id / "launch.json").write_text(
        json.dumps({"error": envelope})
    )


def orphaned(run_id: str, agent: str | None, **kwargs: Any) -> None:
    """The row of a run whose runner died (or was ended by SIGHUP) with the launcher's file only."""
    poke(run_id, agent_id=None, csession_id=None, awaited_run=None, launch_started_at=old(1))
    write_launch_file(run_id, agent, **kwargs)


def untouched(world: World) -> None:
    assert calls(world, "stop") == [] and calls(world, "teardown") == []


# -- the agent is live: the second moment (a session was already running) -----------------------


@pytest.mark.parametrize("cause", ["interrupted", None])
def test_a_launch_envelope_with_a_live_agent_adopts_it_and_the_run_goes_on_to_done(
    world: World,
    cli,
    cause: str | None,  # type: ignore[no-untyped-def]
) -> None:
    run_id = live(cli)
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent, cause=cause)
    assert kinds(rec(cli)) == [(run_id, "agent_adopted")]
    run = stored(run_id)
    assert (run.state, run.agent_id, run.reason) == ("running", agent, None)  # never terminal
    untouched(world)  # nothing stopped, nothing torn down
    world.fb.run("agent-spawn", "wait", agent, "--json")  # the session ends on its own
    assert kinds(rec(cli)) == [(run_id, "finalized")]
    assert stored(run_id).state == "done"


def test_a_live_agent_that_show_cannot_confirm_keeps_the_run_running(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    run_id = live(cli)
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent)
    serve(world, agent, run=0)  # a number of runs of 0 is not believed
    assert rec(cli)["changes"] == []
    run = stored(run_id)
    assert (run.state, run.agent_id) == ("running", None)
    untouched(world)


def test_an_interrupted_envelope_naming_a_look_alike_agent_is_never_touched(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    run_id = live(cli)
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent)
    state = world.fb.state()
    state["agents"][agent]["settings"]["labels"] = ["owner=someone-else"]
    (world.fb.dir / "state.json").write_text(json.dumps(state))
    assert kinds(rec(cli)) == [(run_id, "agent_gone")]
    assert stored(run_id).agent_id is None
    untouched(world)


# -- the agent is parked ------------------------------------------------------------------------


def test_an_interrupted_launch_whose_agent_never_had_a_session_ends_runner_lost_and_is_torn_down(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    run_id = started(cli, world)
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent)
    serve(world, agent, run=None, csession_id=None, status="parked")
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    run = stored(run_id)
    assert (run.state, run.reason, run.exit_code) == ("failed", "runner_lost", 12)
    assert run.agent_id == agent
    assert [c.argv[1] for c in calls(world, "teardown")] == [agent]
    assert calls(world, "stop") == []
    assert rec(cli)["changes"] == []
    assert len(calls(world, "teardown")) == 1


def test_an_interrupted_launch_whose_session_finished_is_adopted_and_finalized(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    run_id = started(cli, world)  # the agent is parked with a finished session
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent)
    assert kinds(rec(cli)) == [(run_id, "agent_adopted"), (run_id, "finalized")]
    assert stored(run_id).state == "done"


def test_a_real_launch_failure_with_a_parked_agent_is_still_launch_failed(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    run_id = started(cli, world)
    agent = stored(run_id).agent_id or ""
    orphaned(run_id, agent, cause=None)
    serve(world, agent, run=None, csession_id=None, status="parked")
    assert kinds(rec(cli)) == [(run_id, "finalized")]
    run = stored(run_id)
    assert (run.state, run.reason, run.exit_code) == ("failed", "launch_failed", 12)
    assert [c.argv[1] for c in calls(world, "teardown")] == [agent]


# -- the two moments end to end ----------------------------------------------------------------


def hup_when(world: World, command: str) -> list[int]:
    pids: list[int] = []

    def started_(argv: Sequence[str], pid: int) -> None:
        if argv[0] == "agent-spawn" and argv[1] == command:
            pids.append(pid)
            fire(signal.SIGHUP)

    world.router.on_started = started_
    return pids


def settle(world: World, run_id: str) -> Any:
    """What ``show``, ``wait`` and ``reconcile`` all do first: one recovery pass of the run (the
    runner and launcher are gone, the launcher's window is over)."""
    with world.store() as store:
        row = store.get_run(run_id)
        assert row is not None
        store.update_fields(run_id, row.key, launch_started_at=old(1))
    result = reconcile(world.root, ReconcileOptions())
    with world.store() as store:
        return result, store.get_run(run_id)


def test_sighup_with_the_launcher_in_flight_is_recovered_never_launch_failed(world: World) -> None:
    """The first moment: the launcher is ended by the forwarded SIGTERM before it returned. The
    fake allocates no agent (its envelope names none): the run ends ``runner_lost``."""
    world.fb.use("agent-spawn", "hang", command="launch")
    hup_when(world, "launch")
    with pytest.raises(Interrupted) as stop:
        run_guarded(world)
    assert stop.value.exit_code == 130
    run = world.only_run()
    assert (run.state, run.cancel_requested_at, run.agent_id) == ("running", None, None)
    result, ended = settle(world, run.run_id)
    assert [c.kind for c in result.changes] == ["runner_lost"]
    assert (ended.state, ended.reason) == ("failed", "runner_lost")


def test_sighup_after_the_agent_id_is_stored_ends_done_when_the_agent_ends(world: World) -> None:
    """The second moment: the agent id is stored and the waiter is stopped; the agent is still the
    run's, and the next finalizer ends the run ``done`` once the session has."""
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    hup_when(world, "wait")
    with pytest.raises(Interrupted):
        run_guarded(world)
    run = world.only_run()
    assert (run.state, run.cancel_requested_at) == ("running", None) and run.agent_id
    world.fb.run("agent-spawn", "wait", run.agent_id, "--json")  # the session ends
    result, ended = settle(world, run.run_id)
    assert [c.kind for c in result.changes] == ["finalized"]
    assert (ended.state, ended.reason) == ("done", None)


# -- the launcher is let finish when its result already says the session started ----------------

STARTED = {
    "agent": {
        "agent_id": "ag-aaaaaaaa",
        "status": "live",
        "csession_id": "cs-aaaaaaaa",
        "run": 1,
        "labels": [],
    },
    "phase": None,
    "outcome": None,
    "run": None,
}


def hup_with_launch_file(world: World, content: dict[str, Any] | None, pids: list[int]) -> Any:
    """SIGHUP at the launcher (a fake that records every signal it gets), with ``content`` in its
    result file first when given."""
    ready, seen = world.tmp / "launcher.ready", world.tmp / "launcher.signals"
    world.fb.script(
        "agent-spawn",
        "launch",
        {"hang": True, "ready_file": str(ready), "signal_file": str(seen)},
    )

    def started_(argv: Sequence[str], pid: int) -> None:
        if argv[0] == "agent-spawn" and argv[1] == "launch":
            pids.append(pid)
            wait_for_file(ready)
            if content is not None:
                (world.root / "runs" / world.only_run().run_id / "launch.json").write_text(
                    json.dumps(content)
                )
            fire(signal.SIGHUP)

    world.router.on_started = started_
    return seen


def end_launcher(pids: list[int], proc_tracker: ProcTracker) -> None:
    for pid in pids:  # the leftover child, by its recorded PID
        ORIG_KILL(pid, signal.SIGKILL)
    for child in proc_tracker.children:
        if child.pid in pids:
            child.popen.wait(10)


def test_sighup_leaves_a_launcher_alone_whose_result_says_the_session_started(
    world: World, monkeypatch: pytest.MonkeyPatch, proc_tracker: ProcTracker
) -> None:
    """#138: SIGTERM at a launcher that already started the session stopped that session (live:
    the run then ended ``killed``); SIGHUP only stops waiting, so nothing is sent, and the next
    finalizer adopts the agent from the file."""
    monkeypatch.setattr(lc, "LAUNCH_TERM_GRACE", 0.4)  # the real value is 60 s
    pids: list[int] = []
    seen = hup_with_launch_file(world, STARTED, pids)
    plan = world.plan()
    try:
        with signals.install(), pytest.raises(Interrupted) as stop:
            run_review(plan, world.root, world.options())
        assert stop.value.exit_code == 130
        (pid,) = pids
        assert alive(pid)  # nothing was sent, and nothing was SIGKILLed after the grace
        assert not seen.exists() or seen.read_text() == ""
        run = world.only_run()
        assert (run.state, run.cancel_requested_at, run.agent_id) == ("running", None, None)
    finally:
        end_launcher(pids, proc_tracker)


@pytest.mark.parametrize("content", [None, {"error": {"code": "failed", "message": "x"}}])
def test_sighup_still_ends_a_launcher_whose_result_is_missing_or_not_a_started_run(
    world: World, monkeypatch: pytest.MonkeyPatch, content: dict[str, Any] | None
) -> None:
    pids: list[int] = []
    seen = hup_with_launch_file(world, content, pids)
    with pytest.raises(Interrupted):
        run_guarded(world)
    assert seen.read_text() == f"{int(signal.SIGTERM)}\n"
    assert not alive(pids[0])


def test_sigterm_still_ends_a_launcher_whose_result_says_the_session_started(
    world: World,
) -> None:
    """Only SIGHUP is spared: a cancellation still stops the launcher (and the run's agent)."""
    ready, seen = world.tmp / "launcher.ready", world.tmp / "launcher.signals"
    world.fb.script(
        "agent-spawn", "launch", {"hang": True, "ready_file": str(ready), "signal_file": str(seen)}
    )
    pids: list[int] = []

    def started_(argv: Sequence[str], pid: int) -> None:
        if argv[0] == "agent-spawn" and argv[1] == "launch":
            pids.append(pid)
            wait_for_file(ready)
            (world.root / "runs" / world.only_run().run_id / "launch.json").write_text(
                json.dumps(STARTED)
            )
            fire(signal.SIGTERM)

    world.router.on_started = started_
    run_guarded(world)
    assert seen.read_text() == f"{int(signal.SIGTERM)}\n"
    assert not alive(pids[0])
