"""``prune``: delete old terminal runs (interface.md, ``prune``; issue #37).

One invocation, from cron or by hand, under the ``prune`` lease (a second concurrent one reports
``already_running`` and does nothing; a dead holder's lease is taken over).

A run is deleted only when ALL of these hold, checked again under the run's own lease (taken
without waiting; a run another process holds is skipped, ``run_busy``):

* its state is ``done`` or ``failed`` (a ``running`` or ``escalated`` run is never even listed);
* ``finished_at`` is a valid time strictly before ``now - older_than`` (compared as times, not as
  text; a future-dated row, or a clock that went backwards, never makes a run old; an unreadable
  or missing time is ``failed``, ``row_unreadable``);
* its agent teardown is done (``teardown_pending`` otherwise; a run that never had an agent or
  session has nothing to tear down; a run that ended with an agent that failed the ownership
  check has no teardown and stays ``teardown_pending`` until an operator resolves it);
* it holds no throwaway (``throwaway_id`` NULL; ``throwaway_pending`` otherwise: ``reconcile``
  retries the removal of the throwaway from that row, so deleting it would orphan the throwaway);
* its outbox holds no undelivered hook event and no pending audit record (``events_pending``).

Deleting a run, in this order (decided for crash safety):

1. the run directory, through directory file descriptors (``remove_run_dir``);
2. in one transaction: the ``repair_attempts`` rows of the run (``teardown`` ``<run id>`` and
   ``sweep:<run id>``, ``audit`` of its events), its events, labels and the ``runs`` row. The
   ``ids`` row stays (an id is never reused).

A crash between 1 and 2 leaves a terminal row without (or with a partly deleted) directory: it is
still old and eligible, so the next ``prune`` finishes it (a missing directory is not an error).
The other order would leave a directory no row points to, which nothing would ever remove. A
``show`` that reads a run while it is deleted sees a missing file at worst.

Run ids are used to build a path only after the id grammar check. Names read from the database
that do not match it are never used (counted in the log as ``bad_run_id``). Nothing in the output
or the log is stored text: closed codes, ids and counts. ``--dry-run`` takes no lease and writes
nothing.
"""

from __future__ import annotations

import datetime as dt
import errno
import os
import resource
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .audit import AuditWriter, Caller, LogWriter
from .config import load_config
from .durations import DurationError, parse_duration
from .errors import ReviewRunError
from .keeper import LeaseKeeper
from .liveness import parse_time
from .reconcile import SWEEP_KEY, SWEEP_KIND
from .store import (
    LEASE_RENEW_SECONDS,
    PRUNE_LEASE,
    Lease,
    Store,
    format_time,
    is_run_id,
    lease_name,
)

SCHEMA_VERSION: Final = 1
DEFAULT_RETENTION: Final = "30d"
MAX_DELETE: Final = 500  # runs deleted per invocation, oldest first (failures do not count)
MAX_SKIPPED: Final = 100  # skipped runs reported per invocation, oldest first
MAX_EXAMINED: Final = 5000  # runs looked at per invocation: bounds the work past failing runs
PAGE: Final = 100  # candidates read per query
MAX_DEPTH: Final = 100  # directory nesting inside a run directory (one descriptor per level)
MIN_NOFILE: Final = MAX_DEPTH + 50  # soft descriptor limit needed to remove a deep tree

_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ID_GLOB: Final = "rr-" + "[a-z2-7]" * 8

# One definition of "must keep" for the prefilter queries; ``_judge`` repeats it on the fresh row.
_PENDING_EVENTS: Final = (
    "EXISTS (SELECT 1 FROM events e WHERE e.run_id = runs.run_id"
    " AND (e.delivered = 0 OR e.audit_pending = 1))"
)
_THROWAWAY: Final = "throwaway_id IS NOT NULL"
_TEARDOWN_OPEN: Final = (
    "(COALESCE(teardown, '') IN ('pending', 'failed')"
    " OR (teardown IS NULL AND (agent_id IS NOT NULL OR csession_id IS NOT NULL)))"
)
# Compared as times (offsets, other forms); a NULL or unparseable time is listed so ``_judge``
# can report it ``row_unreadable``.
_OLD_TIME: Final = "(julianday(finished_at) IS NULL OR julianday(finished_at) < julianday(?))"
# unreadable times sort after every readable one, so they cannot eat the examined budget of each
# pass and starve newer deletable runs (julianday of any real date is far below 1e9)
_SORT_KEY: Final = "COALESCE(julianday(finished_at), 1e9)"
_OLD_TERMINAL: Final = (
    f"state IN ('done', 'failed') AND {_OLD_TIME} AND length(run_id) = 11"
    f" AND run_id GLOB '{_ID_GLOB}'"
)


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class RemoveError(Exception):
    """A run directory that cannot be removed; ``code`` is a closed word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _unsafe_or_failed(exc: OSError) -> RemoveError:
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return RemoveError("unsafe_path")
    return RemoveError("delete_failed")


def _soft_nofile_limit() -> int:
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


_BASE_PIN_FLAGS: Final = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _chmod_directory_on_macos(parent_fd: int, name: str, info: os.stat_result) -> None:
    """macOS has no way to pin a directory without access to it: ``O_EVTONLY`` is refused with
    EACCES like any open (seen on a hosted macOS run, #44). The entry is compared with ``info``
    right before and right after a ``chmod`` that never follows a link (``fchmodat`` with
    ``AT_SYMLINK_NOFOLLOW``, relative to the parent descriptor). What remains is a swap of the
    entry between the comparison and the ``chmod`` by a process of the same user, who could chmod
    the target directly anyway: the state root is a private directory (checked at open)."""

    def same() -> bool:
        now = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return (
            stat.S_ISDIR(now.st_mode)
            and (now.st_dev, now.st_ino) == (info.st_dev, info.st_ino)
            and now.st_uid == os.geteuid()
        )

    if not same():
        raise RemoveError("unsafe_path")
    try:
        os.chmod(name, 0o700, dir_fd=parent_fd, follow_symlinks=False)
    except (OSError, NotImplementedError):  # NotImplementedError: no fchmodat NOFOLLOW
        raise RemoveError("delete_failed") from None
    if not same():
        raise RemoveError("unsafe_path")


def _chmod_directory(parent_fd: int, name: str, info: os.stat_result) -> None:
    """``chmod 0700`` the directory ``name`` without ever following a link. Linux: pin the entry
    with an ``O_PATH|O_NOFOLLOW|O_DIRECTORY`` descriptor that needs no access to it, compare it
    with ``info`` and chmod the inode behind the descriptor (through ``/proc/self/fd``). macOS:
    see ``_chmod_directory_on_macos``. No fallback to a path-based chmod. Another platform has
    neither, so nothing is chmodded (``delete_failed``)."""
    if sys.platform == "darwin":
        _chmod_directory_on_macos(parent_fd, name, info)
        return
    if not sys.platform.startswith("linux"):
        raise RemoveError("delete_failed")
    pin = os.open(name, os.O_PATH | _BASE_PIN_FLAGS, dir_fd=parent_fd)
    try:
        pinned = os.fstat(pin)
        if (
            not stat.S_ISDIR(pinned.st_mode)
            or (pinned.st_dev, pinned.st_ino) != (info.st_dev, info.st_ino)
            or pinned.st_uid != os.geteuid()
        ):
            raise RemoveError("unsafe_path")
        try:
            os.chmod(f"/proc/self/fd/{pin}", 0o700)
        except OSError:
            raise RemoveError("delete_failed") from None
    finally:
        os.close(pin)


def _open_removable(parent_fd: int, name: str, info: os.stat_result) -> int:
    """Open the directory ``name`` (already ``lstat``-ed as ``info``) for removal. A real directory
    of this user that lacks owner access (EACCES) gets ``0700`` and one retry; nothing else is
    ever chmodded (never a link, never another owner's entry, never another device)."""
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except PermissionError:
        again = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(again.st_mode)
            or (again.st_dev, again.st_ino) != (info.st_dev, info.st_ino)
            or again.st_uid != os.geteuid()
        ):
            raise
        _chmod_directory(parent_fd, name, info)
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _remove_entry(parent_fd: int, name: str, dev: int, depth: int) -> None:
    """Remove ``name`` below ``parent_fd``: a directory is emptied and removed (only through a
    descriptor opened with ``O_NOFOLLOW`` and compared with the ``lstat``), anything else
    (file, symlink, FIFO, socket) is unlinked itself and never followed or opened."""
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        return
    if info.st_dev != dev or depth > MAX_DEPTH:
        raise RemoveError("unsafe_path")  # a mount point, or nesting no run produces
    try:
        fd = _open_removable(parent_fd, name, info)
    except FileNotFoundError:
        return
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise RemoveError("unsafe_path")  # replaced between the lstat and the open
        if opened.st_uid == os.geteuid() and (opened.st_mode & 0o700) != 0o700:
            os.fchmod(fd, 0o700)  # a read-only directory cannot lose its entries
        for child in os.listdir(fd):
            _remove_entry(fd, child, dev, depth + 1)
    finally:
        os.close(fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass


def remove_run_dir(root: Path | str, run_id: str) -> bool:
    """Delete ``<root>/runs/<run id>`` through directory descriptors; ``True`` when something was
    removed, ``False`` when the directory was already gone. Raises ``RemoveError`` with
    ``unsafe_path`` (``root`` or ``runs`` a symlink, the entry not a directory of this user, a
    mount point or another device inside) or ``delete_failed``; ``ValueError`` for a name that is
    not a run id. Never builds a path from a stored value, never follows a link, never crosses a
    device, never matches by pattern."""
    if not is_run_id(run_id):
        raise ValueError("not a run id")
    if _soft_nofile_limit() < MIN_NOFILE:
        raise RemoveError("delete_failed")  # too few descriptors to walk a deep tree
    try:
        root_fd = os.open(root, _DIR_FLAGS)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _unsafe_or_failed(exc) from None
    try:
        try:
            runs_fd = os.open("runs", _DIR_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise _unsafe_or_failed(exc) from None
        try:
            return _remove_run_entry(runs_fd, run_id)
        finally:
            os.close(runs_fd)
    except OSError as exc:
        raise _unsafe_or_failed(exc) from None
    finally:
        os.close(root_fd)


def _remove_run_entry(runs_fd: int, run_id: str) -> bool:
    try:
        info = os.stat(run_id, dir_fd=runs_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    runs_info = os.fstat(runs_fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_dev != runs_info.st_dev
    ):
        raise RemoveError("unsafe_path")
    _remove_entry(runs_fd, run_id, runs_info.st_dev, 0)
    os.fsync(runs_fd)  # the removal is durable before the rows go (see the module docstring)
    return True


@dataclass(frozen=True)
class PruneResult1:
    run_id: str
    result: str  # deleted, would_delete, skipped, failed
    reason: str | None


@dataclass(frozen=True)
class PruneOptions:
    older_than: dt.timedelta
    older_than_text: str
    dry_run: bool = False
    caller: Caller | None = None
    now: Callable[[], dt.datetime] = _utcnow
    lease_interval: float = float(LEASE_RENEW_SECONDS)


@dataclass
class PruneResult:
    older_than: str
    dry_run: bool = False
    already_running: bool = False
    results: list[PruneResult1] = field(default_factory=list[PruneResult1])
    # the audit record of an invocation that deleted runs could not be written: the deletions
    # stand and are reported; the command prints them and then exits with this error
    audit_error: ReviewRunError | None = None

    @property
    def deleted(self) -> int:
        return sum(1 for r in self.results if r.result == "deleted")

    def warnings(self) -> list[str]:
        return ["prune_failed"] if any(r.result == "failed" for r in self.results) else []

    def as_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "dry_run": self.dry_run,
            "already_running": self.already_running,
            "older_than": self.older_than,
            "results": [
                {"run_id": r.run_id, "result": r.result, "reason": r.reason} for r in self.results
            ],
            "warnings": self.warnings(),
        }

    def human(self) -> str:
        if self.already_running:
            return "prune: another prune is running\n"
        head = "dry run: would delete" if self.dry_run else "deleted"
        count = sum(1 for r in self.results if r.result in ("deleted", "would_delete"))
        lines = [f"prune: {head} {count} run(s) older than {self.older_than}"]
        for r in self.results:
            lines.append(f"  {r.run_id} {r.result}" + (f" ({r.reason})" if r.reason else ""))
        for warning in self.warnings():
            lines.append(f"warning: {warning}")
        return "\n".join(lines) + "\n"


def resolve_retention(config_path: Path | None) -> tuple[dt.timedelta, str]:
    """``retention`` of the config (default 30 days), as a duration and its text."""
    raw = load_config(config_path).resolve(None).values.get("retention")
    text = raw if isinstance(raw, str) else DEFAULT_RETENTION
    try:
        return parse_duration(text), text
    except DurationError:
        raise ReviewRunError("internal", "retention is not a duration") from None


def _judge(store: Store, run_id: str, cutoff: dt.datetime) -> tuple[str, str | None] | None:
    """What to do with one run, from a fresh read: ``None`` (not a candidate: gone, not terminal
    or not old), ``("delete", None)``, ``("skipped", reason)`` or ``("failed", reason)``."""
    run = store.get_run(run_id, tolerant=True)
    if run is None or run.state not in ("done", "failed"):
        return None
    finished = parse_time(run.finished_at)
    if finished is None:
        return ("failed", "row_unreadable")
    if finished >= cutoff:
        return None
    if run.teardown in ("pending", "failed") or (
        run.teardown is None and (run.agent_id is not None or run.csession_id is not None)
    ):
        return ("skipped", "teardown_pending")
    if run.throwaway_id is not None:
        return ("skipped", "throwaway_pending")
    with store.transaction() as conn:
        pending = conn.execute(
            "SELECT 1 FROM events WHERE run_id = ? AND (delivered = 0 OR audit_pending = 1)"
            " LIMIT 1",
            (run_id,),
        ).fetchone()
    if pending is not None:
        return ("skipped", "events_pending")
    return ("delete", None)


def _delete_rows(store: Store, run_id: str, lease: Lease) -> None:
    """One transaction: the counters, events, labels and the row of the run. Refused (and rolled
    back) unless the lease is still ours and the row is still terminal."""
    with store.transaction() as conn:
        row = conn.execute("SELECT token FROM leases WHERE name = ?", (lease.name,)).fetchone()
        if row is None or row[0] != lease.token:
            raise RemoveError("lease_lost")
        conn.execute(
            "DELETE FROM repair_attempts WHERE kind = 'audit'"
            " AND key IN (SELECT event_id FROM events WHERE run_id = ?)",
            (run_id,),
        )
        conn.execute(
            "DELETE FROM repair_attempts WHERE kind = ? AND key IN (?, ?)",
            (SWEEP_KIND, run_id, SWEEP_KEY + run_id),
        )
        conn.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM labels WHERE run_id = ?", (run_id,))
        cur = conn.execute(
            "DELETE FROM runs WHERE run_id = ? AND state IN ('done', 'failed')"
            " AND throwaway_id IS NULL",
            (run_id,),
        )
        if cur.rowcount != 1:
            raise RemoveError("state_changed")


class _Pass:
    def __init__(
        self, root: Path, store: Store, opts: PruneOptions, lost: Callable[[], bool]
    ) -> None:
        self.root, self.store, self.opts, self.lost = root, store, opts, lost
        self.log = LogWriter(root)
        self.cutoff = opts.now() - opts.older_than
        self.examined = 0  # runs handed out by ``candidates``
        self.done = 0  # runs deleted (or, in a dry run, that would be)

    def note(self, message: str, code: str, count: int | None = None) -> None:
        if self.opts.dry_run:
            return
        try:
            self.log.write("warning", message, level="warn", code=code, count=count)
        except (OSError, ReviewRunError, ValueError):
            pass

    def candidates(self) -> Iterator[str]:
        """Old terminal run ids to look at. First the ones that must be kept (at most
        ``MAX_SKIPPED`` are reported), then the ones that look deletable, oldest first, in pages
        keyed on the last one examined, so runs that keep failing or being skipped never starve
        newer ones. Stops after ``MAX_DELETE`` deletions or ``MAX_EXAMINED`` runs examined."""
        cut = format_time(self.cutoff)
        kept_open = f"({_TEARDOWN_OPEN} OR {_THROWAWAY} OR {_PENDING_EVENTS})"
        with self.store.transaction() as conn:
            kept = conn.execute(
                f"SELECT run_id FROM runs WHERE {_OLD_TERMINAL} AND {kept_open}"  # noqa: S608
                f" ORDER BY {_SORT_KEY}, run_id LIMIT ?",
                (cut, MAX_SKIPPED + 1),
            ).fetchall()
            bad = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE state IN ('done', 'failed')"
                f" AND {_OLD_TIME} AND NOT (length(run_id) = 11 AND run_id GLOB '{_ID_GLOB}')",  # noqa: S608
                (cut,),
            ).fetchone()
        if len(kept) > MAX_SKIPPED:
            self.note("prune limit reached: skipped runs", "prune_limit", MAX_SKIPPED)
            kept = kept[:MAX_SKIPPED]
        if bad is not None and int(bad[0]) > 0:
            self.note("runs with an invalid id were left alone", "bad_run_id", int(bad[0]))
        seen: set[str] = set()
        for (run_id,) in kept:
            if is_run_id(str(run_id)) and run_id not in seen:
                seen.add(str(run_id))
                self.examined += 1
                yield str(run_id)
        after: tuple[float, str] | None = None
        while True:
            if self.done >= MAX_DELETE and self._more(kept_open, cut, after):
                self.note("prune limit reached: deletions", "prune_limit", MAX_DELETE)
                return
            if self.examined >= MAX_EXAMINED and self._more(kept_open, cut, after):
                self.note("prune limit reached: runs examined", "prune_limit", MAX_EXAMINED)
                return
            if self.done >= MAX_DELETE or self.examined >= MAX_EXAMINED:
                return
            page = self._page(kept_open, cut, after, min(PAGE, MAX_EXAMINED - self.examined))
            if not page:
                return
            after = (float(page[-1][1]), str(page[-1][0]))
            for run_id, _ in page:
                if self.done >= MAX_DELETE:
                    self.note("prune limit reached: deletions", "prune_limit", MAX_DELETE)
                    return
                if is_run_id(str(run_id)) and str(run_id) not in seen:
                    self.examined += 1
                    yield str(run_id)

    def _page(
        self, kept_open: str, cut: str, after: tuple[float, str] | None, limit: int
    ) -> list[Any]:
        where = f"{_OLD_TERMINAL} AND NOT {kept_open}"
        args: list[object] = [cut]
        if after is not None:
            where += f" AND ({_SORT_KEY} > ? OR ({_SORT_KEY} = ? AND run_id > ?))"
            args += [after[0], after[0], after[1]]
        args.append(limit)
        with self.store.transaction() as conn:
            return conn.execute(
                f"SELECT run_id, {_SORT_KEY} FROM runs WHERE {where}"  # noqa: S608
                f" ORDER BY {_SORT_KEY}, run_id LIMIT ?",
                args,
            ).fetchall()

    def _more(self, kept_open: str, cut: str, after: tuple[float, str] | None) -> bool:
        """Is there at least one more candidate past ``after``? (A limit note is only worth
        writing when the limit actually left work undone.)"""
        return bool(self._page(kept_open, cut, after, 1))

    def one(self, run_id: str) -> PruneResult1 | None:
        dry = self.opts.dry_run
        if dry:
            if not self.store.lease_available(lease_name(run_id)):
                return PruneResult1(run_id, "skipped", "run_busy")
            lease = None
        else:
            lease = self.store.acquire_lease(lease_name(run_id))
            if lease is None:
                return PruneResult1(run_id, "skipped", "run_busy")
        try:
            verdict = _judge(self.store, run_id, self.cutoff)
            if verdict is None:
                return None
            action, reason = verdict
            if action != "delete":
                return PruneResult1(run_id, action, reason)
            if lease is None:
                return PruneResult1(run_id, "would_delete", None)
            try:
                remove_run_dir(self.root, run_id)
                _delete_rows(self.store, run_id, lease)
            except RemoveError as exc:
                return PruneResult1(run_id, "failed", exc.code)
            except OSError:
                return PruneResult1(run_id, "failed", "delete_failed")
            return PruneResult1(run_id, "deleted", None)
        finally:
            if lease is not None:
                try:
                    self.store.release_lease(lease)
                except ReviewRunError:
                    pass


def prune(root: Path | str, opts: PruneOptions) -> PruneResult:
    """One pass (see the module docstring). Raises ``ReviewRunError`` only for a state directory
    that cannot be opened. An audit record that cannot be written after deletions is kept in
    ``audit_error`` so the results are never lost. A dry run on a state
    directory that has no database reports nothing and creates nothing."""
    root = Path(root)
    out = PruneResult(opts.older_than_text, dry_run=opts.dry_run)
    if opts.dry_run and not (root / "state.db").exists():
        return out
    with Store.open(root, now=opts.now) as store:
        lease = None if opts.dry_run else store.acquire_lease(PRUNE_LEASE)
        if lease is None and not opts.dry_run:
            out.already_running = True
            return out
        keeper = None
        if lease is not None:
            keeper = LeaseKeeper(root, lease, opts.lease_interval)
            keeper.start()
        try:
            lost = keeper.lost.is_set if keeper is not None else (lambda: False)
            work = _Pass(root, store, opts, lost)
            for run_id in work.candidates():
                if lost():
                    work.note("prune lease lost: pass stopped", "lease_lost")
                    break
                try:
                    one = work.one(run_id)
                except ReviewRunError:
                    one = PruneResult1(run_id, "failed", "delete_failed")
                if one is not None:
                    out.results.append(one)
                    if one.result in ("deleted", "would_delete"):
                        work.done += 1
        finally:
            if keeper is not None:
                keeper.stop()
            if lease is not None:
                store.release_lease(lease)
    if not opts.dry_run and out.deleted > 0:
        # one record per invocation that deleted something (a daily no-op would only add noise)
        try:
            AuditWriter(root, now=opts.now).record(
                "prune",
                caller=opts.caller or Caller.resolve(None, stdin_tty=False),
                run_id=None,
                pr=None,
                inputs={"older_than": opts.older_than_text},
                result={"status": "done", "deleted_runs": out.deleted},
            )
        except ReviewRunError as exc:
            out.audit_error = exc
        except (OSError, ValueError):
            out.audit_error = ReviewRunError("failed", "the audit record could not be written")
    return out


__all__ = [
    "PruneOptions",
    "PruneResult",
    "PruneResult1",
    "RemoveError",
    "prune",
    "remove_run_dir",
    "resolve_retention",
]
