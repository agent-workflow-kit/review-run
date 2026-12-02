"""A finalizer that stops renewing loses the run's lease after 5 minutes (issue #31).

No test sleeps for a fixed time: the injected clock (``install_store_clock``) drives expiry, and the
keeper test polls for at most 10 s per condition and stops its thread in a ``finally``. The "holder" is this
live process, so the liveness rule does not free the lease early; only the expiry does. Another
finalizer (``show``/``wait``'s ``finalize_agent``, or ``reconcile``) does not wait for the lease,
changes nothing before 5 minutes without renewal and takes over after; the stale holder then
cannot renew, end the run or deliver anything.
"""

# ruff: noqa: E501

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from review_run import finalize as fin
from review_run.errors import ReviewRunError
from review_run.keeper import LeaseKeeper
from review_run.reconcile import ReconcileOptions, reconcile
from review_run.store import Expect, LeaseLostError, Store, lease_name
from tests.crash_helpers import (
    PY_SHELL,
    DoneWorld,
    FakeStoreClock,
    events_of,
    hook_lines,
    install_store_clock,
)
from tests.run_helpers import World


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeStoreClock:
    clock = FakeStoreClock()
    install_store_clock(monkeypatch, clock)
    return clock


def finalize(world: World, run_id: str) -> Any:
    return fin.finalize_agent(
        world.root, run_id, fin.AgentFinalize(finalized_by="wait", shell=PY_SHELL)
    )


@pytest.mark.parametrize("taker", ["finalize_agent", "reconcile"])
def test_a_holder_that_stops_renewing_loses_the_lease_after_five_minutes(
    world: World, clock: FakeStoreClock, taker: str
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    name = lease_name(run_id)
    options = ReconcileOptions(config_path=done.config_path, shell=PY_SHELL, now=clock)

    def attempt() -> None:
        if taker == "finalize_agent":
            finalize(world, run_id)
        else:
            reconcile(world.root, options)

    with Store.open(world.root) as store:
        stale = store.acquire_lease(name)  # a finalizer that then hangs: it never renews
        assert stale is not None
        for step in (0, 120, 179):  # 0, 120 and 299 s since the last renewal
            clock.advance(step)
            attempt()  # does not wait, takes nothing, changes nothing
            row = store.get_run(run_id)
            assert row is not None and (row.state, row.phase) == ("running", "session")
            assert store.lease_info(name) is not None
        assert world.fb.calls("agent-spawn", "teardown") == []
        assert hook_lines(done.out) == []

        clock.advance(2)  # 301 s without a renewal: the lease is lost
        attempt()
        row = store.get_run(run_id)
        assert row is not None and (row.state, row.teardown) == ("done", "done")
        assert hook_lines(done.out) == [f"{run_id}-post-run-1"]
        assert len(world.fb.calls("agent-spawn", "teardown")) == 1

        # the old holder wakes up: it learns it lost the lease and can write nothing
        assert store.renew_lease(stale) is None
        before = events_of(world.root, run_id)
        with pytest.raises(LeaseLostError):
            store.end_run(
                run_id,
                Expect("running", "finalize", 1),
                lease=stale,
                state="failed",
                reason="internal",
                exit_code=12,
            )
        assert events_of(world.root, run_id) == before
        again = store.get_run(run_id)
        assert again is not None and (again.state, again.reason) == ("done", None)


def test_a_holder_that_keeps_renewing_keeps_the_lease(world: World, clock: FakeStoreClock) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    with Store.open(world.root) as store:
        lease = store.acquire_lease(lease_name(run_id))
        assert lease is not None
        for _ in range(10):  # 10 minutes in steps of the 60 s renewal interval
            clock.advance(60)
            renewed = store.renew_lease(lease)
            assert renewed is not None
            lease = renewed
            row = finalize(world, run_id)
            assert row.state == "running"
        assert hook_lines(done.out) == []


def test_the_waiter_of_a_held_lease_is_told_the_stored_row_not_an_error(
    world: World, clock: FakeStoreClock
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    with Store.open(world.root) as store:
        assert store.acquire_lease(lease_name(run_id)) is not None
        try:
            row = finalize(world, run_id)
        except ReviewRunError as exc:  # pragma: no cover - the failure this test pins
            pytest.fail(f"a held lease must not raise: {exc}")
        assert row.state == "running"


def test_a_stale_holder_can_neither_begin_the_finalize_phase_nor_record_a_teardown(
    world: World, clock: FakeStoreClock
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    name = lease_name(run_id)
    with Store.open(world.root) as store:
        stale = store.acquire_lease(name)
        assert stale is not None
        clock.advance(301)  # not renewed: another finalizer takes the lease over
        taker = store.acquire_lease(name)
        assert taker is not None and taker.token != stale.token
        before = store.get_run(run_id)
        assert before is not None
        with pytest.raises(LeaseLostError):
            store.begin_finalize(run_id, before.key, lease=stale)
        with pytest.raises(LeaseLostError):
            store.set_teardown(run_id, "done", lease=stale)
        assert store.get_run(run_id) == before  # neither wrote anything
        assert store.begin_finalize(run_id, before.key, lease=taker) is True  # the holder can


def test_a_finalizer_whose_lease_is_lost_in_the_middle_stops_and_the_next_one_ends_the_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    keepers: list[LeaseKeeper] = []

    class Spy(LeaseKeeper):
        def __init__(self, *args: Any, **kw: Any) -> None:
            super().__init__(*args, **kw)
            keepers.append(self)

    monkeypatch.setattr(fin, "LeaseKeeper", Spy)

    def lose_the_lease(argv: Any) -> None:
        # the keeper learned, while the finalizer waited for the session check, that the lease
        # was taken over (its flag lags the database: the row is still ours)
        if str(argv[0]).endswith("claude-session") and list(argv[1:2]) == ["status"]:
            keepers[-1].lost.set()

    world.router.on_run = lose_the_lease
    with pytest.raises(ReviewRunError):
        finalize(world, run_id)
    world.router.on_run = None
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.phase) == ("running", "finalize")
    assert row.artifact_path is None and not (world.root / "runs" / run_id / "review.json").exists()
    assert hook_lines(done.out) == [] and world.fb.calls("agent-spawn", "teardown") == []

    reconcile(world.root, ReconcileOptions(config_path=done.config_path, shell=PY_SHELL))
    with Store.open(world.root) as store:
        row = store.get_run(run_id)
    assert row is not None and (row.state, row.teardown) == ("done", "done")
    assert hook_lines(done.out) == [f"{run_id}-post-run-1"]


def _wait_for(condition: Callable[[], bool], seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            return False
        threading.Event().wait(0.01)
    return True


def test_the_keeper_moves_the_expiry_while_the_finalizer_works_and_flags_a_takeover(
    world: World, clock: FakeStoreClock
) -> None:
    done = DoneWorld(world)
    run_id = done.parked()
    name = lease_name(run_id)
    with Store.open(world.root) as store:
        lease = store.acquire_lease(name)
        assert lease is not None
        first = store.lease_info(name)
        assert first is not None
        keeper = LeaseKeeper(world.root, lease, 0.01)  # a short interval, the injected clock
        keeper.start()
        try:
            clock.advance(120)  # two minutes of work in one call: the keeper renews meanwhile
            moved = _wait_for(
                lambda: (
                    (info := store.lease_info(name)) is not None
                    and info.expires_at > first.expires_at
                )
            )
            assert moved and not keeper.lost.is_set()
            with store.transaction() as conn:  # another process takes the lease over
                conn.execute("UPDATE leases SET token = 'taken' WHERE name = ?", (name,))
            assert _wait_for(keeper.lost.is_set)
        finally:
            keeper.stop()
