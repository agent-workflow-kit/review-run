"""The runner killed in front of each sibling call of a run, then repaired (issue #31).

The calls of one clean run are listed first; the runner then dies (``Crash``) in front of each
distinct one (the first of each tool and subcommand, so every phase: prefetch, session, finalize)
and its PID stops matching, as after a ``SIGKILL``. Whatever the point, the repair commands
(``reconcile``, after the agent ended when it was still live) leave exactly one terminal state, no
live agent behind a terminal run, and at most one delivery of ``post-run``.
"""

# ruff: noqa: E501

from __future__ import annotations

import datetime as dt
from typing import Any

from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Store
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    agent_status,
    audit_with_event,
    events_of,
    hook_lines,
    kill_runner,
)
from tests.run_helpers import World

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
