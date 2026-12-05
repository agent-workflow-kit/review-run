"""The supervisor of an unsandboxed code run on macOS (issue #156).

It is started by the gateway as a script (``python -I supervisor_darwin.py``), never imported by
the tool: it is the macOS counterpart of the Linux supervisor program embedded in ``gateway``,
which needs ``PR_SET_CHILD_SUBREAPER``, pidfds, ``PR_SET_PDEATHSIG`` and ``/proc``. macOS has none
of these, so this one uses what is portable:

* **Process group.** The command runs in the supervisor's own group (the supervisor leads its own
  session), so the runner's group kill and the guardian's reach every member that did not call
  ``setsid`` or ``setpgid``, even after the supervisor itself was killed. With ``session`` the
  command leads a group of its own; the supervisor sends that group to the guardian, which kills it
  too (the runner's fallback group kill only reaches the supervisor's group).
* **Process table samples.** ``ps`` is read every ``SAMPLE`` seconds and every process below the
  supervisor is recorded with its start time. A recorded process is still ours after it was
  re-parented to ``launchd`` (its parent ended), as long as the same pid still has the same start
  time; a process that is not in the table any more, or has another start time, is dropped.
* **A marker in the command's environment** (``RR_CODE_RUN``, a random token per run). ``ps -E``
  lists the environment of the user's own processes, so a process that was never sampled while it
  was a descendant (a double fork and ``setsid`` between two samples) is still found by the token
  it inherited. A command that clears its environment before it forks escapes this.
* **A guardian process.** macOS has no parent-death signal, so the supervisor forks a guardian
  (own session) that holds the read end of a pipe whose write end only the supervisor has. When the
  supervisor ends without saying ``done`` (SIGKILL, out of memory) the pipe reaches end of file and
  the guardian kills the supervisor's group and every recorded process, as the supervisor would.
  The supervisor itself watches its parent (the runner) and ends the command when it changes.

A signal goes only to a pid that was in a table read a moment before (never a guessed pid); the
window between that read and the signal is a few milliseconds (the table is always read after the
slower environment scan), and macOS hands out pids in sequence, so a reuse inside it is not a
practical case. What this cannot guarantee (residual risk, docs/interface.md, Residual risks): a
daemon that double-forks and calls ``setsid`` between two samples and clears its environment, or
one that cannot be signaled, is not found; one that is found and cannot be ended is reported as
``leaked``, and so is a final clean-up whose environment scan never succeeded.

Arguments: status fd, SIGTERM grace, the parent's pid, the flags (``limits`` and ``session``,
comma-separated, or ``-``; ``session`` starts the command in a session of its own and has this
process signal and track its group), then the command.
SIGTERM: SIGTERM to the group, SIGKILL for every recorded process after the grace; SIGUSR1: SIGKILL
at once. The status is ``{"code": n}`` or ``{"signal": n}``, plus ``"leaked": true`` when processes
remained after the bound. No dependencies beyond the standard library.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import resource
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

PS = "/bin/ps"
PS_ENV = {"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC"}
TABLE_ARGS = ("-A", "-ww", "-o", "pid=,ppid=,pgid=,stat=,lstart=")
# The environment of the user's own processes appended to the command column (macOS: ``-E``; the
# BSD form is what the procps ``ps`` of Linux understands, so the script can be tested there).
ENV_ARGS = (
    ("-A", "-ww", "-E", "-o", "pid=,command=")
    if sys.platform == "darwin"
    else ("ewwx", "-o", "pid=,command=")
)
MARKER = "RR_CODE_RUN"
SAMPLE = 0.1  # seconds between two reads of the process table
MARK_EVERY = 10  # samples between two environment scans (the scan is the dearer read)
ROUNDS = 100  # passes of the final clean-up
PAUSE = 0.1  # seconds between two passes
PS_TIMEOUT = 10.0  # the most one ``ps`` may take
END_BOUND = 10.0  # seconds, by the monotonic clock: the whole final clean-up (ps calls included)


@dataclass(frozen=True)
class Proc:
    ppid: int
    pgid: int
    start: str
    dead: bool  # a zombie: it ended, only its parent has not collected it


Table = dict[int, Proc]


def parse_table(text: str) -> Table:
    """The process table of ``ps -o pid=,ppid=,pgid=,stat=,lstart=`` (the start time is the rest of
    the line, whitespace folded). Lines that do not parse are skipped."""
    table: Table = {}
    for line in text.splitlines():
        parts = line.split(None, 4)
        if len(parts) != 5:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        table[pid] = Proc(ppid, pgid, " ".join(parts[4].split()), parts[3].startswith("Z"))
    return table


def marked_pids(text: str, token: str) -> set[int]:
    """The pids whose line of ``ps -o pid=,command=`` (environment appended) holds the marker."""
    pattern = re.compile(r"(?:^|\s)" + MARKER + "=" + re.escape(token) + r"(?:\s|$)")
    found: set[int] = set()
    for line in text.splitlines():
        head = line.split(None, 1)[0] if line.strip() else ""
        if head.isdigit() and pattern.search(line):
            found.add(int(head))
    return found


def _ps(args: Iterable[str], timeout: float = PS_TIMEOUT) -> tuple[int, str] | None:
    """Run ``ps``; its pid (which is in its own table) and its output, or ``None`` on a failure
    (or when ``timeout`` is used up)."""
    if timeout <= 0:
        return None
    try:
        proc = subprocess.Popen(
            [PS, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=PS_ENV,
            close_fds=True,
        )
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=min(timeout, PS_TIMEOUT))
    except subprocess.TimeoutExpired:
        proc.kill()  # the exact process started here
        proc.communicate()
        return None
    if proc.returncode != 0:
        return None
    return proc.pid, out.decode("utf-8", "replace")


def snapshot(timeout: float = PS_TIMEOUT) -> Table | None:
    """The process table without the ``ps`` that read it; ``None`` when it cannot be read."""
    got = _ps(TABLE_ARGS, timeout)
    if got is None:
        return None
    table = parse_table(got[1])
    table.pop(got[0], None)
    return table


def scan(token: str, timeout: float = PS_TIMEOUT) -> set[int] | None:
    """The pids that carry the run's marker; ``None`` when the environments cannot be read."""
    got = _ps(ENV_ARGS, timeout)
    if got is None:
        return None
    return marked_pids(got[1], token) - {got[0]}


def started_at(start: str) -> int | None:
    """Epoch seconds of a ``lstart`` value (the table is read with ``TZ=UTC``); ``None`` when it
    does not parse."""
    try:
        return calendar.timegm(time.strptime(start, "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def read_both(
    token: str,
    *,
    marked: bool,
    budget: float = PS_TIMEOUT,
    read_table: Callable[[float], Table | None] = snapshot,
    read_marked: Callable[[str, float], set[int] | None] = scan,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> tuple[Table | None, set[int] | None, float | None]:
    """One sample: the environment scan (given at most half of the budget, so a hanging scan cannot
    starve the table read), then the table. Returns the table, the marked pids (``None`` when not
    asked for or when the scan failed) and the wall-clock time the scan began (``None`` without
    a scan)."""
    end = clock() + budget
    found = None
    began = None
    if marked:
        began = wall()
        found = read_marked(token, min((end - clock()) / 2, PS_TIMEOUT))
    return read_table(end - clock()), found, began


def kill_pid(pid: int) -> None:
    if pid <= 1:
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class Tracker:
    """Every live process that belongs to the run, with its start time, kept across samples."""

    def __init__(self, me: int, group: int, exclude: Iterable[int] = ()) -> None:
        self.me = me
        self.groups = {group}
        self.exclude = set(exclude) | {me}
        self.known: dict[int, str] = {}

    def update(
        self, table: Table, marked: Iterable[int] = (), scan_start: float | None = None
    ) -> None:
        """Re-read what belongs to the run: the recorded processes that are still the same, the
        children of ``me`` and of every recorded process (walked down), the members of the group
        and the processes carrying the marker. The marker scan is older than the table, so a marked
        pid whose start time (one-second resolution) is later than ``scan_start``, the wall-clock
        time the scan began, is skipped: it can only be a pid reused since (the next scan sees it
        if it is really marked)."""
        live = {pid: p for pid, p in table.items() if not p.dead}
        known = {pid: s for pid, s in self.known.items() if pid in live and live[pid].start == s}
        kids: dict[int, list[int]] = {}
        for pid, p in live.items():
            kids.setdefault(p.ppid, []).append(pid)
        todo = [self.me, *known]

        def add(pid: int) -> None:
            if pid in live and pid not in self.exclude and pid not in known:
                known[pid] = live[pid].start
                todo.append(pid)

        floor = None if scan_start is None else int(scan_start)
        for pid in marked:
            if floor is not None and pid in live:
                born = started_at(live[pid].start)
                if born is None or born > floor:
                    continue
            add(pid)
        for pid, p in live.items():
            if p.pgid in self.groups:
                add(pid)
        while todo:
            for child in kids.get(todo.pop(), ()):
                add(child)
        self.known = known


def end_all(
    tracker: Tracker,
    token: str,
    *,
    rounds: int = ROUNDS,
    pause: float = PAUSE,
    bound: float = END_BOUND,
    read_table: Callable[[float], Table | None] = snapshot,
    read_marked: Callable[[str, float], set[int] | None] = scan,
    kill: Callable[[int], None] = kill_pid,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
) -> bool:
    """Kill everything that belongs to the run until nothing is left. ``True`` when a pass found
    nothing, its environment scan having succeeded; ``False`` when the bound (``bound`` seconds in
    all, ``ps`` calls included) or the rounds ran out first, or when the process table or the
    environment scan could not be read on a pass that found nothing. The scan is read before the
    table, so the table that identifies and kills is the newest; it is given at most half of the
    time that is left (and ``PS_TIMEOUT``), so a hanging scan leaves the table read and the kill
    pass their own share: a call whose time is not already spent always makes one."""
    end = clock() + bound
    for _ in range(rounds):
        if end - clock() <= 0:
            return False
        began = wall()
        marked = read_marked(token, min((end - clock()) / 2, PS_TIMEOUT))
        table = read_table(end - clock())
        if table is not None:
            tracker.update(table, marked or (), began)
            if not tracker.known and marked is not None:
                return True
            for pid in list(tracker.known):
                kill(pid)
        left = end - clock()
        if left <= 0:
            return False
        sleep(min(pause, left))
    return False


def record(token: str, known: dict[int, str], groups: Iterable[int]) -> str:
    """One lifeline record; ``groups`` (the command's own process group) only when there is one."""
    doc: dict[str, object] = {"token": token, "known": known}
    if groups:
        doc["groups"] = sorted(groups)
    return json.dumps(doc)


def valid_groups(groups: object, never: Iterable[int]) -> list[int]:
    """The process group ids of a record that may be signaled: ints above 1 (never 0, 1 or a
    negative one, never a bool) that are not one of ``never`` (the guardian's and the supervisor's
    own groups)."""
    if not isinstance(groups, list):
        return []
    skip = set(never)
    return [
        g
        for g in groups  # pyright: ignore[reportUnknownVariableType]
        if isinstance(g, int) and not isinstance(g, bool) and g > 1 and g not in skip
    ]


def guard(lifeline: int, supervisor: int) -> None:
    """The guardian (a forked process, never returns): reads the supervisor's records from the
    lifeline; on ``done`` it just ends, on end of file without it the supervisor is gone and the
    run is ended here."""
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGUSR1, signal.SIG_DFL)
    tracker = Tracker(supervisor, supervisor, exclude={os.getpid()})
    token = ""
    buf = b""
    while True:
        try:
            data = os.read(lifeline, 65536)
        except InterruptedError:
            continue
        except OSError:
            data = b""
        if not data:
            break
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line == b"done":
                os._exit(0)
            try:
                doc = json.loads(line)
                token = str(doc["token"])
                tracker.known = {int(k): str(v) for k, v in doc["known"].items()}
                tracker.groups |= set(
                    valid_groups(doc.get("groups"), {supervisor, os.getpid(), os.getpgrp()})
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    # The supervisor's group, and the command's own group when it leads one (``session``).
    for group in sorted(tracker.groups):
        if group > 1:
            try:
                os.killpg(group, signal.SIGKILL)
            except OSError:
                pass
    if token:
        end_all(tracker, token)
    os._exit(0)


def _tell(fd: int, text: str) -> None:
    """Write the whole record (a pipe may take less than asked: a large record, a signal)."""
    data = text.encode("utf-8") + b"\n"
    while data:
        try:
            written = os.write(fd, data)
        except InterruptedError:
            continue
        except OSError:
            return
        data = data[written:]


def main(argv: list[str]) -> None:
    fd, grace, parent, lim = int(argv[0]), float(argv[1]), int(argv[2]), argv[3]
    command = argv[4:]
    state: dict[str, str | None] = {"mode": None}

    def on_term(*_: object) -> None:
        state["mode"] = state["mode"] or "term"

    def on_kill(*_: object) -> None:
        state["mode"] = "kill"

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGUSR1, on_kill)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if os.getppid() != parent:
        os._exit(1)
    flags = set(lim.split(","))
    if "limits" in flags:
        for res, want in (
            (resource.RLIMIT_FSIZE, 256 << 20),
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_NOFILE, 1024),
        ):
            _, hard = resource.getrlimit(res)
            new = want if hard == resource.RLIM_INFINITY else min(hard, want)
            resource.setrlimit(res, (new, new))
    me = os.getpid()
    token = secrets.token_hex(8)
    lifeline_r, lifeline_w = os.pipe()
    guardian = os.fork()
    if guardian == 0:
        os.close(lifeline_w)
        os.close(fd)
        os.setsid()
        guard(lifeline_r, me)
    os.close(lifeline_r)
    # The token first, so that a supervisor killed before its first record still lets the guardian
    # find the run's processes by the marker.
    _tell(lifeline_w, record(token, {}, []))
    env = dict(os.environ)
    env[MARKER] = token
    try:
        # The command stays in this process's group: a group signal reaches it and its descendants
        # that did not leave the group, even from the runner after this process was killed.
        # With the ``session`` flag (the Seatbelt run) it leads a session of its own instead, so
        # that this process and the runner are "other" processes for its profile; this process
        # then signals that group itself, and the tracker follows it. The runner's fallback group
        # kill reaches only this process's group then, so the command's group is sent to the
        # guardian in the lifeline record, and the guardian kills it as well.
        proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            env=env,
            start_new_session="session" in flags,
        )
    except OSError:
        os.write(fd, b'{"code": 127}')
        _tell(lifeline_w, "done")
        os._exit(0)
    tracker = Tracker(me, me, exclude={guardian})
    own: list[int] = []
    if "session" in flags:
        tracker.groups.add(proc.pid)
        own = [proc.pid]
        # At once: the guardian can then end the command's group (the command is its leader) even
        # when this process is killed before its first sample.
        _tell(lifeline_w, record(token, {}, own))
    sent: dict[int, str] = {}

    def refresh(*, marked: bool) -> None:
        nonlocal sent
        # Both reads together stay within one bound; the table is read last (the identity check
        # and the kills use it), and a hanging scan cannot starve it.
        table, found, began = read_both(token, marked=marked)
        if table is None:
            return
        tracker.update(table, found or (), began)
        if tracker.known != sent:
            sent = dict(tracker.known)
            _tell(lifeline_w, record(token, sent, own))

    term_at: float | None = None
    next_sample, samples = 0.0, 0
    while proc.poll() is None:
        now = time.monotonic()
        if os.getppid() != parent:
            state["mode"] = "kill"
        if state["mode"] == "term" and term_at is None:
            try:
                os.killpg(me, signal.SIGTERM)  # this process handles it (on_term)
            except OSError:
                pass
            if "session" in flags:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)  # the command's own group
                except OSError:
                    pass
            term_at = time.monotonic()  # the grace starts when the signal was sent
            now = term_at
            refresh(marked=True)
        if term_at is not None and now - term_at >= grace:
            state["mode"] = "kill"
        if state["mode"] == "kill":
            refresh(marked=True)
            for pid in list(tracker.known):
                kill_pid(pid)
            kill_pid(proc.pid)
        elif now >= next_sample:
            samples += 1
            refresh(marked=samples % MARK_EVERY == 0)
            next_sample = time.monotonic() + SAMPLE
        time.sleep(0.02)
    code = proc.returncode
    result: dict[str, object] = {"signal": -code} if code < 0 else {"code": code}
    if not end_all(tracker, token):
        result["leaked"] = True
    try:
        os.write(fd, json.dumps(result).encode())
    except OSError:
        pass
    _tell(lifeline_w, "done")
    os._exit(0)


if __name__ == "__main__":
    main(sys.argv[1:])
