"""A finalizer that stops renewing loses the run's lease after 5 minutes (issue #31).

The store reads an injected clock (``install_store_clock``): nothing sleeps. The "holder" is this
live process, so the liveness rule does not free the lease early; only the expiry does. Another
finalizer (``show``/``wait``'s ``finalize_agent``, or ``reconcile``) does not wait for the lease,
changes nothing before 5 minutes without renewal and takes over after; the stale holder then
cannot renew, end the run or deliver anything.
"""

# ruff: noqa: E501

from __future__ import annotations

import pytest

from review_run import finalize as fin
from review_run.errors import ReviewRunError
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


def finalize(world: World, run_id: str) -> object:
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
            assert getattr(row, "state") == "running"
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
        assert getattr(row, "state") == "running"
