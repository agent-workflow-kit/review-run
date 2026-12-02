"""Shared pieces of the crash, race and lease tests (issue #31).

A crash here is a ``BaseException`` raised at a chosen point (no handler of the product may
swallow it), with the process's own ``finally`` blocks still running; the variants that leave a
lease behind put it back with a holder that is verifiably gone, the state a ``SIGKILL`` leaves.
Nothing here starts a process of its own, sleeps or touches the real state root, HOME or crontab:
the fake siblings, the state root and the clock are the test's.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from review_run import hooks, procid
from review_run.store import Store, lease_name
from tests.run_helpers import PY, World
from tests.test_cancel import dead_pid_identity
from tests.test_meta import artifact_text

__all__ = [
    "Crash",
    "DoneWorld",
    "FakeStoreClock",
    "agent_status",
    "audit_with_event",
    "dead_holder",
    "events_of",
    "hook_cmd",
    "hook_lines",
    "kill_runner",
    "leave_lease_of_dead_holder",
    "on_call",
    "poke",
]


class Crash(BaseException):
    """A process death between two steps."""


def hook_cmd(out: Path) -> str:
    """A ``post-run`` hook (python code for ``PY -c``): one line, the event id, per delivery."""
    return (
        "import json,sys;"
        f"open({str(out)!r},'a').write(json.load(sys.stdin)['event_id']+'\\n')"
    )


def hook_lines(out: Path) -> list[str]:
    return out.read_text().splitlines() if out.exists() else []


class DoneWorld:
    """A world whose agents end ``done`` with a valid artifact (the whole real pipeline)."""

    def __init__(self, world: World) -> None:
        self.world = world
        world.config()
        # the process guard refuses the real shell: a hook command (python code) of a finalizer
        # that uses the default shell (``show``, ``wait``, ``cancel``) runs under the interpreter
        router, plain = world.router, world.router.run

        def run(argv: Any, **kw: Any) -> Any:
            if tuple(argv[:2]) == tuple(hooks.SHELL):
                argv = [PY, "-c", *argv[2:]]
            return plain(argv, **kw)

        router.run = run  # type: ignore[method-assign]
        world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
        self.out = world.tmp / "post-run-deliveries.txt"
        self.flag_hooks = (f"post-run={hook_cmd(self.out)}",)

    @property
    def config_path(self) -> Path:
        return self.world.tmp / "config.yaml"

    def parked(self) -> str:
        """A run left ``running`` in phase ``session`` whose agent has ended (parked)."""
        run = self.world.run(no_wait=True, flag_hooks=self.flag_hooks)
        assert (run.state, run.phase) == ("running", "session") and run.agent_id
        ended = self.world.fb.run("agent-spawn", "wait", run.agent_id, "--json")
        assert ended.returncode == 0, ended.stderr
        return run.run_id


def poke(root: Path, run_id: str, **columns: object) -> None:
    sets = ", ".join(f"{name} = ?" for name in columns)
    with Store.open(root) as store, store.transaction() as conn:
        conn.execute(f"UPDATE runs SET {sets} WHERE run_id = ?", (*columns.values(), run_id))  # noqa: S608


def kill_runner(root: Path, run_id: str) -> None:
    """The runner is gone (what a ``SIGKILL`` of it leaves: its PID and start no longer match)."""
    pid, start = dead_pid_identity()
    poke(root, run_id, runner_pid=pid, runner_start=start)


def dead_holder() -> procid.ProcIdentity:
    return procid.ProcIdentity(*dead_pid_identity())


def leave_lease_of_dead_holder(root: Path, run_id: str) -> None:
    """A process killed while it held the run's lease leaves it held by an identity that is gone."""
    with Store.open(root) as store:
        assert store.lease_info(lease_name(run_id)) is None  # the in-process crash released it
        assert store.acquire_lease(lease_name(run_id), holder=dead_holder()) is not None


def agent_status(world: World, agent_id: str) -> str:
    return str(world.fb.state()["agents"][agent_id]["status"])


def events_of(root: Path, run_id: str) -> list[dict[str, Any]]:
    with Store.open(root) as store:
        rows = store._conn.execute(  # pyright: ignore[reportPrivateUsage]
            "SELECT event_id, hook, delivered, audit_pending, attempts FROM events"
            " WHERE run_id = ? ORDER BY event_id",
            (run_id,),
        ).fetchall()
    keys = ("event_id", "hook", "delivered", "audit_pending", "attempts")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def audit_with_event(root: Path, event_id: str) -> list[dict[str, Any]]:
    path = root / "audit.jsonl"
    if not path.exists():
        return []
    records = [json.loads(x) for x in path.read_text().splitlines()]
    return [r for r in records if r.get("event_id") == event_id]


def on_call(world: World, tool: str, command: str | None, *, nth: int = 1) -> None:
    """Raise ``Crash`` in front of the ``nth`` call of ``tool`` (``command`` as its first argument,
    or any) from now on: the process died after the previous call returned."""
    seen = 0

    def probe(argv: Any) -> None:
        nonlocal seen
        if not str(argv[0]).endswith(tool):
            return
        if command is not None and argv[1:2] != [command]:
            return
        seen += 1
        if seen == nth:
            raise Crash

    world.router.on_run = probe


class FakeStoreClock:
    """A settable wall clock for the store (the lease expiry), never sleeping."""

    def __init__(self) -> None:
        self.now = dt.datetime.now(dt.UTC)

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += dt.timedelta(seconds=seconds)


def install_store_clock(monkeypatch: Any, clock: Callable[[], dt.datetime]) -> None:
    """Every ``Store.open`` of the product (finalize, reconcile, keepers) reads ``clock``."""
    real = Store.open

    def opened(root: Any, **kw: Any) -> Store:
        kw.setdefault("now", clock)
        return real(root, **kw)

    monkeypatch.setattr(Store, "open", staticmethod(opened))


PY_SHELL = (PY, "-c")
