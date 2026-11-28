"""The throwaway worktree of the code run, through ``wtctl`` (interface.md, Code run steps 1 and 6).

A throwaway holds the PR's code, which is untrusted: nothing here runs, imports or follows
anything inside it. The only things done with its path are one ``lstat`` of the directory wtctl
reports (a plain directory of the invoking user, never a link) and, in the sandbox of #34, its
bind. It is created, listed and removed only by ``wtctl`` (never by deleting files here), and only
records that wtctl reports with *both* review-run labels (``owner=review-run`` and ``run=<id>`` of
the run at hand) count as ours.

The run stores the throwaway id on its row (``runs.throwaway_id``) *before* it calls wtctl (the
marker ``PENDING``), and again with the real id as soon as ``create`` returns. A terminal run that
still records one is a leak: ``reconcile`` finds it by that column and by the labels. Removing it
clears the column, so "recorded" and "leaked" are the same thing for a terminal run.

Everything a sibling prints is a closed code or a validated shape: the text of a message never
reaches the log, an audit record or an envelope.
"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

from .prefetch import LowerFailure, call_json

TOOL: Final = "wtctl"
OWNER_LABEL: Final = "owner=review-run"
#: ``runs.throwaway_id`` while ``wtctl create`` is in flight: a crash leaves a terminal run with it
#: and ``reconcile`` then looks the throwaway up by its labels.
PENDING: Final = "pending"
ID_RE: Final = re.compile(r"wt-[a-z2-7]{8}\Z")
SHA_RE: Final = re.compile(r"[0-9a-f]{40}\Z")
RUN_LABEL_RE: Final = re.compile(r"run=[A-Za-z0-9._:/#@+=,-]{0,256}\Z")
CREATE_TIMEOUT: Final = 300.0  # a fetch (wtctl's network_timeout is 120 s) and the checkout
REMOVE_TIMEOUT: Final = 120.0
LIST_TIMEOUT: Final = 60.0
RETRY_WAIT: Final = 2.0  # seconds before the one retry of a removal
MAX_LISTED: Final = 50  # records of one label lookup that are acted on
LEAK_LIMIT: Final = 5  # recorded leaks that skip the code run (``throwaway_leaks``)
_PATH_MAX: Final = 4096
_REFUSED_EXITS: Final = frozenset({11, 13})


@dataclass(frozen=True)
class Throwaway:
    """A throwaway wtctl created for this run: ``id`` (``wt-xxxxxxxx``) and the absolute path of
    its directory, validated as one plain directory component below ``base_dir``."""

    id: str
    path: str


class CreateSkip(Exception):
    """``create`` ended the step: ``reason`` is a code-run skip reason. ``orphan_possible`` says
    that wtctl may have left a record behind (the call was ended by the gateway, printed nothing
    usable, or reported a record that failed our checks) and the caller must look by label."""

    def __init__(self, reason: str, *, orphan_possible: bool = False, found: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.orphan_possible = orphan_possible
        self.found = found  # the id of a record that is ours but failed a check, if any


def run_label(run_id: str) -> str:
    return f"run={run_id}"


def _identity_args(actor: str, decision_ids: Sequence[str]) -> list[str]:
    args = ["--actor", actor]
    for decision in decision_ids:
        args += ["--decision-id", decision]
    return args


def create_argv(
    repo: str, head_sha: str, run_id: str, actor: str, decision_ids: Sequence[str]
) -> list[str]:
    """``wtctl create --throwaway ...`` of interface.md, Code run step 1 (``--source auto``)."""
    return [
        "create",
        "--throwaway",
        "--repo",
        repo,
        "--ref",
        head_sha,
        "--source",
        "auto",
        "--label",
        OWNER_LABEL,
        "--label",
        run_label(run_id),
        *_identity_args(actor, decision_ids),
        "--json",
    ]


def _labels(record: dict[str, Any]) -> list[str] | None:
    labels = record.get("labels")
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        return None
    return labels


def is_ours(record: object, run_id: str) -> bool:
    """A throwaway record that carries exactly this run's two review-run labels (and so is safe to
    remove): the id has wtctl's grammar and the type is ``throwaway``."""
    if not isinstance(record, dict):
        return False
    labels = _labels(record)
    return (
        labels is not None
        and isinstance(record.get("id"), str)
        and ID_RE.match(record["id"]) is not None
        and record.get("object_type") == "throwaway"
        and OWNER_LABEL in labels
        and run_label(run_id) in labels
    )


def _plain_path(path: object, throwaway_id: str, base_dir: object) -> str | None:
    """``path`` when it is ``<base_dir>/<id>`` with an absolute, normalized ``base_dir`` and no
    control character, NUL, ``..`` or empty component; else ``None``."""
    if not isinstance(path, str) or not isinstance(base_dir, str):
        return None
    for text in (path, base_dir):
        if not text.startswith("/") or len(text) > _PATH_MAX or not text.isprintable():
            return None
        if os.path.normpath(text) != text:
            return None
    if path != f"{base_dir.rstrip('/')}/{throwaway_id}":
        return None
    return path


def _is_plain_directory(path: str) -> bool:
    """One ``lstat``: a directory (never a link) of the invoking user, with no group or other
    permission bit (wtctl creates it with mode 0700)."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0


def _skip_for(failure: LowerFailure) -> CreateSkip:
    """The skip reason of a failed ``wtctl create`` (interface.md, Code run, closed set)."""
    if failure.exit_code is None:
        if failure.code == "tool_missing":
            return CreateSkip("wtctl_missing")
        return CreateSkip("throwaway_failed", orphan_possible=True)  # timeout, output too large
    if failure.exit_code in _REFUSED_EXITS:
        return CreateSkip("throwaway_refused")
    if failure.exit_code == 12 and failure.code == "ref_not_found":
        return CreateSkip("ref_unavailable")
    # An exit with no envelope (code ``failed``) or output that was not JSON may have been
    # killed half way: look by label. A printed error code means wtctl cleaned up itself.
    orphan = failure.code in ("failed", "invalid_output")
    return CreateSkip("throwaway_failed", orphan_possible=orphan)


def create(
    repo: str, head_sha: str, run_id: str, actor: str, decision_ids: Sequence[str]
) -> Throwaway:
    """Create the run's throwaway. Raises ``CreateSkip``; never returns an unverified record.

    The record must be an active throwaway of ``head_sha`` with this run's labels, whose path is
    ``<base_dir>/<id>`` and a plain directory. A record that is ours but fails a check is named in
    ``CreateSkip.found`` so the caller removes it (by id, through wtctl)."""
    argv = create_argv(repo, head_sha, run_id, actor, decision_ids)
    try:
        doc = call_json(TOOL, argv, timeout=CREATE_TIMEOUT)
    except LowerFailure as failure:
        raise _skip_for(failure) from None
    record = doc.get("record") if isinstance(doc, dict) else None
    if not is_ours(record, run_id):
        # Not a record we can vouch for (so none we remove by id); one may still exist by label.
        raise CreateSkip("throwaway_failed", orphan_possible=True)
    assert isinstance(record, dict)
    throwaway_id = str(record["id"])
    path = _plain_path(record.get("path"), throwaway_id, record.get("base_dir"))
    good = (
        path is not None
        and record.get("state") == "active"
        and record.get("ref") == head_sha
        and isinstance(doc, dict)
        and doc.get("dry_run") is False
        and _is_plain_directory(path)
    )
    if not good or path is None:
        raise CreateSkip("throwaway_failed", found=throwaway_id)
    return Throwaway(throwaway_id, path)


# -- listing and removal ------------------------------------------------------------------------


def find_ours(run_id: str) -> list[str]:
    """The ids of the live throwaway records that carry this run's two labels (``wtctl list
    --throwaways``). Raises ``LowerFailure`` when wtctl cannot answer or answers nonsense."""
    argv = [
        "list",
        "--throwaways",
        "--label",
        OWNER_LABEL,
        "--label",
        run_label(run_id),
        "--json",
    ]
    doc = call_json(TOOL, argv, timeout=LIST_TIMEOUT)
    records = doc.get("records") if isinstance(doc, dict) else None
    if not isinstance(records, list):
        raise LowerFailure(TOOL, 0, "invalid_output")
    found: list[str] = []
    for record in records:
        if is_ours(record, run_id) and record["id"] not in found:
            found.append(record["id"])
    return found[:MAX_LISTED]


def _retryable(failure: LowerFailure) -> bool:
    """``in_use`` (exit 20), ``partial`` (exit 1) and ``busy`` (exit 12) are tried once more."""
    return (
        (failure.exit_code == 20 and failure.reason == "in_use")
        or (failure.exit_code == 1 and failure.code == "partial")
        or (failure.exit_code == 12 and failure.code == "busy")
    )


def remove(
    throwaway_id: str,
    actor: str,
    decision_ids: Sequence[str],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """``wtctl remove <id> --actor ... --json``, retried once after ``RETRY_WAIT`` for ``in_use``,
    ``partial`` and ``busy``. ``True`` when the throwaway is gone (removed, already gone, or no
    such record: exit 10); ``False`` when it must be recorded as leaked. Only an id of wtctl's
    grammar is passed on."""
    if ID_RE.match(throwaway_id) is None:
        return False
    argv = ["remove", throwaway_id, *_identity_args(actor, decision_ids), "--json"]
    for attempt in (1, 2):
        try:
            doc = call_json(TOOL, argv, timeout=REMOVE_TIMEOUT)
        except LowerFailure as failure:
            if failure.exit_code == 10:
                return True  # no record: there is nothing left to leak
            if attempt == 1 and _retryable(failure):
                sleep(RETRY_WAIT)
                continue
            return False
        record = doc.get("record") if isinstance(doc, dict) else None
        return (
            isinstance(record, dict)
            and record.get("id") == throwaway_id
            and record.get("state") in ("removed", "gone")
        )
    return False  # pragma: no cover - the loop returns


def remove_all_ours(
    run_id: str,
    actor: str,
    decision_ids: Sequence[str],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, str | None]:
    """Remove every live throwaway that carries the run's labels: ``(all gone, id still left)``.
    A lookup that fails leaves the answer unknown, reported as not gone (id ``None``)."""
    try:
        ids = find_ours(run_id)
    except LowerFailure:
        return False, None
    left: str | None = None
    for throwaway_id in ids:
        if not remove(throwaway_id, actor, decision_ids, sleep=sleep) and left is None:
            left = throwaway_id
    return left is None, left


__all__ = [
    "CREATE_TIMEOUT",
    "CreateSkip",
    "LEAK_LIMIT",
    "OWNER_LABEL",
    "PENDING",
    "Throwaway",
    "create",
    "create_argv",
    "find_ours",
    "is_ours",
    "remove",
    "remove_all_ours",
    "run_label",
]
