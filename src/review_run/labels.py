"""``label add`` and ``label remove``: change the labels of a live run (interface.md, ``label``
and Labels; design decisions D-37 and D-39; issue #50).

One invocation is one store transaction (``BEGIN IMMEDIATE``) that re-reads the run, refuses a
terminal one, computes what changes and writes it. The labels live in their own table, so no
compare-and-set on the run row and no run lease is needed: the transaction serializes against a
terminal transition, and a blocking ``run`` that holds its lease for the whole session is never
waited for. Nothing else of the run is touched except ``updated_at``, which advances with every
change (a poller must see it), no hook fires and no sibling tool is called; the
labels the agent was launched with stay as they were.

* ``add`` appends the pairs the run does not hold yet; ``remove`` deletes every occurrence of the
  given pairs. Both are idempotent: a pair that needs no change is ``skipped``.
* The grammar, the reserved keys and the bound of 60 labels are those of ``run --label``
  (``preflight.check_labels``); a label's text is never echoed into an error.
* After a change is committed one ``label`` audit record is written (like ``prune``): a failure
  to write it is returned in ``audit_error`` and the change stays.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from . import runs
from .audit import AuditWriter, Caller
from .errors import ReviewRunError
from .outcome import Rendered
from .preflight import MAX_LABELS, check_labels
from .sanitizer import sanitize_inline
from .store import Run, Store

Op = Literal["add", "remove"]
_LIVE: Final = ("running", "escalated")


@dataclass(frozen=True)
class LabelOptions:
    """Who changes the labels, and whether to only report."""

    caller: Caller
    dry_run: bool = False
    now: Callable[[], dt.datetime] | None = None


@dataclass(frozen=True)
class LabelResult:
    """The run as stored after the command and what the command did. ``audit_error`` is set when
    the change was committed but its audit record could not be written."""

    run: Run
    op: Op
    applied: tuple[str, ...]
    skipped: tuple[str, ...]
    dry_run: bool
    audit_error: ReviewRunError | None = None

    @property
    def changed(self) -> bool:
        return bool(self.applied) and not self.dry_run


def _terminal(state: str) -> ReviewRunError:
    return ReviewRunError(
        "refused",
        "the run is terminal; its labels cannot change",
        reason="run_terminal",
        details={"state": state},
    )


def _too_many() -> ReviewRunError:
    return ReviewRunError(
        "usage", "too many labels", reason="too_many_labels", details={"max": MAX_LABELS}
    )


def _split(labels: Sequence[str]) -> tuple[str, ...]:
    """The checked labels, each once, in argument order (repeated arguments count once, so
    they are dropped before ``check_labels`` validates the grammar, the reserved keys and the
    count)."""
    return check_labels(tuple(dict.fromkeys(labels)))


def _apply(
    store: Store, run_id: str, op: Op, wanted: tuple[str, ...], *, write: bool
) -> tuple[tuple[str, ...], tuple[str, ...], Run]:
    """Inside one transaction: re-read the run, decide, and write when ``write``. The run is
    read in the same transaction, so a prune right after the commit cannot lose it."""
    with store.transaction() as conn:
        row = conn.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise ReviewRunError("not_found", "no such run")
        if row[0] not in _LIVE:
            raise _terminal(str(row[0]))
        stored = conn.execute(
            "SELECT position, key, value FROM labels WHERE run_id = ? ORDER BY position",
            (run_id,),
        ).fetchall()
        held = {f"{k}={v}" for _, k, v in stored}
        if op == "add":
            applied = tuple(x for x in wanted if x not in held)
            skipped = tuple(x for x in wanted if x in held)
            if len(stored) + len(applied) > MAX_LABELS:
                raise _too_many()
            if write and applied:
                start = max((p for p, _, _ in stored), default=-1) + 1
                conn.executemany(
                    "INSERT INTO labels (run_id, position, key, value) VALUES (?, ?, ?, ?)",
                    [
                        (run_id, start + i, *(label.partition("=")[0::2]))
                        for i, label in enumerate(applied)
                    ],
                )
        else:
            applied = tuple(x for x in wanted if x in held)
            skipped = tuple(x for x in wanted if x not in held)
            if write and applied:
                conn.executemany(
                    "DELETE FROM labels WHERE run_id = ? AND key = ? AND value = ?",
                    [(run_id, *(label.partition("=")[0::2])) for label in applied],
                )
        if write and applied:
            # the labels are a child table but part of the run object: advance ``updated_at``
            # in the same transaction
            store.touch_run(conn, run_id)
        run = store.get_run(run_id)  # the same connection: it sees this transaction's writes
        if run is None:  # unreachable: the row was read above under the write lock
            raise ReviewRunError("not_found", "no such run")
    return applied, skipped, run


def change_labels(
    root: Path, ref: str, op: Op, labels: Sequence[str], options: LabelOptions
) -> LabelResult:
    """Add or remove ``labels`` on the run ``ref`` (an id or a unique prefix)."""
    if op not in ("add", "remove"):
        raise ValueError("op is add or remove")
    wanted = _split(labels)
    if not wanted:
        raise ReviewRunError("usage", "at least one label is required")
    with Store.open(root, now=options.now) as store:
        run_id = store.resolve_run_id(ref)
        applied, skipped, run = _apply(store, run_id, op, wanted, write=not options.dry_run)
    result = LabelResult(run, op, applied, skipped, options.dry_run)
    if applied and not options.dry_run:
        try:
            AuditWriter(root, now=options.now).record(
                "label",
                caller=options.caller,
                run_id=run.run_id,
                pr=run.pr,
                inputs={"op": op, "labels": list(applied)},
                result={"status": "done", "applied": len(applied)},
            )
        except ReviewRunError as exc:
            return LabelResult(run, op, applied, skipped, False, exc)
        except (OSError, ValueError):
            failure = ReviewRunError("failed", "the audit record could not be written")
            return LabelResult(run, op, applied, skipped, False, failure)
    return result


def render_label(result: LabelResult, *, as_json: bool) -> Rendered:
    """What ``label`` prints: ``{run, action, changed, applied, skipped, dry_run}`` (``--json``)
    or the run's summary with those facts. Exit 0 whenever it printed."""
    obj = runs.run_object(result.run)
    if as_json:
        document: dict[str, Any] = {
            "schema_version": runs.SCHEMA_VERSION,
            "run": obj,
            "action": result.op,
            "changed": result.changed,
            "applied": list(result.applied),
            "skipped": list(result.skipped),
            "dry_run": result.dry_run,
        }
        return Rendered(runs.dump(document), 0)
    lines = [f"action: {result.op}"]
    if result.dry_run:
        lines.append("dry run: yes")
    lines.append(f"changed: {'yes' if result.changed else 'no'}")
    names = (
        (("would apply", result.applied), ("would skip", result.skipped))
        if result.dry_run
        else (("applied", result.applied), ("skipped", result.skipped))
    )
    for name, items in names:
        for item in items:
            lines.append(f"{name}: {sanitize_inline(item)}")
    return Rendered(runs.human_run(obj) + "\n".join(lines) + "\n", 0)


__all__ = ["LabelOptions", "LabelResult", "change_labels", "render_label"]
