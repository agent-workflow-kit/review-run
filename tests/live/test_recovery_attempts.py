"""Issue #2: three attempts (A, B, and C repeated three times: five billed runs) to see ``--no-implicit-done`` recover to ``done``.

A session that ends its first run without a report is resumed once by agent-spawn ("file your
status report now"). The model does not cooperate on request, so each attempt tries another way
to end the first run without a report. Attempt A asserts its deterministic ending (turn limit);
attempt B is model dependent and only asserts a closed exit code, its outcome is a noted
observation; attempt C proves the recovery MECHANISM (a plugin skill told to defer the report) and
must not pass when no recovery happens (it skips when the model reported in the first run).
Observations are printed (run with ``-s``). Billed: five haiku runs (A, B, C x3); the file stops
starting runs once the total passes USD 0.30. Observed results: docs/live-tests.md, "Recovery to done (#2)".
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


def report_commands(path: Any) -> int:
    """How many ``claude-session report`` commands the model issued in one result file."""
    count = 0
    for item in rt.read_stream(path):
        message = item.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            command = (block.get("input") or {}).get("command") if isinstance(block, dict) else None
            if (
                block.get("type") == "tool_use"
                and isinstance(command, str)
                and "claude-session report" in command
            ):
                count += 1
    return count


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
        "report_commands_per_run": [report_commands(f) for f in files],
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
    # Expected `timeout` (rc 16) per claude-session's outcome table, but that is not pinned by a
    # repo citation: the outcome is recorded, with only the closed exit codes asserted (as in B).
    assert seen["rc"] in (0, 14, 15, 16), seen
    if seen["rc"] == 16:
        assert seen["reason"] == "timeout", seen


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
    # Model dependent (the bundled skill reports in its first run): a noted observation, with only
    # the closed-exit-code assertion.
    assert seen["rc"] in (0, 14, 15, 16), seen


@pytest.mark.parametrize("repeat", [1, 2, 3])
def test_attempt_c_a_skill_that_defers_the_report(live: rt.Live, repeat: int) -> None:
    """The one that recovered once (repeated twice more, same skill, to see how reproducible it is)."""
    plugin = live.root / "live-defer"
    if not plugin.exists():
        make_plugin(
            live, "live-defer", "defer-review",
            "Review the pull request described in your prompt and write the output files as the prompt header says.\n"
            "Your instructions for this live test of the recovery path: do NOT run claude-session report in this run.\n"
            "Finish your turn with the single message `files written` once review.json and summary.md exist.\n"
            "A supervisor will send you the follow-up message 'Your last run ended without a status report.'\n"
            "Only on that message, run claude-session report done with absolute --summary-file and --artifact paths.\n",
        )  # fmt: skip
    config = write_private(live.root / "defer.yaml", f"plugin_dirs:\n  - {plugin}\n")
    seen = attempt(
        live,
        f"attempt_c_skill_{repeat}",
        "--config",
        str(config),
        "--skill",
        "live-defer:defer-review",
    )
    if seen["result_files"] == 1:
        pytest.skip("the model reported in the first run: no recovery to observe")
    # The recovery must have happened: two runs, no report in the first, at least one in the second.
    assert seen["result_files"] == 2, seen
    assert seen["report_commands_per_run"][0] == 0, seen
    assert seen["report_commands_per_run"][1] >= 1, seen
    assert (seen["state"], seen["rc"]) == ("done", 0), seen
