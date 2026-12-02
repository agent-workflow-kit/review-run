"""The run store: ``state.db`` (SQLite, WAL), run ids, run directories, leases and the
compare-and-set primitives every run transition uses (interface.md, Runs, states and phases).

Rules this module enforces:

* The state root, ``runs/`` and each run directory are private (0700, owner only, never a
  symlink); ``state.db`` is 0600. A violation is ``state_unsafe`` (exit 12).
* Every statement is parameterized. Column names that reach SQL come only from closed tuples in
  this module, never from callers' data.
* Every write is one ``BEGIN IMMEDIATE`` transaction, so a killed process leaves either the old
  or the new state, never half of one.
* A transition is an ``UPDATE ... WHERE`` keyed on ``(state, phase, awaited_run)`` (``Expect``):
  it succeeds for exactly one of any number of racing processes, the rest get ``False`` and read
  the stored row. Terminal writers must also hold the run's lease.
* Migrations are additive only; a database newer than this code is ``schema_newer`` (exit 12).

The state root is a parameter; ``default_state_root`` follows the XDG rule of interface.md,
Files. The config has no state-root key.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Self

from . import procid, signals
from .errors import ReviewRunError
from .fsmodes import DIR_MODE, FILE_MODE, ensure_private_dir
from .store_schema import JSON_COLUMNS, MIGRATIONS, check_additive

LEASE_TTL_SECONDS = 300
LEASE_RENEW_SECONDS = 60
BUSY_TIMEOUT_MS = 5000
ID_ATTEMPTS = 16
MIN_PREFIX = 4
MAX_MATCHES_LISTED = 50

_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
_RUN_ID_RE = re.compile(r"^rr-[a-z2-7]{8}\Z")
_REF_BODY_RE = re.compile(r"^[a-z2-7]*\Z")

IdGenerator = Callable[[], str]
Clock = Callable[[], dt.datetime]
IsAlive = Callable[[procid.ProcIdentity], bool | None]


# ---------------------------------------------------------------- ids and time


def generate_run_id() -> str:
    """``rr-`` plus 8 base32 characters from the operating system's generator (40 bits)."""
    return "rr-" + "".join(_ALPHABET[b & 31] for b in secrets.token_bytes(8))


def is_run_id(text: str) -> bool:
    return _RUN_ID_RE.match(text) is not None


def format_time(moment: dt.datetime) -> str:
    """UTC RFC 3339 with a ``Z`` and millisecond precision (fixed width: strings sort by time)."""
    utc = moment.astimezone(dt.UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


# The latest timestamp a row carries besides ``updated_at``: what a run stored before schema
# version 3 shows as its ``updated_at`` until it is next written (runs.py derives the same value).
UPDATED_AT_FALLBACK_SQL = (
    "max(created_at, COALESCE(escalated_at, ''), COALESCE(cancel_requested_at, ''),"
    " COALESCE(finished_at, ''))"
)


def touch(now: str) -> tuple[str, tuple[str, str]]:
    """The assignment every write to a ``runs`` row includes, and its two parameters.

    ``updated_at`` becomes the later of ``now`` and the previous value plus one millisecond, so
    it rises with every write even when the clock stands still or steps back (a poller that
    stored the value never misses a second write in the same millisecond). A stored value that
    is not a time restarts from ``now``.
    """
    sql = (
        "updated_at = max(?, COALESCE(strftime('%Y-%m-%dT%H:%M:%fZ',"
        f" COALESCE(updated_at, {UPDATED_AT_FALLBACK_SQL}), '+0.001 seconds'), ?))"
    )
    return sql, (now, now)


def default_state_root(env: Mapping[str, str] | None = None) -> Path:
    """``$XDG_STATE_HOME/review-run`` or ``~/.local/state/review-run``."""
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME")
    if base and os.path.isabs(base):
        return Path(base) / "review-run"
    return Path(env.get("HOME") or os.path.expanduser("~")) / ".local" / "state" / "review-run"


def lease_name(run_id: str) -> str:
    return f"run:{run_id}"


RECONCILE_LEASE = "reconcile"
PRUNE_LEASE = "prune"


# ---------------------------------------------------------------- errors


class LeaseLostError(ReviewRunError):
    """A write that required the run's lease found it held by someone else."""

    def __init__(self) -> None:
        super().__init__("internal", "the run lease is no longer held by this process")


def _unsafe() -> ReviewRunError:
    return ReviewRunError("failed", "state path is unsafe", reason="state_unsafe")


def _translate(exc: sqlite3.Error) -> ReviewRunError:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (code & 0xFF) in (5, 6):
        return ReviewRunError("internal", "state.db is busy; try again")
    if code is not None and (code & 0xFF) in (11, 26):
        return ReviewRunError("internal", "state.db is corrupt or not a database")
    return ReviewRunError("internal", f"state.db error: {type(exc).__name__}")


# ---------------------------------------------------------------- data classes


@dataclass(frozen=True)
class Expect:
    """The compare-and-set key: the ``(state, phase, awaited_run)`` the caller read."""

    state: str
    phase: str | None
    awaited_run: int | None


@dataclass(frozen=True)
class NewRun:
    run_id: str
    pr: str
    repo: str
    head_sha: str
    mode: str
    skill: str
    labels: tuple[str, ...] = ()
    previous_run: str | None = None
    hooks: tuple[str, ...] = ()
    actor: str | None = None
    decision_ids: tuple[str, ...] = ()
    config_sha256: str | None = None
    runner: procid.ProcIdentity | None = None  # default: this process


@dataclass(frozen=True)
class NewEvent:
    """One outbox row written in a terminal transaction."""

    event_id: str
    hook: str
    payload: dict[str, Any]
    audit: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Run:
    run_id: str
    pr: str
    repo: str
    head_sha: str
    state: str
    phase: str | None
    reason: str | None
    exit_code: int | None
    mode: str
    skill: str
    labels: tuple[str, ...]
    previous_run: str | None
    agent_id: str | None
    csession_id: str | None
    awaited_run: int | None
    escalated_run: int | None
    finalized_run: int | None
    hooks: list[Any]
    actor: str | None
    decision_ids: list[Any]
    draft_id: str | None
    anchor: dict[str, Any] | None
    created_at: str
    escalated_at: str | None
    escalation_reason: str | None
    escalation_exit_code: int | None
    escalation_at: str | None
    escalation_awaited_run: int | None
    cancel_requested_at: str | None
    cancel_actor: str | None
    cancel_exit_code: int | None
    finished_at: str | None
    artifact_path: str | None
    artifact_sha256: str | None
    artifact_size: int | None
    original_sha256: str | None
    summary: dict[str, Any] | None
    failure: dict[str, Any] | None
    warnings: list[Any]
    teardown: str | None
    runner_pid: int | None
    runner_start: str | None
    launcher_pid: int | None
    launcher_start: str | None
    launch_started_at: str | None
    throwaway_id: str | None
    config_sha256: str | None
    # Schema version 3; NULL for a row not written since the migration (see ``touch``).
    updated_at: str | None = None

    @property
    def key(self) -> Expect:
        return Expect(self.state, self.phase, self.awaited_run)


@dataclass(frozen=True)
class Lease:
    name: str
    token: str
    holder: procid.ProcIdentity
    expires_at: str


@dataclass(frozen=True)
class LeaseInfo:
    name: str
    holder: str
    acquired_at: str
    expires_at: str


# Columns a caller may set through ``update_fields`` (never the ones transitions own).
FREE_COLUMNS = frozenset(
    {
        "head_sha",
        "agent_id",
        "csession_id",
        "awaited_run",
        "escalated_run",
        "finalized_run",
        "hooks",
        "actor",
        "decision_ids",
        "draft_id",
        "anchor",
        "artifact_path",
        "artifact_sha256",
        "artifact_size",
        "original_sha256",
        "summary",
        "failure",
        "teardown",
        "runner_pid",
        "runner_start",
        "launcher_pid",
        "launcher_start",
        "launch_started_at",
        "throwaway_id",
        "config_sha256",
    }
)
_LIVE_STATES = ("running", "escalated")  # terminal runs are immutable in the store
_NON_SESSION_PHASES = ("prefetch", "code_run", "session")


def _encode(column: str, value: Any) -> Any:
    if column in JSON_COLUMNS and value is not None:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    return value


def _decode(column: str, value: Any) -> Any:
    if column in JSON_COLUMNS and value is not None:
        return json.loads(value)
    return value


MAX_TOLERANT_JSON = 1024 * 1024  # a JSON column longer than this is not decoded on a read path


def _decode_tolerant(column: str, value: Any) -> Any:
    """``_decode`` for read paths: too long, too deeply nested or not JSON gives None."""
    if column in JSON_COLUMNS and isinstance(value, str | bytes) and len(value) > MAX_TOLERANT_JSON:
        return None
    try:
        return _decode(column, value)
    except (ValueError, TypeError, RecursionError):
        return None


def _lenient_text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- state root


def ensure_state_root(root: Path) -> None:
    """Create ``root`` (and missing ancestors) and make it private; ``runs/`` inside it too."""
    path = Path(root)
    if not path.is_absolute():
        raise ValueError("the state root must be an absolute path")
    missing: list[Path] = []
    probe = path.parent
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    for ancestor in reversed(missing):
        try:
            ancestor.mkdir(mode=DIR_MODE, exist_ok=True)
        except OSError:
            raise _unsafe() from None
    ensure_private_dir(path)
    ensure_private_dir(path / "runs")


def _prepare_db_file(path: Path) -> None:
    """Create ``state.db`` as 0600 (``O_EXCL``) or verify and tighten an existing one."""
    # An existing file is never opened here: closing any descriptor on it would drop the POSIX
    # locks SQLite holds through this process's other connections to the same file.
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            fd = os.open(
                path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_CREAT | os.O_EXCL, FILE_MODE
            )
        except FileExistsError:  # created meanwhile by another process: verify it below
            info = None
        except OSError:
            raise _unsafe() from None
        else:
            os.close(fd)  # a new file: no lock of this process can exist on it yet
            return
    except OSError:
        raise _unsafe() from None
    if info is None:
        try:
            info = os.lstat(path)
        except OSError:
            raise _unsafe() from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise _unsafe()  # a symlink, a directory or a foreign file
    if stat.S_IMODE(info.st_mode) != FILE_MODE:
        try:
            os.chmod(path, FILE_MODE)
        except OSError:
            raise _unsafe() from None


# ---------------------------------------------------------------- the store

#: The count behind ``Store.leaked_throwaway_count``: runs without a live runner that still
#: record a throwaway.
LEAKED_THROWAWAY_SQL = (
    "SELECT COUNT(*) FROM runs WHERE state IN ('done', 'failed', 'escalated')"
    " AND throwaway_id IS NOT NULL"
)


# A row is listed only when its key is cursor-valid, exactly as ``runs.parse_cursor`` reads it
# (fixed-width created_at with hour 00-23, minute and second 00-59 and a real calendar date from
# year 0001, a run id of the grammar), so the last key read can always be a cursor. COALESCE:
# strftime is NULL for an impossible date, which must read as "not valid" (so NOT counts it).
_KEY_VALID_SQL = (
    "COALESCE(created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]"
    ":[0-9][0-9].[0-9][0-9][0-9]Z'"
    " AND created_at >= '0001-01-01T00:00:00.000Z'"
    " AND substr(created_at, 12, 2) <= '23'"
    " AND substr(created_at, 15, 2) <= '59'"
    " AND substr(created_at, 18, 2) <= '59'"
    " AND strftime('%Y-%m-%dT%H:%M:%S', substr(created_at, 1, 19)) = substr(created_at, 1, 19)"
    " AND run_id GLOB 'rr-[a-z2-7][a-z2-7][a-z2-7][a-z2-7][a-z2-7][a-z2-7][a-z2-7][a-z2-7]', 0)"
)


def _connect_read_only(path: Path, *, timeout: float) -> sqlite3.Connection:
    """Open ``path`` read-only, creating nothing (the caller has checked the file).

    With no -wal/-shm beside it no run is live, and a plain read-only open of a WAL database would
    create both; ``immutable=1`` opens it without creating anything. When either exists (a run may
    be live or crashed) they are already there, so ``mode=ro`` is used. A writer that starts
    between the check and the open is the one residual race of the immutable case.
    """
    # a leading "//" would read as a URI authority: one slash, then the rest
    escaped = (
        ("/" + str(path).lstrip("/")).replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    )
    quiet = not any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm"))
    flags = "mode=ro&immutable=1" if quiet else "mode=ro"
    return sqlite3.connect(f"file:{escaped}?{flags}", uri=True, timeout=timeout)


def _unavailable(reason: str, found: int | None = None) -> ReviewRunError:
    messages = {
        "store_absent": "there is no review-run store to read",
        "store_older": "the review-run store is older than this review-run; a regular command"
        " migrates it",
        "store_newer": "the review-run store is newer than this review-run; upgrade review-run",
    }
    details = None if found is None else {"found": found, "known": len(MIGRATIONS)}
    return ReviewRunError("unavailable", messages[reason], reason=reason, details=details)


def _peek_connection(root: Path | str) -> sqlite3.Connection | None:
    """The read-only connection of the dry run's peeks, or ``None`` when there is nothing to
    read (no ``state.db``, or one that cannot be opened). Creates, migrates and chmods nothing
    (immutable when no ``-wal`` or ``-shm`` file exists, so no side file is created). The file is
    checked as ``Store.open`` does (``state_unsafe`` for a symlink, a directory or a foreign
    file) and a newer schema is ``schema_newer``, so the dry run ends as a real run would."""
    path = Path(root) / "state.db"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise _unsafe() from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise _unsafe()
    # exactly one of -wal/-shm: a read-only open would create the other, so the database is not
    # opened in place at all (no information; nothing is created)
    siblings = [os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm")]
    if siblings.count(True) == 1:
        return None
    try:
        conn = _connect_read_only(path, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        found = _read_version(conn)
        if found > len(MIGRATIONS):
            _raise_newer(found, len(MIGRATIONS))
    except sqlite3.Error:
        pass  # unreadable: nothing to read, and no newer schema was seen
    except BaseException:
        conn.close()
        raise
    return conn


def check_store_compatible(root: Path | str) -> None:
    """The store check of a real run's ``Store.open``, with no side effect (issue #137): the
    dry run calls it whatever the plan needs from the store. Raises ``state_unsafe`` or
    ``schema_newer`` exactly as ``Store.open`` does; a missing, unreadable or older store is
    fine (a real run would create or migrate it, a dry run never does)."""
    conn = _peek_connection(root)
    if conn is not None:
        conn.close()


def peek_leaked_throwaway_count(root: Path | str) -> int:
    """``Store.leaked_throwaway_count`` for the dry run, with no side effect (see
    ``_peek_connection``). A missing file, table or column (an older schema) and any other
    ``sqlite3.Error`` count as no leak."""
    conn = _peek_connection(root)
    if conn is None:
        return 0
    try:
        return int(conn.execute(LEAKED_THROWAWAY_SQL).fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


class Store:
    """One connection to ``state.db``. Not shared between threads or processes."""

    def __init__(
        self,
        root: Path,
        conn: sqlite3.Connection,
        *,
        now: Clock,
        id_generator: IdGenerator,
        is_alive: IsAlive,
    ) -> None:
        self.root = root
        self._conn = conn
        self._now = now
        self._gen = id_generator
        self._is_alive = is_alive

    # -- opening

    @classmethod
    def open(
        cls,
        root: Path | str,
        *,
        now: Clock | None = None,
        id_generator: IdGenerator | None = None,
        is_alive: IsAlive | None = None,
        migrations: tuple[tuple[str, ...], ...] = MIGRATIONS,
    ) -> Self:
        """Open (creating if needed) the store under ``root`` and migrate it.

        Raises ``ReviewRunError``: ``state_unsafe`` (exit 12) for an unsafe root, directory or
        file; ``schema_newer`` (exit 12) for a database newer than ``migrations``.
        """
        root = Path(root)
        ensure_state_root(root)
        db_path = root / "state.db"
        _prepare_db_file(db_path)
        try:
            conn = sqlite3.connect(
                str(db_path),
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,  # explicit transactions only
            )
        except sqlite3.Error as exc:
            raise _translate(exc) from exc
        try:
            _configure(conn)
            _migrate(conn, migrations)
        except BaseException:
            conn.close()
            raise
        return cls(
            root,
            conn,
            now=now or (lambda: dt.datetime.now(dt.UTC)),
            id_generator=id_generator or generate_run_id,
            is_alive=is_alive or procid.check,
        )

    @classmethod
    def open_read_only(cls, root: Path | str, *, now: Clock | None = None) -> Self:
        """Open an existing, current store for reading and nothing else (``list --read-only``).

        Creates, migrates, chmods and locks nothing: no directory, no file, no side file (see
        ``_connect_read_only``). Raises ``ReviewRunError``: ``unavailable`` (exit 23) with reason
        ``store_absent`` (no root, no ``state.db``, one with no schema, or exactly one of its
        ``-wal``/``-shm`` files: opening it would create the other), ``store_older`` or
        ``store_newer`` (``details`` hold both versions); ``state_unsafe`` (exit 12) for a root
        that is not a directory of the user's own or a database that is not a regular file of
        the user's own, as every command checks.
        """
        root = Path(root)
        db_path = root / "state.db"
        try:
            root_info = os.lstat(root)
            db_info = os.lstat(db_path)
        except FileNotFoundError:
            raise _unavailable("store_absent") from None
        except OSError:
            raise _unsafe() from None
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.geteuid():
            raise _unsafe()
        if not stat.S_ISREG(db_info.st_mode) or db_info.st_uid != os.geteuid():
            raise _unsafe()
        # exactly one of -wal/-shm: a read-only open would create the other, so the database is
        # not opened in place at all (as ``_peek_connection``; nothing is created)
        siblings = [os.path.lexists(f"{db_path}{suffix}") for suffix in ("-wal", "-shm")]
        if siblings.count(True) == 1:
            raise _unavailable("store_absent")
        try:
            conn = _connect_read_only(db_path, timeout=BUSY_TIMEOUT_MS / 1000)
        except sqlite3.Error as exc:
            raise _translate(exc) from exc
        try:
            conn.isolation_level = None
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.execute("PRAGMA cell_size_check = ON")
            found = _read_version(conn)
            if found == 0:
                raise _unavailable("store_absent")
            if found < len(MIGRATIONS):
                raise _unavailable("store_older", found)
            if found > len(MIGRATIONS):
                raise _unavailable("store_newer", found)
        except sqlite3.Error as exc:
            conn.close()
            raise _translate(exc) from exc
        except BaseException:
            conn.close()
            raise
        return cls(
            root,
            conn,
            now=now or (lambda: dt.datetime.now(dt.UTC)),
            id_generator=generate_run_id,
            is_alive=procid.check,
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def db_path(self) -> Path:
        return self.root / "state.db"

    def schema_version(self) -> int:
        return _read_version(self._conn)

    # -- transactions

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` ... ``COMMIT``; rolled back on any exception.

        For modules that add their own tables or queries; always pass values as parameters.
        """
        # A signal waits for the end of the transaction (a deferred section): the commit or the
        # rollback always completes, the signal is raised after it (issue #27).
        with signals.deferred():
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise _translate(exc) from exc
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException as exc:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                if isinstance(exc, sqlite3.Error):
                    raise _translate(exc) from exc
                raise

    # -- run directories

    def runs_dir(self) -> Path:
        ensure_private_dir(self.root / "runs")
        return self.root / "runs"

    def run_dir(self, run_id: str) -> Path:
        """The private directory ``runs/<run id>`` (created 0700, a looser one tightened)."""
        if not is_run_id(run_id):
            raise ValueError("not a run id")
        base = self.runs_dir()
        ensure_private_dir(base / run_id)
        return base / run_id

    # -- ids

    def reserve_id(self) -> str:
        """Reserve a fresh run id in ``ids``. A reserved id is never allocated again."""
        for _ in range(ID_ATTEMPTS):
            candidate = self._gen()
            if not is_run_id(candidate):
                raise ReviewRunError("internal", "the id generator produced a malformed id")
            with self.transaction() as conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO ids (run_id, reserved_at) VALUES (?, ?)",
                    (candidate, format_time(self._now())),
                )
                if cur.rowcount == 1:
                    return candidate
        raise ReviewRunError("internal", "no free run id after repeated collisions")

    @contextmanager
    def _lenient(self) -> Iterator[None]:
        """Read TEXT columns with invalid UTF-8 as replacement characters, not an error."""
        previous = self._conn.text_factory
        self._conn.text_factory = _lenient_text
        try:
            yield
        finally:
            self._conn.text_factory = previous

    def resolve_run_id(self, ref: str) -> str:
        """Resolve a run id or a unique prefix of at least 4 characters (``rr-`` optional).

        Raises ``usage`` (exit 2) for a malformed or too short ref, ``not_found`` (10) and
        ``ambiguous`` (21, ``details.matches`` lists the ids).
        """
        body = ref[3:] if ref.startswith("rr-") else ref
        if not _REF_BODY_RE.match(body) or len(body) > 8:
            raise ReviewRunError("usage", "not a run id or run id prefix")
        if len(body) < MIN_PREFIX:
            raise ReviewRunError(
                "usage",
                f"a run id prefix needs at least {MIN_PREFIX} characters",
                details={"min": MIN_PREFIX},
            )
        with self._lenient():
            rows = self._conn.execute(
                "SELECT run_id FROM runs WHERE substr(run_id, 4, ?) = ? ORDER BY run_id LIMIT ?",
                (len(body), body, MAX_MATCHES_LISTED + 1),
            ).fetchall()
        matches = [str(r[0]) for r in rows]
        if not matches:
            raise ReviewRunError("not_found", "no such run")
        if len(matches) > 1:
            raise ReviewRunError(
                "ambiguous",
                "the run id prefix matches several runs",
                details={
                    "matches": matches[:MAX_MATCHES_LISTED],
                    "truncated": len(matches) > MAX_MATCHES_LISTED,
                },
            )
        return matches[0]

    # -- runs

    def create_run(self, new: NewRun) -> Run:
        """Insert the run (``running``, phase ``prefetch``) and its labels in one transaction.

        The id must have been reserved with ``reserve_id``; a second run with the same id is
        refused by the primary key.
        """
        runner = new.runner or procid.current()
        now = format_time(self._now())
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM ids WHERE run_id = ?", (new.run_id,)).fetchone() is None:
                raise ReviewRunError("internal", "the run id was never reserved")
            conn.execute(
                "INSERT INTO runs (run_id, pr, repo, head_sha, state, phase, mode, skill,"
                " previous_run, hooks, actor, decision_ids, created_at, runner_pid, runner_start,"
                " config_sha256, updated_at) VALUES (?, ?, ?, ?, 'running', 'prefetch', ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new.run_id,
                    new.pr,
                    new.repo,
                    new.head_sha,
                    new.mode,
                    new.skill,
                    new.previous_run,
                    _encode("hooks", list(new.hooks)),
                    new.actor,
                    _encode("decision_ids", list(new.decision_ids)),
                    now,
                    runner.pid,
                    runner.start,
                    new.config_sha256,
                    now,
                ),
            )
            conn.executemany(
                "INSERT INTO labels (run_id, position, key, value) VALUES (?, ?, ?, ?)",
                [
                    (new.run_id, i, *(label.partition("=")[0::2]))
                    for i, label in enumerate(new.labels)
                ],
            )
        run = self.get_run(new.run_id)
        assert run is not None
        return run

    def get_run(self, run_id: str, *, tolerant: bool = False) -> Run | None:
        """The run, or None. ``tolerant`` (read paths only) turns a JSON column that does not
        decode (or is too long or too deeply nested) into None, and invalid UTF-8 in text into
        replacement characters, so one corrupt row cannot break ``list``."""
        # Named columns only: a newer schema may have added more (additive migrations).
        names = [f.name for f in fields(Run) if f.name != "labels"]
        sql = f"SELECT {', '.join(names)} FROM runs WHERE run_id = ?"  # noqa: S608 (closed names)
        with self._lenient() if tolerant else nullcontext():
            row = self._conn.execute(sql, (run_id,)).fetchone()
            if row is None:
                return None
            label_rows = self._conn.execute(
                "SELECT key, value FROM labels WHERE run_id = ? ORDER BY position", (run_id,)
            ).fetchall()
        decode = _decode_tolerant if tolerant else _decode
        values = {n: decode(n, v) for n, v in zip(names, row, strict=True)}
        labels = tuple(f"{k}={v}" for k, v in label_rows)
        return Run(labels=labels, **values)

    def list_run_ids(
        self,
        *,
        states: Sequence[str] = (),
        pr: str | None = None,
        repo: str | None = None,
        labels: Sequence[str] = (),
        head: str | None = None,
        since: str | None = None,
        after: tuple[str, str] | None = None,
        limit: int = 100,
    ) -> tuple[list[str], bool]:
        """``list_run_keys`` without the ``created_at`` values."""
        keys, more = self.list_run_keys(
            states=states,
            pr=pr,
            repo=repo,
            labels=labels,
            head=head,
            since=since,
            after=after,
            limit=limit,
        )
        return [run_id for run_id, _ in keys], more

    @staticmethod
    def _filter_clauses(
        states: Sequence[str],
        pr: str | None,
        repo: str | None,
        labels: Sequence[str],
        head: str | None,
    ) -> tuple[list[str], list[Any]]:
        where: list[str] = []
        args: list[Any] = []
        if states:
            where.append(f"state IN ({', '.join('?' for _ in states)})")
            args.extend(states)
        if pr is not None:
            where.append("pr = ?")
            args.append(pr)
        if repo is not None:
            where.append("repo = ?")
            args.append(repo)
        for label in labels:
            key, eq, value = label.partition("=")
            if eq:
                where.append(
                    "EXISTS (SELECT 1 FROM labels l WHERE l.run_id = runs.run_id"
                    " AND l.key = ? AND l.value = ?)"
                )
                args.extend((key, value))
            else:
                where.append(
                    "EXISTS (SELECT 1 FROM labels l WHERE l.run_id = runs.run_id AND l.key = ?)"
                )
                args.append(key)
        if head is not None:
            # CASE is lazy: json_extract never sees a malformed anchor.
            where.append(
                "(head_sha = ? OR CASE WHEN json_valid(anchor)"
                " THEN json_extract(anchor, '$.head_sha') END = ?)"
            )
            args.extend((head, head))
        return where, args

    def count_unlistable_runs(
        self,
        *,
        states: Sequence[str] = (),
        pr: str | None = None,
        repo: str | None = None,
        labels: Sequence[str] = (),
        head: str | None = None,
        since: str | None = None,
    ) -> int:
        """Rows matching the filters that ``list_run_keys`` leaves out because their key is not
        cursor-valid (for the "skipped N unreadable run(s)" line). Read-only."""
        where, args = self._filter_clauses(states, pr, repo, labels, head)
        if since is not None:
            where.append("created_at >= ?")
            args.append(since)
        where.append(f"NOT {_KEY_VALID_SQL}")
        with self._lenient():
            row = self._conn.execute(
                f"SELECT COUNT(*) FROM runs WHERE {' AND '.join(where)}",  # noqa: S608
                args,
            ).fetchone()
        return int(row[0])

    def list_run_keys(
        self,
        *,
        states: Sequence[str] = (),
        pr: str | None = None,
        repo: str | None = None,
        labels: Sequence[str] = (),
        head: str | None = None,
        since: str | None = None,
        after: tuple[str, str] | None = None,
        limit: int = 100,
    ) -> tuple[list[tuple[str, str]], bool]:
        """``(run id, created_at)`` newest first (``created_at`` descending, then run id
        ascending: a total order, since both never change), filters ANDed.

        ``labels`` entries are ``k=v`` (exact pair) or ``k`` (any value); ``head`` matches
        ``head_sha`` or the anchor's head; ``since`` is a ``format_time`` string; ``after`` is a
        ``(created_at, run id)`` key: only runs strictly after it in this order are returned (the
        run need not exist). Read-only. Returns the keys and whether more than ``limit`` matched.
        """
        where, args = self._filter_clauses(states, pr, repo, labels, head)
        if since is not None:
            where.append("created_at >= ?")
            args.append(since)
        if after is not None:
            where.append("(created_at < ? OR (created_at = ? AND run_id > ?))")
            args.extend((after[0], after[0], after[1]))
        where.append(_KEY_VALID_SQL)
        clause = f" WHERE {' AND '.join(where)}"
        with self._lenient():
            rows = self._conn.execute(
                f"SELECT run_id, created_at FROM runs{clause}"  # noqa: S608
                " ORDER BY created_at DESC, run_id LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
        keys = [(str(r[0]), str(r[1])) for r in rows]
        return keys[:limit], len(keys) > limit

    def update_fields(
        self,
        run_id: str,
        expect: Expect,
        /,
        *,
        lease: Lease | None = None,
        no_cancel: bool = False,
        exclusive_agent: bool = False,
        **fields: Any,
    ) -> bool:
        """Set ``FREE_COLUMNS`` on a run whose key still equals ``expect`` (one compare-and-set).

        Several columns change in one transaction (for example ``agent_id``, ``csession_id`` and
        ``awaited_run`` at launch). ``False`` when the row no longer has that key. Terminal runs
        are immutable: ``expect`` must name a ``running`` or ``escalated`` run, and the update
        itself refuses other rows. With ``lease`` the run's lease is checked in the same
        transaction (``LeaseLostError`` when it is no longer held). With ``no_cancel`` the update
        also needs ``cancel_requested_at`` to be null, so a recorded cancellation makes it
        return ``False`` and the caller ends the run ``canceled`` instead. With
        ``exclusive_agent`` (needs ``agent_id`` among the fields) the update also needs that no
        other run stores the same agent, checked in the same statement: of two runs that race for
        one agent only one wins.
        """
        if expect.state not in _LIVE_STATES:
            raise ValueError("a terminal run cannot change")
        if exclusive_agent and not isinstance(fields.get("agent_id"), str):
            raise ValueError("exclusive_agent needs an agent_id")
        if not fields:
            raise ValueError("no fields to set")
        _check_columns(fields, FREE_COLUMNS)
        with self.transaction() as conn:
            if lease is not None:
                _require_lease(conn, lease, run_id)
            return (
                _cas(
                    conn,
                    run_id,
                    expect,
                    fields,
                    no_cancel=no_cancel,
                    exclusive_agent=exclusive_agent,
                    now=format_time(self._now()),
                )
                == 1
            )

    def advance_phase(
        self,
        run_id: str,
        expect: Expect,
        phase: str,
        /,
        *,
        lease: Lease | None = None,
        **fields: Any,
    ) -> bool:
        """Move a ``running`` run to ``prefetch``, ``code_run`` or ``session`` (never
        ``finalize``: see ``begin_finalize``). Optional ``FREE_COLUMNS`` change with it; with
        ``lease`` the lease is checked in the same transaction."""
        if phase not in _NON_SESSION_PHASES:
            raise ValueError("advance_phase cannot enter this phase")
        if expect.state != "running":
            raise ValueError("only a running run changes phase")
        if expect.phase == "finalize":
            raise ValueError("a run cannot leave finalize")
        _check_columns(fields, FREE_COLUMNS)
        with self.transaction() as conn:
            if lease is not None:
                _require_lease(conn, lease, run_id)
            return (
                _cas(
                    conn,
                    run_id,
                    expect,
                    {**fields, "phase": phase},
                    now=format_time(self._now()),
                )
                == 1
            )

    def begin_finalize(self, run_id: str, expect: Expect, *, lease: Lease) -> bool:
        """Move into phase ``finalize``; succeeds only while no cancellation is recorded."""
        if expect.state != "running" or expect.phase == "finalize":
            raise ValueError("finalize starts from a running run outside finalize")
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            return (
                _cas(
                    conn,
                    run_id,
                    expect,
                    {"phase": "finalize"},
                    no_cancel=True,
                    now=format_time(self._now()),
                )
                == 1
            )

    def assert_holds(
        self, run_id: str, lease: Lease, phases: tuple[str, ...] = ("session", "finalize")
    ) -> None:
        """Authoritative check, in the database, that ``lease`` is still the run's lease and the
        run is still ``running`` in one of ``phases``; ``LeaseLostError`` otherwise. Used before a
        file of the run directory is replaced, since the keeper's flag lags behind a takeover."""
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            row = conn.execute(
                "SELECT state, phase FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None or row[0] != "running" or row[1] not in phases:
                raise LeaseLostError()

    def request_cancel(self, run_id: str, expect: Expect, *, actor: str, exit_code: int) -> bool:
        """Record a cancellation, keyed on the key the canceler read.

        Succeeds only while the run is ``escalated`` or ``running`` outside ``finalize`` and no
        cancellation is recorded yet.
        """
        if not (
            expect.state == "escalated"
            or (expect.state == "running" and expect.phase != "finalize")
        ):
            return False
        now = format_time(self._now())
        with self.transaction() as conn:
            return (
                _cas(
                    conn,
                    run_id,
                    expect,
                    {
                        "cancel_requested_at": now,
                        "cancel_actor": actor,
                        "cancel_exit_code": exit_code,
                    },
                    no_cancel=True,
                    now=now,
                )
                == 1
            )

    def begin_resume(self, run_id: str, expect: Expect, *, lease: Lease, awaited_run: int) -> bool:
        """``escalated`` to ``running`` (phase ``session``) with ``awaited_run`` set. The caller
        holds the run's lease (interface.md, Resume: ``resume`` holds it throughout).

        The escalation's reason, exit code and time move to the escalation record. Refused while
        a cancellation is recorded or the row changed since ``expect``."""
        if expect.state != "escalated":
            raise ValueError("resume starts from an escalated run")
        touch_sql, touch_args = touch(format_time(self._now()))
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            moved = conn.execute(
                "UPDATE runs SET state = 'running', phase = 'session', awaited_run = ?,"
                " escalation_reason = reason, escalation_exit_code = exit_code,"
                " escalation_at = escalated_at, escalation_awaited_run = awaited_run,"
                f" reason = NULL, exit_code = NULL, escalated_at = NULL, {touch_sql}"
                " WHERE run_id = ? AND state = ? AND phase IS ? AND awaited_run IS ?"
                " AND cancel_requested_at IS NULL",
                (awaited_run, *touch_args, run_id, expect.state, expect.phase, expect.awaited_run),
            )
            return moved.rowcount == 1

    def resume_started(
        self,
        run_id: str,
        *,
        lease: Lease,
        previous_awaited: int,
        awaited_run: int,
        fields: Mapping[str, Any] | None = None,
    ) -> bool:
        """The resumed session started: set ``awaited_run`` to its run and clear the record.

        ``fields`` (``FREE_COLUMNS``: the resume's ``actor``, ``hooks`` and ``decision_ids``)
        change in the same transaction, so a resume that never started leaves them as they were.
        """
        extra = dict(fields or {})
        _check_columns(extra, FREE_COLUMNS - {"awaited_run"})
        assignments = "".join(f", {column} = ?" for column in extra)
        touch_sql, touch_args = touch(format_time(self._now()))
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            cur = conn.execute(
                "UPDATE runs SET awaited_run = ?, escalation_reason = NULL,"
                " escalation_exit_code = NULL, escalation_at = NULL,"
                f" escalation_awaited_run = NULL{assignments}, {touch_sql}"
                " WHERE run_id = ? AND state = 'running' AND phase = 'session'"
                " AND awaited_run IS ?",
                (
                    awaited_run,
                    *(_encode(c, v) for c, v in extra.items()),
                    *touch_args,
                    run_id,
                    previous_awaited,
                ),
            )
            return cur.rowcount == 1

    def resume_revert(self, run_id: str, *, lease: Lease, awaited_run: int) -> bool:
        """The reverse compare-and-set: back to ``escalated`` with the stored escalation values.

        ``False`` when the row moved (a recorded cancellation included: the caller then ends the
        run ``canceled`` itself).
        """
        touch_sql, touch_args = touch(format_time(self._now()))
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            cur = conn.execute(
                "UPDATE runs SET state = 'escalated', phase = NULL,"
                " awaited_run = escalation_awaited_run, reason = escalation_reason,"
                " exit_code = escalation_exit_code, escalated_at = escalation_at,"
                " escalation_reason = NULL, escalation_exit_code = NULL, escalation_at = NULL,"
                f" escalation_awaited_run = NULL, {touch_sql}"
                " WHERE run_id = ? AND state = 'running' AND phase = 'session'"
                " AND awaited_run IS ? AND cancel_requested_at IS NULL"
                " AND escalation_at IS NOT NULL",
                (*touch_args, run_id, awaited_run),
            )
            return cur.rowcount == 1

    def end_run(
        self,
        run_id: str,
        expect: Expect,
        *,
        lease: Lease,
        state: str,
        reason: str | None,
        exit_code: int | None,
        fields: Mapping[str, Any] | None = None,
        events: Sequence[NewEvent] = (),
        warning: str | None = None,
    ) -> bool:
        """The terminal (or ``escalated``) compare-and-set, with its outbox events, in one
        transaction. The caller must hold the run's lease. ``done`` and ``escalated`` are
        refused while a cancellation is recorded (only ``failed`` may end such a run). ``False``
        when another process already moved the row. ``expect`` must name a ``running`` or
        ``escalated`` run: terminal runs are immutable.

        ``done`` takes ``reason=None, exit_code=0``; ``failed`` and ``escalated`` take a
        non-empty ``reason`` and an integer ``exit_code``. Which reason goes with which state is
        the caller's mapping (#9 and #11 own it); the store checks only the shape. A ``warning``
        (a closed code) is appended to the run's warnings in the same transaction.
        """
        if state not in ("done", "failed", "escalated"):
            raise ValueError("end_run ends a run as done, failed or escalated")
        if expect.state not in _LIVE_STATES:
            raise ValueError("a terminal run cannot change")
        if state == "done":
            if reason is not None or exit_code != 0 or isinstance(exit_code, bool):
                raise ValueError("a done run has no reason and exit code 0")
        elif (
            not isinstance(reason, str)
            or not reason
            or not isinstance(exit_code, int)
            or isinstance(exit_code, bool)
        ):
            raise ValueError("a failed or escalated run needs a reason and an integer exit code")
        if lease.name != lease_name(run_id):
            raise ValueError("the lease belongs to another run")
        extra = dict(fields or {})
        _check_columns(extra, FREE_COLUMNS)
        now = format_time(self._now())
        sets: dict[str, Any] = {
            **extra,
            "state": state,
            "phase": None,
            "reason": reason,
            "exit_code": exit_code,
        }
        if state == "escalated":
            sets["escalated_at"] = now
        else:
            sets["finished_at"] = now
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            if _cas(conn, run_id, expect, sets, no_cancel=(state != "failed"), now=now) != 1:
                return False
            if warning is not None:
                _append_warning(conn, run_id, warning, now)
            held = [
                f"{k}={v}"
                for k, v in conn.execute(
                    "SELECT key, value FROM labels WHERE run_id = ? ORDER BY position", (run_id,)
                )
            ]
            for event in events:
                # a ``label`` change may have committed since the payload was built: the labels
                # in the payload are those held in this transaction
                payload = (
                    {**event.payload, "labels": held}
                    if "labels" in event.payload
                    else event.payload
                )
                conn.execute(
                    "INSERT INTO events (event_id, run_id, hook, payload, audit, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event.event_id,
                        run_id,
                        event.hook,
                        json.dumps(payload),
                        json.dumps(list(event.audit)),
                        now,
                    ),
                )
            return True

    def touch_run(self, conn: sqlite3.Connection, run_id: str) -> None:
        """Advance ``updated_at`` only, inside the caller's transaction (for a change that lives
        in a child table, such as the labels)."""
        touch_sql, touch_args = touch(format_time(self._now()))
        conn.execute(f"UPDATE runs SET {touch_sql} WHERE run_id = ?", (*touch_args, run_id))

    def add_warning(self, run_id: str, code: str, *, lease: Lease | None = None) -> None:
        """Append a closed warning code once (idempotent, race-safe); with ``lease`` the lease is
        checked in the same transaction."""
        now = format_time(self._now())
        with self.transaction() as conn:
            if lease is not None:
                _require_lease(conn, lease, run_id)
            _append_warning(conn, run_id, code, now)

    def set_teardown(self, run_id: str, status: str, *, lease: Lease) -> bool:
        """Record the state of the agent teardown (``done``, ``pending`` or ``failed``). Teardown
        follows the terminal transaction, so this is the one write allowed on a terminal run; it
        needs the run's lease and touches nothing else. ``False`` when the run does not exist."""
        if status not in ("done", "pending", "failed"):
            raise ValueError("teardown is done, pending or failed")
        if lease.name != lease_name(run_id):
            raise ValueError("the lease belongs to another run")
        touch_sql, touch_args = touch(format_time(self._now()))
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            cur = conn.execute(
                f"UPDATE runs SET teardown = ?, {touch_sql} WHERE run_id = ?",
                (status, *touch_args, run_id),
            )
            return cur.rowcount == 1

    # -- outbox

    def pending_events(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Undelivered events (or those with pending audit records), oldest first."""
        sql = (
            "SELECT event_id, run_id, hook, payload, audit, audit_pending, attempts, delivered"
            " FROM events WHERE (delivered = 0 OR audit_pending = 1)"
        )
        params: tuple[Any, ...] = ()
        if run_id is not None:
            sql += " AND run_id = ?"
            params = (run_id,)
        rows = self._conn.execute(sql + " ORDER BY created_at, event_id", params).fetchall()
        return [
            {
                "event_id": r[0],
                "run_id": r[1],
                "hook": r[2],
                "payload": json.loads(r[3]),
                "audit": json.loads(r[4]),
                "audit_pending": bool(r[5]),
                "attempts": r[6],
                "delivered": bool(r[7]),
            }
            for r in rows
        ]

    def mark_event(
        self, event_id: str, *, delivered: bool | None = None, audit_done: bool | None = None
    ) -> None:
        with self.transaction() as conn:
            if delivered:
                conn.execute("UPDATE events SET delivered = 1 WHERE event_id = ?", (event_id,))
            if audit_done:
                conn.execute("UPDATE events SET audit_pending = 0 WHERE event_id = ?", (event_id,))

    def record_attempt(self, event_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE events SET attempts = attempts + 1 WHERE event_id = ?", (event_id,)
            )

    def pending_event_run_ids(self, limit: int) -> list[str]:
        """Run ids with undelivered events or pending audit records, oldest event first."""
        rows = self._conn.execute(
            "SELECT run_id FROM events WHERE delivered = 0 OR audit_pending = 1"
            " GROUP BY run_id ORDER BY MIN(created_at), run_id LIMIT ?",
            (limit,),
        ).fetchall()
        return [str(r[0]) for r in rows]

    # -- scans of ``reconcile`` (read-only; ids only, rows are read one by one, tolerantly)

    def live_run_ids(self, limit: int) -> list[str]:
        """``running`` and ``escalated`` runs, oldest first."""
        with self._lenient():
            rows = self._conn.execute(
                "SELECT run_id FROM runs WHERE state IN ('running', 'escalated')"
                " ORDER BY created_at, run_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def agent_in_use(self, agent_id: str, *, besides: str) -> bool:
        """Whether a run other than ``besides`` stores ``agent_id`` (label recovery never adopts
        an agent another run already owns)."""
        with self._lenient():
            row = self._conn.execute(
                "SELECT 1 FROM runs WHERE agent_id = ? AND run_id <> ? LIMIT 1",
                (agent_id, besides),
            ).fetchone()
        return row is not None

    def teardown_run_ids(self, limit: int) -> list[str]:
        """Terminal runs whose agent teardown is ``pending`` or ``failed``, oldest first; a run
        with the warning ``agent_mismatch`` (a look-alike agent, never retried) is left out, so it
        cannot take a place from a newer run."""
        with self._lenient():
            rows = self._conn.execute(
                "SELECT run_id FROM runs WHERE state IN ('done', 'failed')"
                " AND teardown IN ('pending', 'failed') AND agent_id IS NOT NULL"
                " AND COALESCE(warnings, '') NOT LIKE '%\"agent_mismatch\"%'"
                " ORDER BY created_at, run_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def leaked_throwaways(self, limit: int) -> list[tuple[str, str]]:
        """``(run id, throwaway id)`` of runs that still record a throwaway (its removal failed, or
        the run ended before it ran), oldest first: terminal runs and escalated ones (an escalated
        run has no live runner). A ``running`` run's throwaway is its own business and is not
        listed."""
        with self._lenient():
            rows = self._conn.execute(
                "SELECT run_id, throwaway_id FROM runs"
                " WHERE state IN ('done', 'failed', 'escalated')"
                " AND throwaway_id IS NOT NULL ORDER BY created_at, run_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def leaked_throwaway_count(self) -> int:
        """How many runs without a live runner still record a throwaway (terminal or escalated:
        the ``throwaway_leaks`` skip)."""
        with self._lenient():
            row = self._conn.execute(LEAKED_THROWAWAY_SQL).fetchone()
        return int(row[0])

    def set_throwaway(
        self, run_id: str, value: str | None, *, lease: Lease, only_if: str | None = None
    ) -> bool:
        """Record (or, with ``None``, clear) the run's throwaway under its lease, whatever the
        run's state: the removal of a leaked one follows the terminal transaction. With
        ``only_if`` the column must hold exactly that value. ``False`` when nothing changed."""
        if lease.name != lease_name(run_id):
            raise ValueError("the lease belongs to another run")
        touch_sql, touch_args = touch(format_time(self._now()))
        sql = f"UPDATE runs SET throwaway_id = ?, {touch_sql} WHERE run_id = ?"
        params: list[Any] = [value, *touch_args, run_id]
        if only_if is not None:
            sql += " AND throwaway_id = ?"
            params.append(only_if)
        with self.transaction() as conn:
            _require_lease(conn, lease, run_id)
            return conn.execute(sql, params).rowcount == 1

    def terminal_run_ids(self, limit: int) -> list[str]:
        """The newest terminal runs."""
        with self._lenient():
            rows = self._conn.execute(
                "SELECT run_id FROM runs WHERE state IN ('done', 'failed')"
                " ORDER BY created_at DESC, run_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    # -- repair counters

    def bump_attempts(self, kind: str, key: str) -> int:
        """Count one failed repair pass of ``kind`` (``teardown`` or ``audit``) for ``key``."""
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO repair_attempts (kind, key, attempts) VALUES (?, ?, 1)"
                " ON CONFLICT (kind, key) DO UPDATE SET attempts = attempts + 1",
                (kind, key),
            )
            row = conn.execute(
                "SELECT attempts FROM repair_attempts WHERE kind = ? AND key = ?", (kind, key)
            ).fetchone()
            return int(row[0])

    def clear_attempts(self, kind: str, key: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM repair_attempts WHERE kind = ? AND key = ?", (kind, key))

    def sweep_failures(self, prefix: str) -> dict[str, int]:
        """Failed prompt sweeps per run id (``repair_attempts`` rows of kind ``teardown`` whose
        key is ``prefix`` + the run id)."""
        rows = self._conn.execute(
            "SELECT key, attempts FROM repair_attempts WHERE kind = 'teardown'"
            " AND substr(key, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchall()
        return {str(k)[len(prefix) :]: int(n) for k, n in rows}

    def stuck_teardowns(self, minimum: int) -> int:
        """Runs whose teardown is not done after ``minimum`` or more failed retries."""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM repair_attempts a JOIN runs r ON r.run_id = a.key"
            " WHERE a.kind = 'teardown' AND a.attempts >= ?"
            " AND (r.teardown IS NULL OR r.teardown != 'done')",
            (minimum,),
        ).fetchone()
        return int(row[0])

    def stuck_audit(self, minimum: int) -> int:
        """Events whose audit records are still pending after ``minimum`` or more passes."""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM repair_attempts a JOIN events e ON e.event_id = a.key"
            " WHERE a.kind = 'audit' AND a.attempts >= ? AND e.audit_pending = 1",
            (minimum,),
        ).fetchone()
        return int(row[0])

    # -- leases

    def acquire_lease(
        self,
        name: str,
        *,
        holder: procid.ProcIdentity | None = None,
        ttl_seconds: int = LEASE_TTL_SECONDS,
    ) -> Lease | None:
        """Take the lease ``name`` or return ``None`` (never waits).

        Free, expired (not renewed for the TTL) or held by a process that is verifiably gone
        (PID and start time) counts as available. A live holder, or one whose liveness cannot be
        read, keeps it until it expires.
        """
        holder = holder or procid.current()
        with self.transaction() as conn:
            now = self._now()  # read under the write lock: BEGIN may have waited seconds
            row = conn.execute(
                "SELECT holder, expires_at FROM leases WHERE name = ?", (name,)
            ).fetchone()
            if row is not None and row[1] > format_time(now):
                owner = procid.ProcIdentity.parse(row[0])
                alive = self._is_alive(owner) if owner is not None else None  # unreadable: keep
                if alive is not False:
                    return None
            lease = Lease(
                name,
                secrets.token_hex(16),
                holder,
                format_time(now + dt.timedelta(seconds=ttl_seconds)),
            )
            conn.execute(
                "INSERT INTO leases (name, token, holder, acquired_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (name) DO UPDATE SET token = excluded.token,"
                " holder = excluded.holder, acquired_at = excluded.acquired_at,"
                " expires_at = excluded.expires_at",
                (name, lease.token, holder.text(), format_time(now), lease.expires_at),
            )
            return lease

    def renew_lease(self, lease: Lease, *, ttl_seconds: int = LEASE_TTL_SECONDS) -> Lease | None:
        """Extend the lease; ``None`` when it was taken over (the holder must stop)."""
        expires = format_time(self._now() + dt.timedelta(seconds=ttl_seconds))
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE leases SET expires_at = ? WHERE name = ? AND token = ?",
                (expires, lease.name, lease.token),
            )
            if cur.rowcount != 1:
                return None
        return Lease(lease.name, lease.token, lease.holder, expires)

    def release_lease(self, lease: Lease) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM leases WHERE name = ? AND token = ?", (lease.name, lease.token)
            )
            return cur.rowcount == 1

    def lease_available(self, name: str) -> bool:
        """Whether ``acquire_lease`` would succeed now (a read; nothing is taken)."""
        row = self._conn.execute(
            "SELECT holder, expires_at FROM leases WHERE name = ?", (name,)
        ).fetchone()
        if row is None or row[1] <= format_time(self._now()):
            return True
        owner = procid.ProcIdentity.parse(row[0])
        return owner is not None and self._is_alive(owner) is False

    def lease_info(self, name: str) -> LeaseInfo | None:
        row = self._conn.execute(
            "SELECT name, holder, acquired_at, expires_at FROM leases WHERE name = ?", (name,)
        ).fetchone()
        return None if row is None else LeaseInfo(*row)


# ---------------------------------------------------------------- helpers


def _check_columns(fields: Mapping[str, Any], allowed: frozenset[str]) -> None:
    bad = sorted(set(fields) - allowed)
    if bad:
        raise ValueError(f"column not settable here: {bad[0]}")


def _require_lease(conn: sqlite3.Connection, lease: Lease, run_id: str) -> None:
    if lease.name != lease_name(run_id):
        raise ValueError("the lease belongs to another run")
    row = conn.execute("SELECT token FROM leases WHERE name = ?", (lease.name,)).fetchone()
    if row is None or row[0] != lease.token:
        raise LeaseLostError()


def _cas(
    conn: sqlite3.Connection,
    run_id: str,
    expect: Expect,
    sets: Mapping[str, Any],
    *,
    no_cancel: bool = False,
    exclusive_agent: bool = False,
    now: str | None = None,
) -> int:
    """``UPDATE runs SET <sets> WHERE <key>``; column names are checked by the callers against
    closed sets or are the fixed transition columns below. ``exclusive_agent``: no other run
    stores the ``agent_id`` being set. ``now`` (``format_time``) feeds ``updated_at``."""
    allowed = FREE_COLUMNS | {
        "state",
        "phase",
        "reason",
        "exit_code",
        "escalated_at",
        "finished_at",
        "cancel_requested_at",
        "cancel_actor",
        "cancel_exit_code",
    }
    _check_columns(sets, allowed)
    touch_sql, touch_args = touch(now if now is not None else format_time(dt.datetime.now(dt.UTC)))
    assignments = ", ".join([*(f"{column} = ?" for column in sets), touch_sql])
    sql = (
        f"UPDATE runs SET {assignments} WHERE run_id = ? AND state = ? AND phase IS ?"
        " AND awaited_run IS ? AND state IN ('running', 'escalated')"
        + (" AND cancel_requested_at IS NULL" if no_cancel else "")
        + (
            " AND NOT EXISTS (SELECT 1 FROM runs AS other"
            " WHERE other.agent_id = ? AND other.run_id <> ?)"
            if exclusive_agent
            else ""
        )
    )
    params = [_encode(c, v) for c, v in sets.items()]
    params += [*touch_args, run_id, expect.state, expect.phase, expect.awaited_run]
    if exclusive_agent:
        params += [sets["agent_id"], run_id]
    return conn.execute(sql, params).rowcount


def _append_warning(conn: sqlite3.Connection, run_id: str, code: str, now: str) -> None:
    """Append a closed warning code once, inside the caller's transaction."""
    row = conn.execute("SELECT warnings FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        return
    current = json.loads(row[0])
    if code not in current:
        touch_sql, touch_args = touch(now)
        conn.execute(
            f"UPDATE runs SET warnings = ?, {touch_sql} WHERE run_id = ?",
            (json.dumps(current + [code]), *touch_args, run_id),
        )


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL (a persistent setting). SQLite does not run the busy handler for this
    switch when another connection is mid-open, so retry for the busy timeout ourselves."""
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            break
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    if row is None or str(row[0]).lower() != "wal":
        raise ReviewRunError("internal", "state.db cannot use WAL mode")


def _configure(conn: sqlite3.Connection) -> None:
    try:
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("PRAGMA cell_size_check = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_MS)}")
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        try:
            conn.enable_load_extension(False)
        except AttributeError:  # a build without extension support is the safe case
            pass
    except sqlite3.Error as exc:
        raise _translate(exc) from exc


def _read_version(conn: sqlite3.Connection) -> int:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "schema_version" not in tables:
        if tables - {"sqlite_sequence"}:
            raise ReviewRunError("internal", "state.db is not a review-run database")
        return 0
    row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return 0 if row is None else int(row[0])


def _migrate(conn: sqlite3.Connection, migrations: tuple[tuple[str, ...], ...]) -> None:
    """Apply missing migrations, each with its version bump in one ``BEGIN IMMEDIATE``.

    The version is read again under the write lock, so racing processes apply each step once.
    """
    for statements in migrations:
        check_additive(statements)
    known = len(migrations)
    try:
        found = _read_version(conn)
        if found > known:
            _raise_newer(found, known)
        while found < known:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = _read_version(conn)
                if found > known:
                    _raise_newer(found, known)
                if found < known:
                    for sql in migrations[found]:
                        conn.execute(sql)
                    conn.execute(
                        "INSERT INTO schema_version (id, version) VALUES (1, ?)"
                        " ON CONFLICT (id) DO UPDATE SET version = excluded.version",
                        (found + 1,),
                    )
                    found += 1
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except sqlite3.Error as exc:
        raise _translate(exc) from exc


def _raise_newer(found: int, known: int) -> None:
    raise ReviewRunError(
        "failed",
        f"state.db schema v{found} is newer than this review-run (v{known}); upgrade review-run",
        reason="schema_newer",
        details={"found": found, "known": known},
    )


__all__ = [
    "LEASE_RENEW_SECONDS",
    "LEASE_TTL_SECONDS",
    "PRUNE_LEASE",
    "RECONCILE_LEASE",
    "Expect",
    "Lease",
    "LeaseInfo",
    "LeaseLostError",
    "NewEvent",
    "NewRun",
    "Run",
    "Store",
    "check_store_compatible",
    "default_state_root",
    "ensure_state_root",
    "format_time",
    "generate_run_id",
    "is_run_id",
    "lease_name",
    "peek_leaked_throwaway_count",
]
