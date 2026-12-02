"""Shared pieces of the crash, race and lease tests (issue #31).

A crash here is a ``BaseException`` raised at a chosen point (no handler of the product may
swallow it). It is not a ``SIGKILL``: the process's own ``finally`` and ``except BaseException``
cleanup still runs (leases released, prompt files removed, a throwaway removed, an audit pair
closed). Where a real kill would leave something behind, the test puts that state back by hand
after the crash: a lease held by an identity that is gone (``leave_lease_of_dead_holder``), the
runner's PID that no longer matches (``kill_runner``), prompt files (``leave_prompt_files``).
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
from review_run.audit import Caller
from review_run.cancel import CancelOptions
from review_run.resume import ResumeOptions, resume_run
from review_run.store import Store, lease_name
from tests.run_helpers import CALLER, PY, World
from tests.test_cancel import dead_pid_identity
from tests.test_meta import artifact_text

__all__ = [
    "ALICE",
    "BOB",
    "Crash",
    "DoneWorld",
    "FakeStoreClock",
    "agent_status",
    "audit_with_event",
    "cancel_options",
    "dead_holder",
    "events_of",
    "hook_cmd",
    "crash_after",
    "escalated_run",
    "hook_lines",
    "kill_runner",
    "leave_lease_of_dead_holder",
    "leave_named_lease_of_dead_holder",
    "leave_prompt_files",
    "on_call",
    "poke",
    "prompt_files_left",
    "resume_with_answer",
]


class Crash(BaseException):
    """A process death between two steps."""


ALICE = Caller("human:alice", "flag", False, (), ())
BOB = Caller("human:bob", "flag", False, (), ())


def cancel_options(done: DoneWorld, caller: Caller) -> CancelOptions:
    def never(ident: Any) -> None:
        raise AssertionError("no process is signaled in these tests")

    return CancelOptions(caller, config_path=done.config_path, shell=PY_SHELL, kill=never)


def hook_cmd(out: Path) -> str:
    """A ``post-run`` hook (python code for ``PY -c``): one line, the event id, per delivery."""
    return f"import json,sys;open({str(out)!r},'a').write(json.load(sys.stdin)['event_id']+'\\n')"


def hook_lines(out: Path) -> list[str]:
    return out.read_text().splitlines() if out.exists() else []


class DoneWorld:
    """A world whose agents end ``done`` with a valid artifact (the whole real pipeline)."""

    def __init__(self, world: World, *, config_hook: bool = False) -> None:
        self.world = world
        self.out2 = world.tmp / "post-run-config-deliveries.txt"
        if config_hook:  # a ``hooks.post-run`` entry of the config, next to the flag's one
            world.config_text += (
                f"hooks:\n  post-run:\n    - cmd: {json.dumps(hook_cmd(self.out2))}\n"
            )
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
    def config_hooks(self) -> dict[str, Any]:
        """The ``hooks`` of the config as the acting process of a finalizer holds them."""
        return {"post-run": [{"cmd": hook_cmd(self.out2)}]}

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


def leave_named_lease_of_dead_holder(root: Path, name: str) -> None:
    """A process killed while it held the lease ``name`` leaves it held by a gone identity."""
    with Store.open(root) as store:
        assert store.lease_info(name) is None  # the in-process crash released it
        assert store.acquire_lease(name, holder=dead_holder()) is not None


def leave_lease_of_dead_holder(root: Path, run_id: str) -> None:
    """The run's lease, as a killed finalizer, runner or canceler leaves it."""
    leave_named_lease_of_dead_holder(root, lease_name(run_id))


def leave_prompt_files(root: Path, run_id: str) -> None:
    """``prompt.md`` and ``inputs/`` (the prompt or the resume answer) in the run directory: what
    a killed runner leaves, since the ``finally`` that removes them never ran."""
    run_dir = root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "prompt.md").write_text("an untrusted prompt")
    (run_dir / "inputs").mkdir(exist_ok=True)
    (run_dir / "inputs" / "x").write_text("an untrusted input")


def prompt_files_left(root: Path, run_id: str) -> list[str]:
    run_dir = root / "runs" / run_id
    return [n for n in ("prompt.md", "inputs") if (run_dir / n).exists()]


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


def crash_after(world: World, tool: str, command: str, *, nth: int = 1) -> None:
    """Raise ``Crash`` right after the ``nth`` call of ``tool command`` returned: the sibling did
    its work and the process died before it could store or act on the answer."""
    plain = world.router.run
    seen = 0

    def run(argv: Any, **kw: Any) -> Any:
        nonlocal seen
        done = plain(argv, **kw)
        if str(argv[0]).endswith(tool) and argv[1:2] == [command]:
            seen += 1
            if seen == nth:
                raise Crash
        return done

    world.router.run = run  # type: ignore[method-assign]


def escalated_run(world: World, done: DoneWorld) -> tuple[str, Path]:
    """A run escalated ``needs_input`` (its first ``post-escalate`` hook delivered), and the fake
    agent set to finish ``done`` once it is resumed."""
    escalations = world.tmp / "post-escalate-deliveries.txt"
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    run = world.run(flag_hooks=(*done.flag_hooks, f"post-escalate={hook_cmd(escalations)}"))
    assert run.state == "escalated"
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", artifact_text=artifact_text())
    return run.run_id, escalations


def resume_with_answer(world: World, done: DoneWorld, run_id: str) -> Any:
    answer = world.tmp / "answer.txt"
    answer.write_text("the answer")
    opts = ResumeOptions(
        caller=CALLER, sleep=world.sleeps.append, shell=PY_SHELL, config_path=done.config_path
    )
    return resume_run(world.root, run_id, str(answer), opts)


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
