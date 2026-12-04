"""Process identity: a PID plus its start time, so a reused PID is never taken for its holder.

The identity text is ``<pid>:<boot id>:<start ticks>`` read from ``/proc`` (Linux and WSL). A
different boot id or start time than the stored one means the stored process is gone. Where
``/proc`` is unavailable (macOS) the same text is built from ``ps`` and ``sysctl`` run through the
gateway: ``<pid>:<kern.bootsessionuuid>:<start time as UTC epoch seconds>``, where the start time
is ``ps -o lstart=`` read under ``TZ=UTC`` and ``LC_ALL=C``. Its resolution is one second (a PID
reused within the same second of the same boot is not told apart; macOS hands out PIDs
sequentially, so that is not a practical case). Where neither source works, ``identity_of``
returns ``None`` and ``check`` answers ``None`` (inconclusive), so callers fall back to expiry
times only. ``check`` also answers ``None`` when ``ps`` fails for any reason other than "no such
process" (missing, timed out, an error message), never ``False``.
"""

from __future__ import annotations

import calendar
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import gateway

_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_DIGITS = re.compile(r"[0-9]+")
_PLATFORM = sys.platform
_PS = "/bin/ps"
_SYSCTL = "/usr/sbin/sysctl"
_MAC_ENV = {"PATH": "/bin:/usr/bin:/usr/sbin", "TZ": "UTC", "LC_ALL": "C"}
# Two calls (sysctl, ps) can run inside a store write transaction: keep the worst case under
# store.BUSY_TIMEOUT_MS (5000 ms).
_MAC_TIMEOUT = 2.0
_BOOT_SESSION = re.compile(r"[0-9A-Za-z-]{8,64}")
_LSTART = re.compile(
    r"(?P<wd>[A-Z][a-z]{2}) (?P<mon>[A-Z][a-z]{2}) (?P<day>[0-9]{1,2}) "
    r"(?P<h>[0-9]{2}):(?P<mi>[0-9]{2}):(?P<s>[0-9]{2}) (?P<y>[0-9]{4})"
)
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PLACEHOLDER_START = "unknown:0"
_START_FIELD = 19  # field 22 of /proc/<pid>/stat, counted from the field after the command name


@dataclass(frozen=True)
class ProcIdentity:
    pid: int
    start: str  # "<boot id>:<start ticks>"

    def text(self) -> str:
        return f"{self.pid}:{self.start}"

    @classmethod
    def parse(cls, text: str) -> ProcIdentity | None:
        pid_s, sep, start = text.partition(":")
        boot, sep2, ticks = start.rpartition(":")
        if not (sep and sep2 and boot and _DIGITS.fullmatch(ticks) and _DIGITS.fullmatch(pid_s)):
            return None
        pid = int(pid_s)
        return cls(pid, start) if pid > 0 else None


def parse_start_ticks(stat_line: str) -> str | None:
    """The start-time field of a ``/proc/<pid>/stat`` line (the command name may hold anything)."""
    _, sep, rest = stat_line.rpartition(")")
    fields = rest.split()
    if not sep or len(fields) <= _START_FIELD or not _DIGITS.fullmatch(fields[_START_FIELD]):
        return None
    return fields[_START_FIELD]


def _boot_id() -> str | None:
    try:
        return _BOOT_ID.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def _use_ps() -> bool:
    """True where there is no /proc boot id but the platform is macOS."""
    return _PLATFORM == "darwin" and not _BOOT_ID.exists()


def _mac_run(argv: list[str]) -> gateway.CompletedRun | None:
    try:
        return gateway.run(argv, timeout=_MAC_TIMEOUT, env=_MAC_ENV, max_output_bytes=4096)
    except gateway.GatewayError:
        return None


def _mac_boot_id() -> str | None:
    done = _mac_run([_SYSCTL, "-n", "kern.bootsessionuuid"])
    if done is None or done.returncode != 0:
        return None
    text = done.stdout.strip()
    return text if _BOOT_SESSION.fullmatch(text) else None


def parse_lstart(text: str) -> str | None:
    """UTC epoch seconds (digits) of a ``ps -o lstart=`` line read under ``TZ=UTC``.

    Parsed with fixed English tables, never ``strptime``: ``%a``/``%b`` follow the process
    ``LC_TIME``, which the TUI sets from the environment."""
    m = _LSTART.fullmatch(" ".join(text.split()))
    if m is None or m["wd"] not in _WEEKDAYS or m["mon"] not in _MONTHS:
        return None
    year, day, hour, minute, sec = (int(m[k]) for k in ("y", "day", "h", "mi", "s"))
    month = _MONTHS.index(m["mon"]) + 1
    if not (
        1 <= day <= calendar.monthrange(year, month)[1] and hour < 24 and minute < 60 and sec < 61
    ):
        return None
    epoch = calendar.timegm((year, month, day, hour, minute, sec))
    return str(epoch) if epoch >= 0 else None


_GONE = "gone"
_UNKNOWN = "unknown"


def _mac_start(pid: int) -> str:
    """The start time text, ``_GONE`` (ps says there is no such process) or ``_UNKNOWN``."""
    done = _mac_run([_PS, "-o", "lstart=", "-p", str(pid)])
    if done is None:
        return _UNKNOWN
    if done.returncode == 1 and not done.stdout.strip() and not done.stderr.strip():
        return _GONE
    if done.returncode != 0:
        return _UNKNOWN
    return parse_lstart(done.stdout) or _UNKNOWN


def identity_of(pid: int) -> ProcIdentity | None:
    """The identity of the process now holding ``pid``, or ``None`` (no such process, no source)."""
    if pid <= 0:
        return None
    if _use_ps():
        boot = _mac_boot_id()
        if boot is None:
            return None
        start = _mac_start(pid)
        return None if start in (_GONE, _UNKNOWN) else ProcIdentity(pid, f"{boot}:{start}")
    boot = _boot_id()
    if boot is None:
        return None
    try:
        line = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    ticks = parse_start_ticks(line)
    return None if ticks is None else ProcIdentity(pid, f"{boot}:{ticks}")


def current() -> ProcIdentity:
    """This process's identity. Without a source it is a never-matching placeholder start."""
    ident = identity_of(os.getpid())
    return ident if ident is not None else ProcIdentity(os.getpid(), _PLACEHOLDER_START)


def check(ident: ProcIdentity) -> bool | None:
    """True: that exact process is alive. False: it is gone (or the PID was reused, or a reboot
    happened). None: cannot tell (no /proc and no working ps), so callers must not treat it as
    dead. A placeholder identity (``current()`` without a source) is also None: it never matched
    anything, so it says nothing about the holder."""
    if ident.start == _PLACEHOLDER_START:
        return None
    if _use_ps():
        boot = _mac_boot_id()
        if boot is None:
            return None
        start = _mac_start(ident.pid)
        if start == _UNKNOWN:
            return None
        return start != _GONE and ProcIdentity(ident.pid, f"{boot}:{start}") == ident
    if _boot_id() is None:
        return None
    now = identity_of(ident.pid)
    return now is not None and now == ident
