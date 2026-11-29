"""``cron install`` and ``cron uninstall``: the one managed block of the user's crontab
(interface.md, ``cron``; issue #38).

The block is five lines::

    # review-run managed
    PATH=<dirs>
    */15 * * * * [XDG_...='...' ]review-run reconcile --quiet
    17 3 * * * [XDG_...='...' ]review-run prune --quiet
    # review-run managed end

The start and end lines are compared after removing trailing spaces, tabs and carriage returns.
The rest of the crontab comes back byte for byte (CRLF and bytes that are not UTF-8 included);
the one addition is a final newline when the table would otherwise not end in one (cron refuses
such a table).

Rules where the interface is silent (the conservative reading in each case):

* A crontab whose block is not exactly one start line followed later by one end line (no end, a
  second start or end, an end before the start) or that holds a line that looks like a marker
  without being one (other spacing) is refused untouched by both commands (``usage``,
  ``details.kind: malformed_crontab``).
* A value that cannot go into the block safely is refused, never quoted or skipped: a directory
  of the ``PATH`` line or an XDG value must be an absolute path of ``[A-Za-z0-9._/+@-]`` (a
  directory also without ``:``), and a directory writable by everyone is refused (``usage``,
  ``details.kind: unsafe_value``). Messages never carry the offending value.
* ``XDG_CONFIG_HOME`` and ``XDG_STATE_HOME`` are written as an inline prefix of both entries when
  set in the installing environment, so cron reads the config and state the interactive shell
  does (they reach no other entry); unset, the entries carry none.
* The table is changed only through ``crontab -`` (stdin) or ``crontab -r`` (nothing left). It is
  read again just before the write (an edit in between starts over, three times at most) and read
  back after it. There is no lock and no backup file: the crontab program is the only writer.
* The text of ``crontab``'s stderr is never put in an error (it can echo crontab lines).
* A crontab larger than 1 MiB or holding a NUL byte is not touched (``failed``).
* ``install`` needs no sibling: a sibling that is not on ``PATH`` is left out of the ``PATH`` line
  (``awkit doctor`` reports it); ``uninstall`` needs nothing but ``crontab``.
* The crontab program is started by absolute path (looked up on the installing ``PATH``) with a
  minimal environment (``PATH``, ``HOME``, ``USER``, ``LOGNAME``).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from . import gateway
from .errors import PROG, ReviewRunError, printable

START_LINE: Final = "# review-run managed"
END_LINE: Final = "# review-run managed end"
RECONCILE_SCHEDULE: Final = "*/15 * * * *"
PRUNE_SCHEDULE: Final = "17 3 * * *"
SIBLINGS: Final = ("forgectl", "pr-comment", "agent-spawn", "claude-session", "wtctl", "git")
SYSTEM_DIRS: Final = ("/usr/local/bin", "/usr/bin", "/bin")
XDG_NAMES: Final = ("XDG_CONFIG_HOME", "XDG_STATE_HOME")
MAX_LINE_BYTES: Final = 999  # cron reads a line into a 1000-byte buffer with its terminator
MAX_TABLE_BYTES: Final = 1024 * 1024
CRONTAB_TIMEOUT: Final = 30.0
_ATTEMPTS: Final = 3

_START: Final = START_LINE.encode()
_END: Final = END_LINE.encode()
_LOOKS_LIKE_MARKER: Final = re.compile(rb"\s*#\s*review-run\s+managed(\s|$)")
_SAFE_PATH: Final = re.compile(r"/[A-Za-z0-9._/+@-]*", re.ASCII)

_isdir = os.path.isdir  # seams: tests patch these names, not the shared modules
_stat = os.stat


class _Unsafe(Exception):
    """A value that cannot go into the block; the message never holds the value."""


class _Malformed(Exception):
    """The crontab holds a managed block that cannot be read unambiguously."""


# ---- the block ----------------------------------------------------------------------------


def _need_path(what: str, text: str, *, colon_ok: bool = True) -> None:
    if not text.startswith("/"):
        raise _Unsafe(f"{what} is not an absolute path")
    if not _SAFE_PATH.fullmatch(text) or (not colon_ok and ":" in text):
        raise _Unsafe(f"{what} has characters that cannot go in a crontab line")


def build_block(dirs: Sequence[str], xdg: Mapping[str, str]) -> list[str]:
    """The block's lines. Every value is checked again here, whoever checked it before."""
    for path in dirs:
        _need_path("a directory of the cron PATH", path, colon_ok=False)
    for name, value in xdg.items():
        _need_path(name, value)
    prefix = "".join(f"{name}='{value}' " for name, value in xdg.items())
    lines = [
        START_LINE,
        "PATH=" + ":".join(dirs),
        f"{RECONCILE_SCHEDULE} {prefix}{PROG} reconcile --quiet",
        f"{PRUNE_SCHEDULE} {prefix}{PROG} prune --quiet",
        END_LINE,
    ]
    for line in lines:
        if len(line.encode("utf-8")) > MAX_LINE_BYTES:
            raise _Unsafe(f"a line of the block would be longer than {MAX_LINE_BYTES} bytes")
    return lines


def locate_binary(argv0: str, path_env: str) -> str:
    """The absolute path of this program: ``argv[0]`` when it is the installed script, else the
    first ``review-run`` on ``path_env`` (a ``python -m`` run). Symlinks are kept, so an upgrade
    that re-points them keeps working."""
    found: str | None = None
    if os.path.basename(argv0) == PROG:
        found = os.path.abspath(argv0) if "/" in argv0 else shutil.which(argv0, path=path_env)
    if found is None:
        found = shutil.which(PROG, path=path_env)
    if found is None:
        raise ReviewRunError(
            "failed",
            f"cannot find the {PROG} executable; put it on PATH",
            reason="tool_missing",
            details={"tool": PROG},
        )
    return os.path.abspath(found)


def _refuse_world_writable(path: str) -> None:
    """Anyone could plant a program in a world-writable directory that cron then trusts. Group
    write stays allowed (Homebrew)."""
    try:
        mode = _stat(path).st_mode
    except OSError:
        return
    if mode & 0o002:
        raise _Unsafe("a directory of the cron PATH is writable by everyone")


def path_dirs(binary: str, path_env: str, home: str) -> list[str]:
    """The directories of the ``PATH=`` line: that of review-run, those of the siblings found on
    the installing ``PATH``, ``~/.local/bin`` and the system ones that exist; each once."""
    dirs: list[str] = [os.path.dirname(binary)]
    for tool in SIBLINGS:
        found = shutil.which(tool, path=path_env)
        if found is not None:
            dirs.append(os.path.dirname(os.path.abspath(found)))
    if os.path.isabs(home):
        dirs.append(f"{home.rstrip('/')}/.local/bin")
    dirs.extend(SYSTEM_DIRS)
    out: list[str] = []
    for path in dirs:
        if path in out:
            continue
        if (path in SYSTEM_DIRS or path.endswith("/.local/bin")) and not _isdir(path):
            continue  # a default directory that does not exist is left out
        _refuse_world_writable(path)
        out.append(path)
    return out


def plan_block(environ: Mapping[str, str], argv0: str) -> list[str]:
    """The block this environment would install."""
    path_env = environ.get("PATH") or os.defpath
    try:
        xdg = {n: environ[n] for n in XDG_NAMES if environ.get(n)}
        binary = locate_binary(argv0, path_env)
        dirs = path_dirs(binary, path_env, environ.get("HOME", ""))
        return build_block(dirs, xdg)
    except _Unsafe as exc:
        raise ReviewRunError("usage", str(exc), details={"kind": "unsafe_value"}) from None


# ---- the crontab text ---------------------------------------------------------------------


def _split(raw: bytes) -> list[bytes]:
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _is_end(line: bytes) -> bool:
    return line.rstrip(b" \t\r") == _END


def _is_start(line: bytes) -> bool:
    return line.rstrip(b" \t\r") == _START


def _malformed(problem: str) -> _Malformed:
    return _Malformed(f"the crontab {problem}; it is unchanged: repair or remove the block by hand")


def locate(lines: list[bytes]) -> tuple[int, int] | None:
    """(start, end) of the one block, None when there is none; anything else raises."""
    starts: list[int] = []
    ends: list[int] = []
    for index, line in enumerate(lines):
        if _is_end(line):
            ends.append(index)
        elif _is_start(line):
            starts.append(index)
        elif _LOOKS_LIKE_MARKER.match(line):
            raise _malformed("has a line that looks like a review-run marker but is not one")
    if not starts and not ends:
        return None
    if not ends:
        raise _malformed("has a '# review-run managed' line but no end line")
    if not starts:
        raise _malformed("has a '# review-run managed end' line with no start line")
    if len(starts) > 1 or len(ends) > 1:
        raise _malformed("has more than one managed block")
    if ends[0] < starts[0]:
        raise _malformed("has its end line before its start line")
    return starts[0], ends[0]


def _check_table(raw: bytes) -> None:
    if b"\0" in raw:
        raise ReviewRunError("failed", "the existing crontab contains a NUL byte; not touching it")


def splice(table: bytes | None, block: Sequence[str]) -> bytes:
    """``table`` with the block appended, or replacing the present one in place."""
    raw = table or b""
    _check_table(raw)
    lines = _split(raw)
    new = [line.encode("utf-8") for line in block]
    where = locate(lines)
    if where is None:
        return b"\n".join([*lines, *new]) + b"\n"
    start, end = where
    if lines[start : end + 1] == new:
        return raw  # already current: not even a final newline is added
    return b"\n".join([*lines[:start], *new, *lines[end + 1 :]]) + b"\n"


def remove_block(table: bytes | None) -> bytes:
    """``table`` without the block (unchanged when there is none)."""
    raw = table or b""
    _check_table(raw)
    lines = _split(raw)
    where = locate(lines)
    if where is None:
        return raw
    rest = [*lines[: where[0]], *lines[where[1] + 1 :]]
    return b"\n".join(rest) + b"\n" if rest else b""


# ---- the crontab program ------------------------------------------------------------------


def _fail(message: str) -> ReviewRunError:
    return ReviewRunError("failed", message, reason="lower_failed")


def _child_env(environ: Mapping[str, str]) -> dict[str, str]:
    keep = ("PATH", "HOME", "USER", "LOGNAME")
    return {k: environ[k] for k in keep if environ.get(k) and "\0" not in environ[k]}


@dataclass
class Crontab:
    """The user's crontab, read and written only through the ``crontab`` program."""

    program: str
    env: dict[str, str]

    @classmethod
    def find(cls, environ: Mapping[str, str]) -> Crontab:
        path_env = environ.get("PATH") or os.defpath
        found = shutil.which("crontab", path=path_env)
        if found is None:
            raise ReviewRunError(
                "failed",
                "crontab is not installed; install cron to use `cron`",
                reason="tool_missing",
                details={"tool": "crontab"},
            )
        return cls(os.path.abspath(found), _child_env(environ))

    def _call(self, args: list[str], stdin: str | None = None) -> gateway.CompletedRun:
        try:
            return gateway.run(
                [self.program, *args],
                timeout=CRONTAB_TIMEOUT,
                stdin=stdin,
                env=self.env,
                max_output_bytes=MAX_TABLE_BYTES + 1,
            )
        except gateway.ToolMissing:
            raise ReviewRunError(
                "failed",
                "crontab cannot be started; install cron",
                reason="tool_missing",
                details={"tool": "crontab"},
            ) from None
        except gateway.CallTimeout:
            raise _fail(
                "the crontab command timed out; the crontab may have been changed: check it by hand"
            ) from None
        except gateway.OutputTooLarge:
            raise _fail("the existing crontab is larger than 1 MiB; not touching it") from None
        except gateway.GatewayError:
            raise _fail("the crontab command cannot be run") from None

    def read(self) -> bytes | None:
        """The crontab as stored, None when the user has none."""
        result = self._call(["-l"])
        raw = result.stdout.encode("utf-8", "surrogateescape")
        if result.returncode == 0:
            if len(raw) > MAX_TABLE_BYTES:
                raise _fail("the existing crontab is larger than 1 MiB; not touching it")
            return raw
        if result.returncode == 1 and "no crontab for" in result.stderr:
            return None
        # the exit code only: stderr can echo crontab lines
        raise _fail(f"cannot read the crontab (exit {result.returncode}); run `crontab -l` by hand")

    def write(self, data: bytes) -> None:
        """Install ``data``, or remove the crontab when ``data`` is empty."""
        if data:
            result = self._call(["-"], stdin=data.decode("utf-8", "surrogateescape"))
        else:
            result = self._call(["-r"])
        if result.returncode != 0 and not (not data and "no crontab for" in result.stderr):
            raise _fail(
                f"the crontab command failed (exit {result.returncode}); your crontab is unchanged"
            )


def _same(a: bytes | None, b: bytes | None) -> bool:
    return (a or b"") == (b or b"")


def commit(crontab: Crontab, compute: Callable[[bytes | None], bytes]) -> bool:
    """Read, compute the new table, read again to catch another editor, write, read back and
    compare. Returns whether it wrote."""
    for _ in range(_ATTEMPTS):
        before = crontab.read()
        after = compute(before)
        if _same(before, after):
            return False
        if not _same(crontab.read(), before):
            continue  # edited meanwhile: compute again from what is there now
        crontab.write(after)
        if not _same(crontab.read(), after):
            raise _fail("the crontab differs from what was written; check it by hand")
        return True
    raise _fail("the crontab keeps changing under us; run the command again")


def preview(crontab: Crontab, compute: Callable[[bytes | None], bytes]) -> bool:
    """``--dry-run``: one read and the same ``compute``; whether a real run would write."""
    before = crontab.read()
    return not _same(before, compute(before))


# ---- the command --------------------------------------------------------------------------


@dataclass(frozen=True)
class CronResult:
    action: str
    dry_run: bool
    changed: bool
    block: list[str]

    def as_json(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "action": self.action,
            "dry_run": self.dry_run,
            "changed": self.changed,
            "block": list(self.block),
        }

    def human(self) -> str:
        if self.action == "install":
            if self.dry_run:
                head = "dry run: would install" if self.changed else "dry run: already current"
            else:
                head = "installed" if self.changed else "already current"
            verb = f"{head}: the review-run cron block"
        else:
            if self.dry_run:
                head = "dry run: would remove" if self.changed else "dry run: nothing to remove"
            else:
                head = "removed" if self.changed else "nothing to remove"
            verb = f"{head}: the review-run cron block"
        return "\n".join([verb, *(printable(line, 1000) for line in self.block)]) + "\n"


def run_cron(
    action: str,
    *,
    dry_run: bool,
    environ: Mapping[str, str] | None = None,
    argv0: str | None = None,
) -> CronResult:
    """``cron install|uninstall``. ``environ`` and ``argv0`` are seams for tests."""
    environ = os.environ if environ is None else environ
    if action not in ("install", "uninstall"):
        raise ReviewRunError("usage", "unknown cron action")
    crontab = Crontab.find(environ)

    def malformed(exc: _Malformed) -> ReviewRunError:
        return ReviewRunError("usage", str(exc), details={"kind": "malformed_crontab"})

    if action == "install":
        block = plan_block(environ, sys.argv[0] if argv0 is None and sys.argv else argv0 or PROG)

        def compute(table: bytes | None) -> bytes:
            try:
                return splice(table, block)
            except _Malformed as exc:
                raise malformed(exc) from None

    else:
        block = []

        def compute(table: bytes | None) -> bytes:
            try:
                return remove_block(table)
            except _Malformed as exc:
                raise malformed(exc) from None

    changed = preview(crontab, compute) if dry_run else commit(crontab, compute)
    return CronResult(action, dry_run, changed, block)
