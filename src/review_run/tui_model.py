"""The view model of ``review-run tui`` (interface.md, TUI; design D-43): pure functions.

No ``curses`` import and no I/O. Every function turns run objects (``list`` and ``show`` data)
into lines of text that fit a width. All text that comes from a run passes through the sanitizer
first (``safe``), and every returned line is checked once more by ``_final_guard``, so no control
character, ESC or bidirectional control can reach the terminal from here.
"""

from __future__ import annotations

import datetime as dt
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from review_run.sanitizer import sanitize_inline

ELLIPSIS = "~"
MIN_COLS = 20
MIN_LINES = 3
MAX_LABEL_TEXT = 400
_SEP = "  "

# Fixed list columns (width includes nothing else); PR and LABELS take what is left.
_ID_W = 11
_STATE_W = 9
_AGE_W = 4
_UPD_W = 4
_PR_MAX = 40
_PR_MIN = 12
_LABELS_MIN = 10
_LABELS_ROOM = 20
_DETAIL_INDENT = 14


# ---------------------------------------------------------------- width


def char_width(ch: str) -> int:
    """Display columns of one character: 0 for combining marks, 2 for East Asian wide and
    fullwidth characters, else 1. Control characters never get here (``safe`` removes them)."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def clip(text: str, width: int) -> str:
    """``text`` cut to at most ``width`` columns; a cut ends with ``~`` (inside the width)."""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    if width == 1:
        return ELLIPSIS
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + ELLIPSIS


def fit(text: str, width: int) -> str:
    """``text`` clipped and padded with spaces to exactly ``width`` columns."""
    out = clip(text, width)
    return out + " " * (max(width, 0) - text_width(out))


# ---------------------------------------------------------------- safety


def _final_guard(line: str) -> str:
    """Defense in depth: anything of a ``C*`` category or a line separator becomes ``?``."""
    return "".join(
        "?"
        if unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        else ch
        for ch in line
    )


def safe(value: object, limit: int = 200) -> str:
    """One line of untrusted text: through the sanitizer (control characters, ESC, bidirectional
    and other invisible characters become ``<U+XXXX>``; TAB and LF too), then the final guard.
    Non-strings are shown as ``?`` (a stored value of the wrong type is not trusted)."""
    if not isinstance(value, str):
        return "?"
    return _final_guard(sanitize_inline(value, limit))


def wrap(text: str, width: int) -> list[str]:
    """``text`` (one line, already safe) hard-wrapped into lines of at most ``width`` columns."""
    if width <= 0:
        return []
    lines: list[str] = []
    cur: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width and cur:
            lines.append("".join(cur))
            cur, used = [], 0
        if w > width:  # a wide character in a width of 1: cannot be shown
            continue
        cur.append(ch)
        used += w
    lines.append("".join(cur))
    return lines


# ---------------------------------------------------------------- time


def _parse_ts(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def format_age(value: object, now: dt.datetime) -> str:
    """Seconds, minutes, hours, days or years (``s``, ``m``, ``h``, ``d``, ``y``) as one number
    and a unit; ``now`` under a second; ``?`` when the time is unreadable or in the future; ``-``
    when absent."""
    if value is None:
        return "-"
    then = _parse_ts(value)
    if then is None:
        return "?"
    seconds = (now - then).total_seconds()
    if seconds < 0:
        return "?"
    s = int(seconds)
    if s < 1:
        return "now"
    for limit, div, unit in ((60, 1, "s"), (3600, 60, "m"), (86400, 3600, "h")):
        if s < limit:
            return f"{s // div}{unit}"
    days = s // 86400
    return f"{days}d" if days < 365 else f"{min(days // 365, 99)}y"


# ---------------------------------------------------------------- run list


def _labels_text(obj: Mapping[str, Any]) -> str:
    raw = obj.get("labels")
    if not isinstance(raw, list):
        return ""
    return ",".join(safe(x, 100) for x in raw[:60])


def _cells(obj: Mapping[str, Any], now: dt.datetime) -> dict[str, str]:
    return {
        "id": safe(obj.get("run_id"), 40),
        "state": safe(obj.get("state"), 20),
        "age": format_age(obj.get("created_at"), now),
        "upd": format_age(obj.get("updated_at"), now),
        "pr": safe(obj.get("pr"), 200),
        "labels": _labels_text(obj)[:MAX_LABEL_TEXT],
    }


def _layout(
    avail: int, runs: Iterable[Mapping[str, Any]], now: dt.datetime
) -> list[tuple[str, int]]:
    """The columns that fit ``avail`` columns, in order, with their widths."""
    cols: list[tuple[str, int]] = []
    used = 0
    for name, w in (("id", _ID_W), ("state", _STATE_W), ("age", _AGE_W), ("upd", _UPD_W)):
        need = w + (len(_SEP) if cols else 0)
        if used + need > avail:
            break
        cols.append((name, w))
        used += need
    else:
        rest = avail - used - len(_SEP)
        if rest >= _PR_MIN:
            cells = [_cells(r, now) for r in runs]
            pr_len = max((text_width(c["pr"]) for c in cells), default=0)
            room = rest - len(_SEP) - _LABELS_ROOM  # keep some room for the labels
            cap = room if room >= _PR_MIN else rest
            pr_w = max(min(pr_len, _PR_MAX, cap), min(_PR_MIN, rest))
            cols.append(("pr", pr_w))
            labels_w = rest - pr_w - len(_SEP)
            if labels_w >= _LABELS_MIN:
                cols.append(("labels", labels_w))
    if not cols:
        cols.append(("id", max(avail, 0)))
    return cols


def _join(parts: list[str], cols: list[tuple[str, int]], width: int) -> str:
    line = _SEP.join(fit(p, w) for p, (_, w) in zip(parts, cols, strict=True)).rstrip()
    return _final_guard(clip(line, width))


_HEADS = {"id": "ID", "state": "STATE", "age": "AGE", "upd": "UPD", "pr": "PR", "labels": "LABELS"}


def list_lines(
    runs: Sequence[Mapping[str, Any]],
    width: int,
    now: dt.datetime,
    selected: int | None = None,
) -> tuple[str, list[str]]:
    """The column header and one line per run, each at most ``width`` columns. The selected row
    starts with ``>``, the others with a space (two columns: the marker and a space)."""
    avail = width - 2
    cols = _layout(avail, runs, now)
    header = clip("  " + _join([_HEADS[n] for n, _ in cols], cols, avail), width)
    lines = []
    for i, obj in enumerate(runs):
        cells = _cells(obj, now)
        marker = "> " if i == selected else "  "
        lines.append(clip(marker + _join([cells[n] for n, _ in cols], cols, avail), width))
    return header, lines


# ---------------------------------------------------------------- run detail


def _kv(label: str, value: object, width: int) -> list[str]:
    text = value if isinstance(value, str) else ("-" if value is None else str(value))
    body = wrap(safe(text, 400), max(width - _DETAIL_INDENT, 1))
    out = []
    for i, part in enumerate(body):
        head = (label + ":").ljust(_DETAIL_INDENT) if i == 0 and label else " " * _DETAIL_INDENT
        out.append(_final_guard(clip(head + part, width)))
    return out


def _counts(raw: object) -> str:
    if not isinstance(raw, Mapping):
        return "?"
    return " ".join(f"{safe(k, 20)}={safe(str(v), 10)}" for k, v in sorted(raw.items())[:10])


def detail_lines(obj: Mapping[str, Any] | None, width: int) -> list[str]:
    """The lines of the run detail view: facts, counts and closed codes only. Never the review
    text, the artifact path or a failure pointer."""
    if obj is None:
        return ["run no longer exists"]
    rows: list[tuple[str, object]] = [
        ("run", obj.get("run_id")),
        ("pr", obj.get("pr")),
        ("repo", obj.get("repo")),
        ("state", obj.get("state")),
        ("phase", obj.get("phase")),
        ("reason", obj.get("reason")),
        ("exit code", obj.get("exit_code")),
        ("mode", obj.get("mode")),
        ("skill", obj.get("skill")),
        (
            "head",
            (obj.get("head_sha") or "")[:12] if isinstance(obj.get("head_sha"), str) else None,
        ),
        ("created", obj.get("created_at")),
        ("updated", obj.get("updated_at")),
    ]
    for key in ("escalated_at", "finished_at"):
        if obj.get(key):
            rows.append((key.removesuffix("_at"), obj.get(key)))
    labels = obj.get("labels")
    label_items = [safe(x, 100) for x in labels[:60]] if isinstance(labels, list) else []
    warnings = obj.get("warnings")
    warn_items = [safe(x, 40) for x in warnings[:20]] if isinstance(warnings, list) else []
    lines: list[str] = []
    for label, value in rows:
        lines += _kv(label, value, width)
    lines += _kv("labels", label_items[0] if label_items else "-", width)
    for item in label_items[1:]:
        lines += _kv("", item, width)
    lines += _kv("warnings", ", ".join(warn_items) if warn_items else "-", width)
    lines += _kv("teardown", obj.get("teardown"), width)
    artifact = obj.get("artifact")
    if isinstance(artifact, Mapping):
        sha = artifact.get("sha256")
        sha_short = sha[:12] if isinstance(sha, str) else None
        lines += _kv(
            "artifact",
            f"{safe(str(artifact.get('size')), 12)} bytes sha256 {safe(sha_short, 20)}",
            width,
        )
    summary = obj.get("summary")
    if isinstance(summary, Mapping):
        lines += _kv("verdict", summary.get("verdict"), width)
        lines += _kv("risk", summary.get("risk"), width)
        lines += _kv("severity", _counts(summary.get("severity_counts")), width)
        lines += _kv("coverage", summary.get("coverage_status"), width)
        code_run = summary.get("code_run_status")
        reason = summary.get("code_run_reason")
        lines += _kv(
            "code run", code_run if not reason else f"{safe(code_run)} ({safe(reason)})", width
        )
        lines += _kv("skipped", summary.get("skipped_files"), width)
        lines += _kv("normalized", summary.get("normalized_count"), width)
        lines += _kv("head moved", summary.get("head_moved"), width)
    failure = obj.get("failure")
    if isinstance(failure, Mapping):
        lines += _kv("failure tool", failure.get("tool"), width)
        lines += _kv("lower code", failure.get("lower_code"), width)
        lines += _kv("lower reason", failure.get("lower_reason"), width)
        lines += _kv("retryable", failure.get("retryable"), width)
        errors = failure.get("errors")
        lines += _kv("errors", len(errors) if isinstance(errors, list) else None, width)
    return lines


# ---------------------------------------------------------------- chrome


def header_text(filters: str, page: int, shown: int, more: bool) -> str:
    """Header line: ``review-run  <filters>  page N  M runs[+]`` (filters are trusted flag text
    already passed through ``safe`` by the caller)."""
    plus = "+" if more else ""
    base = f"review-run  page {page}  {shown} run{'' if shown == 1 else 's'}{plus}"
    return f"{base}  {filters}" if filters else base


FOOTER_LIST = "j/k move  enter open  n/p page  r refresh  q quit"
FOOTER_DETAIL = "j/k scroll  esc back  r refresh  q quit"
