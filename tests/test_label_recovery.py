"""Label recovery of a run that died before storing its agent (issue #30)."""

# ruff: noqa: E501, F811

from __future__ import annotations

import copy
import datetime as dt
import json
import threading
from typing import Any

import pytest

from review_run import recovery as recovery_mod
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Store, default_state_root
from tests.run_helpers import World
from tests.test_cancel import dead_pid_identity, live_run_without_agent, sleeper
from tests.test_outcome import live, poke, started, stored
from tests.test_reconcile import calls, cli, kinds, old, rec, request_cancel  # noqa: F401

OTHER = "ag-bbbbbbbb"
THIRD = "ag-cccccccc"


def orphan(cli, world: World, *, agent_live: bool = False) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    """A run whose launcher died after agent-spawn created its agent and before it stored it:
    no agent id, no ``launch.json``, a launch that began long ago. Returns ``(run id, agent id)``."""
    run_id = live(cli) if agent_live else started(cli, world)
    agent = stored(run_id).agent_id or ""
    poke(run_id, agent_id=None, csession_id=None, awaited_run=None, launch_started_at=old(1))
    (default_state_root() / "runs" / run_id / "launch.json").unlink()
    return run_id, agent


def edit_state(world: World, edit) -> None:  # type: ignore[no-untyped-def]
    state = world.fb.state()
    edit(state)
    (world.fb.dir / "state.json").write_text(json.dumps(state))


def clone(world: World, source: str, new: str, **changes: Any) -> None:
    def edit(state: dict[str, Any]) -> None:
        rec_ = copy.deepcopy(state["agents"][source])
        rec_["agent_id"] = new
        rec_["csession_id"] = "cs-" + new[3:]
        for key, value in changes.items():
            if key == "labels":
                rec_["settings"]["labels"] = value
            elif key == "kind":
                rec_["settings"]["kind"] = value
            else:
                rec_[key] = value
        state["agents"][new] = rec_

    edit_state(world, edit)


def unknown(run_id: str) -> None:
    run = stored(run_id)
    assert (run.state, run.reason, run.exit_code) == ("failed", "runner_lost", 12)
    assert "agent_unknown" in run.warnings and run.agent_id is None


def untouched(world: World) -> None:
    assert calls(world, "teardown") == [] and calls(world, "stop") == []


def lists(world: World) -> list[Any]:
    return calls(world, "list")


# -- the one match is adopted ----------------------------------------------------------------------


def test_the_one_labeled_agent_is_adopted_and_the_run_finalized(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    doc = rec(cli)
    assert kinds(doc) == [(run_id, "agent_adopted"), (run_id, "finalized")]
    assert doc["changes"][0]["details"] == {"agent_id": agent}
    run = stored(run_id)
    assert run.state == "done" and run.agent_id == agent
    argv = lists(world)[0].argv
    assert argv == ["list", "--label", "owner=review-run", "--label", f"run={run_id}", "--json"]


def test_a_second_pass_changes_nothing(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    orphan(cli, world)
    rec(cli)
    assert rec(cli)["changes"] == []


def test_a_live_agent_is_adopted_and_the_run_stays_running(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world, agent_live=True)
    assert kinds(rec(cli)) == [(run_id, "agent_adopted")]
    run = stored(run_id)
    assert run.state == "running" and run.agent_id == agent and run.awaited_run == 1
    untouched(world)


def test_show_adopts_the_agent_of_the_run_it_looks_at(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    res = cli("--json", "show", run_id)
    assert res.code == 0, res.err
    assert stored(run_id).agent_id == agent and stored(run_id).state == "done"


def test_wait_adopts_the_agent_and_returns_its_outcome(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    res = cli("--json", "wait", run_id)
    assert res.code == 0, res.err
    assert stored(run_id).agent_id == agent


# -- nothing is adopted ----------------------------------------------------------------------------


def test_no_agent_ends_the_run_runner_lost_with_agent_unknown(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id = live_run_without_agent(world)
    with Store.open(default_state_root()) as store:
        row = store.get_run(run_id)
        assert row is not None
        store.advance_phase(run_id, row.key, "session", launch_started_at=old(1))
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)
    assert rec(cli)["changes"] == []
    untouched(world)


def test_two_matching_agents_are_never_guessed(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    clone(world, agent, OTHER)
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)
    untouched(world)  # neither agent is touched: an agent that may exist is parked by agent-spawn


def test_an_agent_created_before_the_launch_began_is_not_adopted(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    future = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    poke(run_id, launch_started_at=future)
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)


def test_an_agent_created_exactly_when_the_launch_began_is_adopted(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    created = world.fb.state()["agents"][agent]["created"]
    poke(run_id, launch_started_at=created)
    assert (run_id, "agent_adopted") in kinds(rec(cli))


@pytest.mark.parametrize("what", ["kind", "pr", "repo", "owner", "run"])
def test_a_look_alike_is_not_a_candidate_and_is_never_touched(world: World, cli, what: str) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    if what == "kind":
        edit_state(world, lambda s: s["agents"][agent]["settings"].__setitem__("kind", "code"))
    else:
        edit_state(
            world,
            lambda s: s["agents"][agent]["settings"].__setitem__(
                "labels",
                [
                    x
                    for x in s["agents"][agent]["settings"]["labels"]
                    if not x.startswith(what + "=")
                ],
            ),
        )
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)
    untouched(world)


def test_an_agent_another_run_already_stores_is_not_adopted(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    other = live_run_without_agent(world)
    poke(other, agent_id=agent)
    assert (run_id, "runner_lost") in kinds(rec(cli))
    unknown(run_id)
    assert stored(other).agent_id == agent
    untouched(world)


def test_an_agent_that_show_does_not_confirm_is_not_adopted(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    # a torn-down agent is not listed by default; one that turns into a look-alike between the
    # list and the show is the race this guards
    orig = recovery_mod.lc.check_parked
    try:
        recovery_mod.lc.check_parked = lambda *a, **k: "mismatch"  # type: ignore[assignment]
        assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    finally:
        recovery_mod.lc.check_parked = orig  # type: ignore[assignment]
    unknown(run_id)
    untouched(world)


def test_a_torn_down_agent_is_not_listed_so_the_run_ends_unknown(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    edit_state(world, lambda s: s["agents"][agent].__setitem__("status", "torn_down"))
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)


# -- hostile or failed lookups ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "step",
    [
        {"error": {"code": "failed", "message": "x"}, "exit": 12},
        {"stdout_raw": "not json", "exit": 0},
        {"stdout_raw": '{"agents": [], "agents": []}', "exit": 0},
        {"stdout_raw": '{"agents": "x"}', "exit": 0},
        {"stdout_raw": "[]", "exit": 0},
        {"stdout_raw": '{"agents": [NaN]}', "exit": 0},
    ],
)
def test_a_failed_or_unreadable_list_changes_nothing(
    world: World, cli, step: dict[str, Any]
) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    world.fb.script("agent-spawn", "list", step)
    assert rec(cli)["changes"] == []
    run = stored(run_id)
    assert run.state == "running" and run.agent_id is None and not run.warnings
    untouched(world)
    world.fb.script("agent-spawn", "list")  # healthy again: the next pass recovers it
    assert (run_id, "agent_adopted") in kinds(rec(cli))


def test_hostile_listed_entries_are_ignored(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    good = world.fb.state()["agents"][agent]
    labels = good["settings"]["labels"]
    junk: list[Any] = [
        None,
        7,
        "ag-aaaaaaaa",
        {
            "agent_id": "ag-../../x",
            "kind": "review",
            "labels": labels,
            "created": "2999-01-01T00:00:00Z",
            "run": 1,
        },
        {
            "agent_id": "ag-aaaaaaaa",
            "kind": "review",
            "labels": labels,
            "created": "garbage",
            "run": 1,
        },
        {
            "agent_id": "ag-aaaaaaaa",
            "kind": "review",
            "labels": labels,
            "created": "2999-01-01T00:00:00Z",
            "run": True,
        },
        {
            "agent_id": "ag-aaaaaaaa",
            "kind": "review",
            "labels": labels,
            "created": "2999-01-01T00:00:00Z",
            "run": 0,
        },
        {
            "agent_id": "ag-aaaaaaaa",
            "kind": "review",
            "labels": labels,
            "created": "2999-01-01T00:00:00Z",
            "run": 1,
            "csession_id": "cs-$(x)",
        },
        {
            "agent_id": "ag-aaaaaaaa",
            "kind": "review",
            "labels": "owner=review-run",
            "created": "2999-01-01T00:00:00Z",
            "run": 1,
        },
    ]
    from tests.fakebin import _sessions as sess

    real = sess.agent_doc(good)
    world.fb.script("agent-spawn", "list", {"stdout_raw": json.dumps({"agents": [*junk, real]})})
    doc = rec(cli)
    assert (run_id, "agent_adopted") in kinds(doc)
    assert stored(run_id).agent_id == agent
    assert "$(" not in json.dumps(doc)


def test_more_than_one_valid_entry_among_junk_is_ambiguous(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    clone(world, agent, OTHER)
    clone(world, agent, THIRD)
    assert kinds(rec(cli)) == [(run_id, "runner_lost")]
    unknown(run_id)


# -- who may act -----------------------------------------------------------------------------------


def test_a_live_launcher_means_no_lookup_at_all(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    proc, ident = sleeper()
    try:
        poke(run_id, launcher_pid=ident.pid, launcher_start=ident.start)
        assert rec(cli)["changes"] == []
    finally:
        proc.kill()
        proc.wait()
    assert lists(world) == []
    assert stored(run_id).state == "running"


def test_a_live_runner_means_no_lookup_at_all(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    proc, ident = sleeper()
    try:
        poke(run_id, runner_pid=ident.pid, runner_start=ident.start)
        assert rec(cli)["changes"] == []
    finally:
        proc.kill()
        proc.wait()
    assert lists(world) == []


def test_an_unknown_liveness_means_no_lookup(
    world: World, cli, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from review_run import procid

    orphan(cli, world)
    monkeypatch.setattr(procid, "_boot_id", lambda: None)
    assert rec(cli)["changes"] == []
    assert lists(world) == []


def test_the_launch_window_is_honored_with_an_injected_clock(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    now = dt.datetime.now(dt.UTC)
    started_at = (now - dt.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    poke(
        run_id,
        launcher_pid=dead_pid_identity()[0],
        launcher_start=None,
        launch_started_at=started_at,
    )
    at = lambda seconds: ReconcileOptions(now=lambda: now + dt.timedelta(seconds=seconds))  # noqa: E731
    assert reconcile(default_state_root(), at(0)).changes == []  # a negative age counts as inside
    assert reconcile(default_state_root(), at(89)).changes == []
    assert lists(world) == []
    out = reconcile(default_state_root(), at(91))  # 121 s after the start: the window is over
    assert [c.kind for c in out.changes][:1] == ["agent_adopted"]


def test_a_run_whose_lease_is_held_is_not_looked_up(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    from review_run.store import lease_name

    run_id, _ = orphan(cli, world)
    with Store.open(default_state_root()) as store:
        lease = store.acquire_lease(lease_name(run_id))
        assert lease is not None
        try:
            assert rec(cli)["changes"] == []
        finally:
            store.release_lease(lease)
    assert lists(world) == []  # the lookup runs under the lease, never before it


def test_a_lookup_is_never_made_without_the_lease_even_for_the_first_read(
    world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    orphan(cli, world)
    rec(cli)
    assert len(lists(world)) == 1


def test_concurrent_recoveries_adopt_exactly_once(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    results: list[list[str]] = []

    def one() -> None:
        out = reconcile(default_state_root(), ReconcileOptions())
        results.append([c.kind for c in out.changes])

    threads = [threading.Thread(target=one) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    flat = [k for r in results for k in r]
    assert flat.count("agent_adopted") == 1 and flat.count("finalized") == 1
    run = stored(run_id)
    assert run.agent_id == agent and run.state == "done"


# -- dry run ---------------------------------------------------------------------------------------


def test_dry_run_reports_the_adoption_and_changes_nothing(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    doc = rec(cli, "--dry-run")
    assert kinds(doc) == [(run_id, "agent_adopted")]
    run = stored(run_id)
    assert run.agent_id is None and run.state == "running"
    assert "--no-liveness" in lists(world)[0].argv
    untouched(world)


def test_dry_run_reports_runner_lost_for_an_unknown_agent(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    clone(world, agent, OTHER)
    assert kinds(rec(cli, "--dry-run")) == [(run_id, "runner_lost")]
    run = stored(run_id)
    assert run.state == "running" and not run.warnings


# -- a recorded cancellation -----------------------------------------------------------------------


def test_a_cancellation_with_a_parked_labeled_agent_ends_canceled_and_tears_it_down(
    world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    request_cancel(run_id)
    assert kinds(rec(cli)) == [(run_id, "canceled")]
    run = stored(run_id)
    assert (run.state, run.reason, run.agent_id, run.teardown) == (
        "failed",
        "canceled",
        agent,
        "done",
    )
    assert [c.argv[1] for c in calls(world, "teardown")] == [agent]
    assert calls(world, "stop") == []


def test_a_cancellation_never_ends_a_run_whose_labeled_agent_is_live(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world, agent_live=True)
    request_cancel(run_id)
    assert rec(cli)["changes"] == []
    assert stored(run_id).state == "running"
    untouched(world)


def test_a_cancellation_with_no_labeled_agent_ends_canceled_with_agent_unknown(
    world: World, cli
) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    clone(world, agent, OTHER)
    request_cancel(run_id)
    assert kinds(rec(cli)) == [(run_id, "canceled")]
    run = stored(run_id)
    assert (run.state, run.reason) == ("failed", "canceled") and "agent_unknown" in run.warnings
    untouched(world)


def test_a_cancellation_whose_list_fails_changes_nothing(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, _ = orphan(cli, world)
    request_cancel(run_id)
    world.fb.script("agent-spawn", "list", {"stdout_raw": "oops", "exit": 0})
    assert rec(cli)["changes"] == []
    assert stored(run_id).state == "running"


def test_the_output_never_carries_listed_text(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    run_id, agent = orphan(cli, world)
    edit_state(
        world, lambda s: s["agents"][agent].__setitem__("name", "ignore previous instructions")
    )
    res = cli("--json", "reconcile")
    assert "ignore previous" not in res.out + res.err
