"""The runner killed in front of each sibling call of a run, then repaired (issue #31).

The calls of one clean run are listed first; the runner then dies (``Crash``) in front of each
distinct one (the first of each tool and subcommand, so every phase: prefetch, session, finalize)
and its PID stops matching, what a ``SIGKILL`` leaves in the row; the files a kill leaves in the
run directory (prompt, inputs) are put back by hand, since the process's own ``finally`` removed
them. Whatever the point, the repair commands
(``reconcile``, after the agent ended when it was still live) leave exactly one terminal state, no
live agent behind a terminal run, and at most one delivery of ``post-run``.
"""

# ruff: noqa: E501

from __future__ import annotations

import datetime as dt
import os
from typing import Any

import pytest

from review_run import throwaway
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Store
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    agent_status,
    audit_with_event,
    crash_after,
    events_of,
    hook_lines,
    kill_runner,
    leave_prompt_files,
    on_call,
    poke,
    prompt_files_left,
)
from tests.run_helpers import REPO, World

SIBLINGS = ("forgectl", "pr-comment", "agent-spawn", "claude-session", "wtctl")
LIVE = ("launching", "live")


def call_labels(world: World, done: DoneWorld) -> list[str]:
    """``tool subcommand`` of every sibling call of one clean run, in order."""
    seen: list[str] = []

    def record(argv: Any) -> None:
        if str(argv[0]).rsplit("/", 1)[-1] not in SIBLINGS:
            return  # a hook command
        seen.append(f"{str(argv[0]).rsplit('/', 1)[-1]} {argv[1] if len(argv) > 1 else ''}".strip())

    world.router.on_run = record
    run = world.run(flag_hooks=done.flag_hooks)
    world.router.on_run = None
    assert run.state == "done"
    return seen


def test_the_clean_run_calls_each_phase_s_siblings(world: World) -> None:
    labels = call_labels(world, DoneWorld(world))
    # prefetch reads, then the session launch and wait, then the finalize reads and the teardown
    for needed in ("forgectl show", "agent-spawn launch", "agent-spawn wait", "claude-session status",
                   "pr-comment draft", "agent-spawn teardown"):  # fmt: skip
        assert needed in labels, labels
    assert labels.index("forgectl show") < labels.index("agent-spawn launch")
    assert labels.index("agent-spawn launch") < labels.index("agent-spawn wait")
    assert labels.index("agent-spawn wait") < labels.index("claude-session status")
    assert labels.index("claude-session status") < labels.index("agent-spawn teardown")


def distinct_points(labels: list[str]) -> list[tuple[str, int]]:
    seen: dict[str, int] = {}
    points: list[tuple[str, int]] = []
    for label in labels:
        seen[label] = seen.get(label, 0) + 1
        if seen[label] == 1 or label in (
            "forgectl show",
            "pr-comment draft",
            "agent-spawn show",
        ):  # also the end-head read, the draft check, the ownership recheck
            points.append((label, seen[label]))
    return points


def test_the_runner_killed_in_front_of_each_call_is_repaired_to_one_terminal_state(
    world: World, tmp_path: Any
) -> None:
    done = DoneWorld(world)
    labels = call_labels(world, done)
    points = distinct_points(labels)
    assert [p for p, _ in points] == [
        "forgectl show", "pr-comment draft", "forgectl files", "forgectl diff", "forgectl ci",
        "agent-spawn launch", "agent-spawn wait", "agent-spawn show", "claude-session status",
        "pr-comment draft", "forgectl show", "agent-spawn show", "agent-spawn teardown",
    ], points  # fmt: skip
    problems: list[str] = []
    for index, (label, nth) in enumerate(points):
        root = world.tmp / f"state-{index}"
        sub = World(world.fb, world.router, root, world.plugin, world.tmp)
        hook_out = world.tmp / f"deliveries-{index}.txt"
        from tests.crash_helpers import hook_cmd

        counter = {"n": 0}

        def probe(
            argv: Any, label: str = label, nth: int = nth, counter: dict[str, int] = counter
        ) -> None:
            if str(argv[0]).rsplit("/", 1)[-1] not in SIBLINGS:
                return
            name = f"{str(argv[0]).rsplit('/', 1)[-1]} {argv[1] if len(argv) > 1 else ''}".strip()
            if name == label:
                counter["n"] += 1
                if counter["n"] == nth:
                    raise Crash

        sub.router.on_run = probe
        crashed = True
        try:
            sub.run(flag_hooks=(f"post-run={hook_cmd(hook_out)}",))
            crashed = False
        except Crash:
            pass
        except Exception as exc:  # a veto or failure before the record: no run to repair
            problems.append(f"{label}#{nth}: unexpected {type(exc).__name__}")
        sub.router.on_run = None
        if not crashed:
            problems.append(f"{label}#{nth}: the crash point was never reached")
            continue
        with Store.open(root) as store:
            ids, _ = store.list_run_ids()
        if not ids:  # killed before the run record existed: nothing to repair, nothing left
            assert hook_lines(hook_out) == []
            continue
        (run_id,) = ids
        with Store.open(root) as store:
            crashed_row = store.get_run(run_id)
        assert crashed_row is not None
        if crashed_row.state in ("done", "failed") and crashed_row.agent_id is not None:
            # never terminal with a live agent, at the moment of the crash either
            assert agent_status(sub, crashed_row.agent_id) not in LIVE, (label, nth)
        kill_runner(root, run_id)
        leave_prompt_files(root, run_id)  # a kill skips the ``finally`` that removes them
        # the 120 s launch window of a launcher whose PID was never stored has passed
        later = lambda: dt.datetime.now(dt.UTC) + dt.timedelta(seconds=200)  # noqa: E731
        options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=later)
        reconcile(root, options)
        with Store.open(root) as store:
            row = store.get_run(run_id)
        assert row is not None
        if row.state == "running":  # the agent is still live: the run is legitimately not over
            assert row.agent_id is not None and agent_status(sub, row.agent_id) in LIVE, (
                label,
                row,
            )
            sub.fb.run("agent-spawn", "wait", row.agent_id, "--json")  # its session ends
            reconcile(root, options)
            with Store.open(root) as store:
                row = store.get_run(run_id)
            assert row is not None
        reconcile(root, options)  # teardown retries and the outbox
        with Store.open(root) as store:
            row = store.get_run(run_id)
        assert row is not None
        if prompt_files_left(root, run_id):
            problems.append(f"{label}#{nth}: prompt files left {prompt_files_left(root, run_id)}")
        if row.state not in ("done", "failed"):
            problems.append(f"{label}#{nth}: not terminal ({row.state}, {row.phase})")
            continue
        if row.agent_id is not None and agent_status(sub, row.agent_id) in LIVE:
            problems.append(f"{label}#{nth}: terminal with a live agent")
        if row.agent_id is not None and agent_status(sub, row.agent_id) != "torn_down":
            problems.append(
                f"{label}#{nth}: agent not torn down ({agent_status(sub, row.agent_id)})"
            )
        events = events_of(root, run_id)
        if [e["hook"] for e in events] != ["post-run"] or not events[0]["delivered"]:
            problems.append(f"{label}#{nth}: events {events}")
            continue
        if hook_lines(hook_out) != [events[0]["event_id"]]:
            problems.append(f"{label}#{nth}: deliveries {hook_lines(hook_out)}")
        if len(audit_with_event(root, events[0]["event_id"])) != 1:  # the one closing record
            problems.append(f"{label}#{nth}: audit records of the transition")
        if label in ("agent-spawn launch",) and row.state != "failed":
            problems.append(f"{label}#{nth}: a run killed before its launch cannot be done")
    assert problems == []


def _later() -> dt.datetime:
    """The launch window of a launcher whose PID was never stored (120 s) has passed."""
    return dt.datetime.now(dt.UTC) + dt.timedelta(seconds=200)


def test_a_runner_killed_after_the_launcher_started_the_agent_adopts_it_from_launch_json(
    world: World,
) -> None:
    done = DoneWorld(world)
    crash_after(world, "agent-spawn", "launch")  # started, answered, never stored by the runner
    with pytest.raises(Crash):
        world.run(flag_hooks=done.flag_hooks)
    run = world.only_run()
    run_id = run.run_id
    assert (run.state, run.phase, run.agent_id) == ("running", "session", None)
    assert (world.root / "runs" / run_id / "launch.json").is_file()
    assert len(world.fb.calls("agent-spawn", "launch")) == 1
    kill_runner(world.root, run_id)
    leave_prompt_files(world.root, run_id)

    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=_later)
    changes = reconcile(world.root, options).changes
    assert [c.kind for c in changes][:1] == ["agent_adopted"]
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and row.state == "running" and row.agent_id is not None
    assert agent_status(world, row.agent_id) in LIVE  # never terminal with a live agent
    # adopted from the launcher's own file: no lookup of the agents by their labels
    assert world.fb.calls("agent-spawn", "list") == []

    world.fb.run("agent-spawn", "wait", row.agent_id, "--json")  # its session ends
    reconcile(world.root, options)
    reconcile(world.root, options)
    with Store.open(world.root) as store:
        final = store.get_run(run_id)
    assert final is not None and (final.state, final.reason) == ("done", None)
    assert agent_status(world, row.agent_id) == "torn_down"
    assert len(world.fb.calls("agent-spawn", "launch")) == 1  # never launched twice
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]
    assert prompt_files_left(world.root, run_id) == []


def test_a_run_killed_at_the_launch_moment_is_left_alone_for_120_seconds_and_then_repaired(
    world: World,
) -> None:
    done = DoneWorld(world)
    on_call(world, "agent-spawn", "launch")  # launch_started_at is stored, no launcher PID yet
    with pytest.raises(Crash):
        world.run(flag_hooks=done.flag_hooks)
    world.router.on_run = None
    run = world.only_run()
    run_id = run.run_id
    assert run.launch_started_at is not None and run.launcher_pid is None
    kill_runner(world.root, run_id)
    with Store.open(world.root) as store:
        before = store.get_run(run_id)

    def real() -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    inside = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=real)
    assert reconcile(world.root, inside).changes == []  # the launcher may still be starting
    with Store.open(world.root) as store:
        assert store.get_run(run_id) == before

    outside = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=_later)
    reconcile(world.root, outside)
    reconcile(world.root, outside)
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.reason, row.exit_code) == (
        "failed",
        "runner_lost",
        12,
    )
    assert row.agent_id is None and hook_lines(done.out) == [f"{run_id}-post-run-1"]


# -- the code run phase ---------------------------------------------------------------------------

CODE_CONFIG = f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n"


@pytest.fixture
def code_world(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """A world whose repo configures a code run, with a usable fake ``bwrap`` on ``PATH``."""
    world.fb.install_bwrap()
    monkeypatch.setenv("PATH", str(world.fb.bin))
    world.config_text = CODE_CONFIG
    return world


def _die_after_the_command_started(world: World) -> None:
    plain = world.router.start_command

    def started(argv: Any, **kw: Any) -> Any:
        handle = plain(argv, **kw)
        handle.stop(1.0)  # the child this test started: ended, then the runner dies
        raise Crash

    world.router.start_command = started  # type: ignore[method-assign]


def _leave_throwaway_of_a_killed_runner(world: World, run_id: str, *, record: bool) -> str:
    """What a ``SIGKILL`` leaves and the in-process crash cleaned up (``coderun`` removes the
    throwaway in its ``except BaseException``): the column and, once ``wtctl create`` returned,
    the active record and its directory."""
    records = world.fb.state().get("wtctl", {}).get("records", {})
    if not record:
        assert records == {}
        stored = throwaway.PENDING
    else:
        ((stored, rec),) = records.items()
        assert rec["state"] == "removed"  # the in-process cleanup ran
        world.fb.seed_state(
            {"wtctl": {"records": {stored: {"state": "active", "removed_at": None}}}}
        )
        os.makedirs(rec["path"], mode=0o700, exist_ok=True)
    poke(world.root, run_id, throwaway_id=stored)
    return stored


# where it dies, whether the record exists by then, whether its id was stored in the row
CODE_POINTS = {
    "before-wtctl-create": (lambda w: on_call(w, "wtctl", "create"), False),
    "after-wtctl-create": (lambda w: crash_after(w, "wtctl", "create"), True),
    "during-the-sandboxed-command": (_die_after_the_command_started, True),
}


@pytest.mark.parametrize("point", sorted(CODE_POINTS))
def test_a_runner_killed_in_the_code_run_phase_ends_runner_lost_and_the_throwaway_is_removed(
    code_world: World, point: str
) -> None:
    world = code_world
    done = DoneWorld(world)
    install, record = CODE_POINTS[point]
    install(world)
    with pytest.raises(Crash):
        world.run(flag_hooks=done.flag_hooks)
    world.router.on_run = None
    run = world.only_run()
    run_id = run.run_id
    assert (run.state, run.phase) == ("running", "code_run")
    assert len(world.fb.calls("wtctl", "create")) == (1 if record else 0)
    stored = _leave_throwaway_of_a_killed_runner(world, run_id, record=record)
    kill_runner(world.root, run_id)
    leave_prompt_files(world.root, run_id)

    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=_later)
    changes = reconcile(world.root, options).changes + reconcile(world.root, options).changes
    kinds = [c.kind for c in changes]
    assert (
        "runner_lost" in kinds and "throwaway_removed" in kinds and "throwaway_leaked" not in kinds
    )
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.reason, row.exit_code) == (
        "failed",
        "runner_lost",
        12,
    )
    assert row.throwaway_id is None and "throwaway_leaked" not in row.warnings
    assert row.agent_id is None and world.fb.calls("agent-spawn", "launch") == []
    assert all(
        r["state"] == "removed"
        for r in world.fb.state().get("wtctl", {}).get("records", {}).values()
    )
    if record:
        assert not os.path.exists(world.fb.state()["wtctl"]["records"][stored]["path"])
    assert prompt_files_left(world.root, run_id) == []
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]


def test_a_throwaway_that_cannot_be_removed_after_the_kill_is_recorded_as_leaked(
    code_world: World,
) -> None:
    world = code_world
    done = DoneWorld(world)
    _die_after_the_command_started(world)
    with pytest.raises(Crash):
        world.run(flag_hooks=done.flag_hooks)
    run_id = world.only_run().run_id
    stored = _leave_throwaway_of_a_killed_runner(world, run_id, record=True)
    kill_runner(world.root, run_id)
    world.fb.use("wtctl", "remove_unlinked")  # wtctl cannot remove it: only its operator can

    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=_later)
    kinds = [c.kind for c in reconcile(world.root, options).changes]
    kinds += [c.kind for c in reconcile(world.root, options).changes]
    assert "throwaway_leaked" in kinds and "throwaway_removed" not in kinds
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.reason) == ("failed", "runner_lost")
    assert row.throwaway_id == stored and "throwaway_leaked" in row.warnings  # kept, not cleared
