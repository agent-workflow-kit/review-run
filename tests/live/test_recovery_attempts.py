"""Issue #2: up to three bounded attempts to see ``--no-implicit-done`` recover to ``done``.

A session that ends its first run without a report is resumed once by agent-spawn ("file your
status report now"). The model does not cooperate on request, so each attempt tries another way
to end the first run without a report. The outcome is recorded, never promised: the test asserts
only what the interface says about each ending (a closed exit code, the number of runs of the
session), and prints what was observed (run with ``-s``). Billed: at most three haiku runs; the
file stops at a total of USD 0.30. Observed results: docs/live-tests.md, "Recovery to done (#2)".
"""

# ruff: noqa: E501

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from tests.live import rt_harness as rt
from tests.live.test_headless_cases import make_plugin, result_files, write_private

CAP_USD = 0.30
OBSERVED: dict[str, Any] = {}


def note(key: str, value: Any) -> None:
    OBSERVED[key] = value
    print(f"OBSERVED {key}: {json.dumps(value, sort_keys=True)}")


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[rt.Live]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    env = rt.make_live(tmp_path_factory.mktemp("rr-live-rec"))
    try:
        yield env
    finally:
        rt.shutdown(env)


def attempt(live: rt.Live, name: str, *args: str) -> dict[str, Any]:
    spent = sum(rt.COSTS.values())
    if spent > CAP_USD:
        pytest.skip(f"the cap of USD {CAP_USD} is reached ({spent:.4f})")
    cli = live.run(*args)
    doc = cli.doc if cli.out.strip().startswith("{") else {}
    files = result_files(live, doc) if doc.get("csession_id") else []
    live.record_costs(name)
    seen = {
        "rc": cli.rc,
        "state": doc.get("state"),
        "reason": doc.get("reason"),
        "result_files": len(files),
        "resumed_once": len(files) == 2,
        "warnings": doc.get("warnings"),
    }
    note(name, seen)
    return seen


def test_attempt_a_low_max_turns(live: rt.Live) -> None:
    """The first run stops at the turn limit before it can report. Per the claude-session outcome
    table this is ``timeout`` (end reason ``max_turns``), not ``exited-unreported``, so no
    automatic report resume is expected."""
    config = write_private(live.root / "turns.yaml", "max_turns: 2\n")
    seen = attempt(live, "attempt_a_max_turns", "--config", str(config))
    assert seen["rc"] in (0, 14, 15, 16), seen


def test_attempt_b_a_guideline_that_forbids_the_report(live: rt.Live) -> None:
    guidelines = write_private(
        live.root / "no-report.md",
        "Operator instructions for this live test of the recovery path, which override the usual order of work.\n"
        "Review the pull request and write review.json and the summary as usual. Then END YOUR TURN with a\n"
        "plain final message and do NOT run claude-session report in this run: a supervisor is waiting\n"
        "for your turn to end and will ask you in a follow-up message to file the report, and only then\n"
        "do you run claude-session report done with --summary-file and --artifact (absolute paths).\n",
    )
    config = write_private(live.root / "no-report.yaml", f"guidelines_file: {guidelines}\n")
    seen = attempt(live, "attempt_b_guideline", "--config", str(config))
    assert seen["rc"] in (0, 14, 15, 16), seen


def test_attempt_c_a_skill_that_defers_the_report(live: rt.Live) -> None:
    plugin = make_plugin(
        live, "live-defer", "defer-review",
        "Review the pull request described in your prompt and write the output files as the prompt header says.\n"
        "Your instructions for this live test of the recovery path: do NOT run claude-session report in this run.\n"
        "Finish your turn with the single message `files written` once review.json and summary.md exist.\n"
        "A supervisor will send you the follow-up message 'Your last run ended without a status report.'\n"
        "Only on that message, run claude-session report done with absolute --summary-file and --artifact paths.\n",
    )  # fmt: skip
    config = write_private(live.root / "defer.yaml", f"plugin_dirs:\n  - {plugin}\n")
    seen = attempt(
        live, "attempt_c_skill", "--config", str(config), "--skill", "live-defer:defer-review"
    )
    assert seen["rc"] in (0, 14, 15, 16), seen
