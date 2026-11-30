"""The pure view model of ``review-run tui`` (interface.md, TUI; design D-43)."""

from __future__ import annotations

import datetime as dt
import unicodedata
from typing import Any

import pytest

from review_run import tui_model as m

NOW = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)

HOSTILE = [
    "\x1b[31mred\x1b[0m",
    "\x1b]0;title\x07",
    "\x1b]52;c;ZXZpbA==\x1b\\",
    "a‮b⁦c",  # bidi controls
    "nul\x00cr\rlf\ntab\t",
    "c1\x9b31m",
    "zw​j‍",
    "﻿bom",
    "line sep ",
    "é" * 30,
    "漢字漢字漢字漢字" * 10,
    "\U0001f600" * 20,
    "x" * 5000,
    "",
]


def run(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "run_id": "rr-aaaaaaaa",
        "pr": "host/o/r#1",
        "repo": "host/o/r",
        "state": "running",
        "phase": "launch",
        "reason": None,
        "exit_code": None,
        "mode": "headless",
        "skill": "review-run:review-pr",
        "labels": ["team=core", "env=ci"],
        "head_sha": "a" * 40,
        "created_at": "2026-11-30T11:00:00.000Z",
        "updated_at": "2026-11-30T11:59:50.000Z",
        "warnings": [],
        "teardown": "pending",
        "artifact": None,
        "summary": None,
        "failure": None,
    }
    base.update(over)
    return base


def no_control(line: str) -> bool:
    return not any(
        unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp") for c in line
    )


# ---- width ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ch", "w"),
    [("a", 1), ("漢", 2), ("ｱ", 1), ("Ａ", 2), ("́", 0), ("\U0001f600", 2), ("é", 1)],
)
def test_char_width(ch: str, w: int) -> None:
    assert m.char_width(ch) == w


@pytest.mark.parametrize("width", range(-1, 40))
@pytest.mark.parametrize("text", ["", "abc", "漢字漢字漢", "ééé", "a" * 100])
def test_fit_is_exact_and_clip_never_exceeds(text: str, width: int) -> None:
    assert m.text_width(m.fit(text, width)) == max(width, 0)
    assert m.text_width(m.clip(text, width)) <= max(width, 0)


def test_clip_marks_the_cut_and_never_splits_a_wide_character() -> None:
    assert m.clip("abcdef", 4) == "abc~"
    assert m.clip("漢字漢", 4) == "漢~"  # 2 + 1 = 3 columns; the next would need 2 more
    assert m.clip("abc", 3) == "abc"
    assert m.clip("abcdef", 1) == "~"


def test_wrap_hard_wraps_by_display_width() -> None:
    assert m.wrap("abcdefg", 3) == ["abc", "def", "g"]
    assert m.wrap("漢字漢", 3) == ["漢", "字", "漢"]
    assert m.wrap("", 5) == [""]
    assert m.wrap("x", 0) == []


# ---- safety -----------------------------------------------------------------------------


@pytest.mark.parametrize("text", HOSTILE)
def test_safe_leaves_no_control_character(text: str) -> None:
    out = m.safe(text)
    assert no_control(out)
    assert "\x1b" not in out


def test_safe_marks_escape_sequences_instead_of_interpreting_them() -> None:
    assert m.safe("\x1b[31mred") == "<U+001B>[31mred"
    assert "<U+202E>" in m.safe("a‮b")


def test_safe_does_not_trust_a_non_string() -> None:
    assert m.safe(None) == "?"
    assert m.safe(["\x1b"]) == "?"


# ---- age --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ts", "age"),
    [
        ("2026-11-30T12:00:00.000Z", "now"),
        ("2026-11-30T11:59:59.500Z", "now"),
        ("2026-11-30T11:59:30.000Z", "30s"),
        ("2026-11-30T11:55:00.000Z", "5m"),
        ("2026-11-30T09:00:00.000Z", "3h"),
        ("2026-11-27T12:00:00.000Z", "3d"),
        ("2025-11-30T12:00:00.000Z", "1y"),
        ("0001-01-01T00:00:00.000Z", "99y"),
        ("2026-12-01T00:00:00.000Z", "?"),
        ("not a time", "?"),
        ("2026-11-30T11:59:30Z", "?"),
        (None, "-"),
        (12, "?"),
    ],
)
def test_format_age(ts: object, age: str) -> None:
    assert m.format_age(ts, NOW) == age


# ---- run list ---------------------------------------------------------------------------

RUNS = [
    run(),
    run(
        run_id="rr-bbbbbbbb",
        state="done",
        pr="host/org/repository-with-long-name#1234",
        labels=["owner=review-run", "k=" + "v" * 50],
        created_at="2026-11-27T12:00:00.000Z",
        updated_at="2026-11-30T09:00:00.000Z",
    ),
    run(run_id="rr-cccccccc", state="escalated", pr="漢字/リポジトリ#7", labels=[]),
]


def test_list_golden_wide() -> None:
    header, lines = m.list_lines(RUNS, 100, NOW, selected=1)
    assert header == (
        "  ID           STATE      AGE   UPD   PR                                       LABELS"
    )
    assert lines == [
        "  rr-aaaaaaaa  running    1h    10s   host/o/r#1                               team=core,env=ci",  # noqa: E501
        "> rr-bbbbbbbb  done       3d    3h    host/org/repository-with-long-name#1234  owner=review-run,k=v~",  # noqa: E501
        "  rr-cccccccc  escalated  1h    10s   漢字/リポジトリ#7",
    ]


def test_list_golden_medium_drops_labels() -> None:
    header, lines = m.list_lines(RUNS, 56, NOW, selected=0)
    assert header == "  ID           STATE      AGE   UPD   PR"
    assert lines == [
        "> rr-aaaaaaaa  running    1h    10s   host/o/r#1",
        "  rr-bbbbbbbb  done       3d    3h    host/org/reposito~",
        "  rr-cccccccc  escalated  1h    10s   漢字/リポジトリ#7",
    ]


def test_list_golden_narrow_drops_columns_from_the_right() -> None:
    header, lines = m.list_lines(RUNS, 34, NOW)
    assert header == "  ID           STATE      AGE"
    assert lines[0] == "  rr-aaaaaaaa  running    1h"
    header, lines = m.list_lines(RUNS, 25, NOW)
    assert header == "  ID           STATE"
    assert lines[1] == "  rr-bbbbbbbb  done"


def test_list_golden_very_narrow_clips() -> None:
    header, lines = m.list_lines(RUNS, 8, NOW, selected=0)
    assert header == "  ID"
    assert lines == ["> rr-aa~", "  rr-bb~", "  rr-cc~"]
    _, lines = m.list_lines(RUNS, 2, NOW, selected=0)
    assert lines[0] == "> "


@pytest.mark.parametrize("width", range(0, 161))
def test_every_list_line_fits_every_width_with_hostile_data(width: int) -> None:
    runs = [
        run(
            run_id=h,
            pr=h,
            state=h,
            labels=[h, h],
            created_at=h,
            updated_at=h,
        )
        for h in HOSTILE
    ]
    header, lines = m.list_lines(runs, width, NOW, selected=0)
    for line in [header, *lines]:
        assert m.text_width(line) <= max(width, 0)
        assert no_control(line)


def test_list_of_malformed_objects_does_not_crash() -> None:
    odd: list[Any] = [{}, {"run_id": 5, "labels": "x", "created_at": []}, run(labels=[None, 3])]
    header, lines = m.list_lines(odd, 80, NOW)
    assert len(lines) == 3
    assert all(no_control(x) for x in [header, *lines])


def test_empty_list() -> None:
    header, lines = m.list_lines([], 80, NOW)
    assert lines == []
    assert header.startswith("  ID")


# ---- detail -----------------------------------------------------------------------------

DONE = run(
    state="done",
    phase=None,
    reason=None,
    exit_code=0,
    finished_at="2026-11-30T11:30:00.000Z",
    artifact={
        "path": "/home/u/.local/state/review-run/runs/rr-aaaaaaaa/review.json",
        "sha256": "ab" * 32,
        "size": 1234,
        "original_sha256": "cd" * 32,
    },
    summary={
        "verdict": "request_changes",
        "severity_counts": {"high": 1, "low": 0},
        "risk": "medium",
        "coverage_status": "partial",
        "code_run_status": "skipped",
        "code_run_reason": "sandbox_unavailable",
        "skipped_files": 2,
        "normalized_count": 3,
        "head_moved": False,
    },
    warnings=["hook_failed"],
    teardown="done",
)


def test_detail_golden() -> None:
    assert m.detail_lines(DONE, 60) == [
        "run:          rr-aaaaaaaa",
        "pr:           host/o/r#1",
        "repo:         host/o/r",
        "state:        done",
        "phase:        -",
        "reason:       -",
        "exit code:    0",
        "mode:         headless",
        "skill:        review-run:review-pr",
        "head:         aaaaaaaaaaaa",
        "created:      2026-11-30T11:00:00.000Z",
        "updated:      2026-11-30T11:59:50.000Z",
        "finished:     2026-11-30T11:30:00.000Z",
        "labels:       team=core",
        "              env=ci",
        "warnings:     hook_failed",
        "teardown:     done",
        "artifact:     1234 bytes sha256 abababababab",
        "verdict:      request_changes",
        "risk:         medium",
        "severity:     high=1 low=0",
        "coverage:     partial",
        "code run:     skipped (sandbox_unavailable)",
        "skipped:      2",
        "normalized:   3",
        "head moved:   False",
    ]


def test_detail_never_shows_the_artifact_path() -> None:
    text = "\n".join(m.detail_lines(DONE, 200))
    assert "/home/u" not in text
    assert "review.json" not in text


def test_detail_failure_shows_codes_and_a_count_never_pointers() -> None:
    failed = run(
        state="failed",
        reason="prefetch_failed",
        exit_code=12,
        failure={
            "tool": "forgectl",
            "lower_code": "rate_limited",
            "lower_reason": None,
            "retryable": True,
            "retry_after_s": 5,
            "errors": [{"pointer": "/secret/\x1b[31mptr", "kind": "type"}],
        },
    )
    lines = m.detail_lines(failed, 80)
    text = "\n".join(lines)
    assert "secret" not in text
    assert "failure tool: forgectl" in text
    assert "errors:       1" in text
    assert "lower code:   rate_limited" in text


@pytest.mark.parametrize("width", [1, 2, 5, 15, 16, 20, 40, 200])
def test_detail_fits_width_with_hostile_data(width: int) -> None:
    for h in HOSTILE:
        obj = run(pr=h, repo=h, labels=[h, h], warnings=[h], skill=h, state=h, reason=h)
        for line in m.detail_lines(obj, width):
            assert m.text_width(line) <= width
            assert no_control(line)


def test_detail_of_a_missing_run() -> None:
    assert m.detail_lines(None, 40) == ["run no longer exists"]


def test_detail_of_malformed_objects_does_not_crash() -> None:
    weird: list[Any] = [
        {},
        {"summary": "x", "failure": [], "artifact": 3, "labels": 7, "warnings": {}},
        {"summary": {"severity_counts": 4}, "failure": {"errors": 5}, "artifact": {"size": None}},
        {"head_sha": 5},
    ]
    for obj in weird:
        assert all(no_control(x) for x in m.detail_lines(obj, 50))


def test_header_text() -> None:
    assert m.header_text("", 1, 1, False) == "review-run  page 1  1 run"
    assert m.header_text("state=done", 2, 50, True) == "review-run  page 2  50 runs+  state=done"
