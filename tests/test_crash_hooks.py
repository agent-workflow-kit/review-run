"""Duplicate delivery of the ``post-run`` hook, and its payload (issue #31).

Delivery is at least once, keyed on ``event_id``: a pass that finds the event delivered never runs
it again, whoever asks (the finalizer, another ``reconcile``, ``show``); a process that died
between the hook and the mark makes the next pass run it a second time with the same ``event_id``
and the same payload, and a third pass never; the audit record of the transition is appended once
either way. The payload of a finished run carries the session posture and the warning codes.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_run import finalize as fin
from review_run import hooks
from review_run.audit import AuditWriter, LogWriter
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import RECONCILE_LEASE, Store, lease_name
from tests.conftest import validate_against
from tests.crash_helpers import (
    PY_SHELL,
    Crash,
    DoneWorld,
    audit_with_event,
    events_of,
    hook_lines,
    leave_lease_of_dead_holder,
    leave_named_lease_of_dead_holder,
)
from tests.run_helpers import PY, World


def payload_cmd(out: Path) -> str:
    """One line per delivery: the event id and the whole payload as received."""
    return (
        "import json,sys;d=json.load(sys.stdin);"
        f"open({str(out)!r},'a').write(json.dumps([d['event_id'],d],sort_keys=True)+'\\n')"
    )


def finalize_once(world: World, run_id: str) -> Any:
    return fin.finalize_agent(
        world.root, run_id, fin.AgentFinalize(finalized_by="show", shell=PY_SHELL)
    )


def test_a_delivered_event_is_never_delivered_again_by_any_later_pass(world: World) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    assert finalize_once(world, run_id).state == "done"
    event_id = f"{run_id}-post-run-1"
    assert hook_lines(done.out) == [event_id]
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
    for _ in range(2):
        assert reconcile(world.root, options).changes == []
    assert finalize_once(world, run_id).state == "done"  # show or wait of a terminal run
    with Store.open(world.root) as store:
        assert (
            hooks.deliver_pending(
                store, AuditWriter(world.root), LogWriter(world.root), None, shell=PY_SHELL
            )
            == []
        )
    assert hook_lines(done.out) == [event_id]
    assert len(audit_with_event(world.root, event_id)) == 1


def test_a_process_killed_between_the_hook_and_the_mark_redelivers_the_same_event_once_more(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = DoneWorld(world)
    sink = world.tmp / "payloads.txt"
    run = world.run(no_wait=True, flag_hooks=(f"post-run={payload_cmd(sink)}",))
    run_id = run.run_id
    assert run.agent_id is not None
    world.fb.run("agent-spawn", "wait", run.agent_id, "--json")
    with monkeypatch.context() as mp:

        def die(self: Store, event_id: str, **kw: Any) -> None:
            if kw.get("delivered"):
                raise Crash

        mp.setattr(Store, "mark_event", die)
        with pytest.raises(Crash):
            finalize_once(world, run_id)
    event_id = f"{run_id}-post-run-1"
    assert len(sink.read_text().splitlines()) == 1  # delivered, not marked
    (event,) = events_of(world.root, run_id)
    assert event["delivered"] == 0
    # what a kill leaves that the in-process crash released: the event's, the run's and
    # reconcile's leases, held by an identity that is gone (taken over at once)
    leave_named_lease_of_dead_holder(world.root, hooks.event_lease_name(event_id))
    leave_named_lease_of_dead_holder(world.root, RECONCILE_LEASE)
    leave_lease_of_dead_holder(world.root, run_id)
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
    reconcile(world.root, options)
    reconcile(world.root, options)
    first, second = (json.loads(x) for x in sink.read_text().splitlines())
    assert first == second  # the same event id and the same payload byte for byte
    assert first[0] == event_id
    (event,) = events_of(world.root, run_id)
    assert (event["delivered"], event["audit_pending"]) == (1, 0)
    assert len(audit_with_event(world.root, event_id)) == 1  # the transition is audited once
    assert len(sink.read_text().splitlines()) == 2  # at least once, never a third time
    with Store.open(world.root) as store:  # all taken over and released again
        for name in (hooks.event_lease_name(event_id), RECONCILE_LEASE, lease_name(run_id)):
            assert store.lease_info(name) is None, name
    # the child's environment (the router passes ours on): the hook, the run and the event
    deliveries = [
        env
        for (argv, _stop, _grace), env in zip(world.router.stops, world.router.envs, strict=True)
        if argv[:2] == (PY, "-c")
    ]
    assert len(deliveries) == 2
    for env in deliveries:
        assert env is not None
        assert env["REVIEW_RUN_HOOK"] == "post-run" and env["REVIEW_RUN_ID"] == run_id
        assert env["REVIEW_RUN_EVENT_ID"] == event_id and env["REVIEW_RUN_OBJECT_TYPE"] == "run"


def test_the_post_run_payload_carries_the_session_posture_and_the_warning_codes(
    world: World,
) -> None:
    done = DoneWorld(world)
    sink = world.tmp / "payloads.txt"
    run = world.run(flag_hooks=(f"post-run={payload_cmd(sink)}",))
    assert run.state == "done"
    ((event_id, payload),) = (json.loads(x) for x in sink.read_text().splitlines())
    assert event_id == f"{run.run_id}-post-run-1"
    validate_against("hooks/post-run.json", payload)
    assert payload["session_sandbox"] == "required"
    assert isinstance(payload["tools_checked"], bool)
    assert isinstance(payload["tools_unexpected"], int)
    assert payload["warnings"] == list(run.warnings)
    assert done.out.exists() is False  # only the hook of this run's flags ran


def test_the_post_run_payload_carries_the_warning_codes_and_the_tools_check(world: World) -> None:
    DoneWorld(world)
    world.fb.use("claude-session", "init_extra_tools", extra=("WebFetch", "MARKER-TOOL"))
    sink = world.tmp / "payloads.txt"
    run = world.run(flag_hooks=(f"post-run={payload_cmd(sink)}",))
    assert run.state == "done"
    ((_, payload),) = (json.loads(x) for x in sink.read_text().splitlines())
    validate_against("hooks/post-run.json", payload)
    assert payload["warnings"] == ["tools_unexpected"] == list(run.warnings)
    assert payload["tools_checked"] is True
    assert payload["tools_unexpected"] == 2  # a count: no tool name travels in a payload
    assert payload["session_sandbox"] == "required"
    assert "MARKER-TOOL" not in json.dumps(payload)


def test_an_event_delivered_whose_audit_record_is_pending_is_audited_not_run_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook ran and was marked, the audit append of the transition had failed: the next
    pass appends the record (once) and never delivers the event again.

    Two redundant delivered guards back this (the filter in ``deliver_pending`` and the re-check
    in ``_deliver_event``); the test pins the pair and cannot tell them apart: removing either one
    alone stays green."""
    done = DoneWorld(world)
    run = world.run(no_wait=True, flag_hooks=done.flag_hooks)
    assert run.agent_id is not None
    world.fb.run("agent-spawn", "wait", run.agent_id, "--json")
    event_id = f"{run.run_id}-post-run-1"
    with monkeypatch.context() as mp:

        def failing(self: AuditWriter, events: Any) -> Any:
            raise OSError("the audit file is not writable")

        mp.setattr(AuditWriter, "append_events_report", failing)
        assert finalize_once(world, run.run_id).state == "done"
        (event,) = events_of(world.root, run.run_id)
        assert (event["delivered"], event["audit_pending"]) == (1, 1)
        # while the audit file stays unwritable the event is still listed as pending: a pass that
        # cannot flush it must not run its hook again (the pair of delivered guards of the outbox, not each one alone)
        for _ in range(2):
            with Store.open(world.root) as store, pytest.raises(OSError):
                hooks.deliver_pending(
                    store, AuditWriter(world.root), LogWriter(world.root), None, shell=PY_SHELL
                )
    assert hook_lines(done.out) == [event_id] and audit_with_event(world.root, event_id) == []

    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL)
    reconcile(world.root, options)
    assert reconcile(world.root, options).changes == []
    (event,) = events_of(world.root, run.run_id)
    assert (event["delivered"], event["audit_pending"]) == (1, 0)
    assert hook_lines(done.out) == [event_id]  # not run again
    assert len(audit_with_event(world.root, event_id)) == 1
