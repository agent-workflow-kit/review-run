"""The headless round trip against the real siblings and a real model (issue #25).

Marker ``live`` only (no bubblewrap needed); deselected by ``addopts``. Needs the throwaway fixture
pull request in ``REVIEW_RUN_LIVE_PR`` (docs/live-tests.md); every test skips, saying why, without
it. One billed review is shared by the tests of ``round_trip``; the others start their own
(haiku, a few cents in all).
"""

# ruff: noqa: E501

from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_run.session_check import PINNED_TOOLS
from tests.conftest import validate_against
from tests.fakebin import _schemas
from tests.live import rt_harness as rt

REPO = rt.REPO
DENIED = {"Agent", "Task", "WebFetch", "WebSearch", "SendMessage", "Workflow", "CronCreate",
          "ScheduleWakeup", "RemoteTrigger", "EnterWorktree", "Monitor", "TaskStop"}  # fmt: skip


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[rt.Live]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    env = rt.make_live(tmp_path_factory.mktemp("rr-live"))
    try:
        yield env
    finally:
        rt.shutdown(env)


@pytest.fixture(scope="module")
def round_trip(live: rt.Live) -> tuple[rt.Cli, dict[str, Any], dict[str, Any]]:
    """One real run: ``(cli result, run document, init object of its session)``."""
    cli = live.run()
    doc = cli.doc
    return cli, doc, live.session_of(doc, "round_trip")


def stored(live: rt.Live, doc: dict[str, Any]) -> dict[str, Any]:
    return json.loads(Path(doc["artifact"]["path"]).read_text(encoding="utf-8"))


def test_round_trip_ends_done_with_a_valid_review(
    live: rt.Live, round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]]
) -> None:
    cli, doc, _ = round_trip
    assert cli.rc == 0, cli.err
    validate_against("cli/run.json", doc)
    assert (doc["state"], doc["reason"], doc["exit_code"]) == ("done", None, 0)
    review = stored(live, doc)
    _schemas.validate("pr-comment/review-draft.json", review)
    validate_against("meta.json", review["meta"]["review_run"])
    check = live.tool(
        "pr-comment", "draft", "check", "-", "--json", stdin=json.dumps(review).encode()
    )
    assert check.returncode == 0, check.stdout
    assert json.loads(check.stdout)["valid"] is True
    assert doc["summary"]["coverage_status"] == "full"
    assert review["meta"]["review_run"]["skill_checked"] is True


def test_init_tools_within_pinned_set_plus_observed_extras(
    round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]], live: rt.Live
) -> None:
    """Guard, not the criterion: every init ``tools`` name is in the pinned set or in the recorded
    extras of the tested Claude Code, the required tools are present, nothing the profile denies is
    listed, and the product's own count agrees. ``test_init_tools_equal_pinned_set`` is the
    criterion (expected to fail until the profile follow-up)."""
    _, doc, init = round_trip
    names = {"Task" if t == "Agent" else t for t in init["tools"]}
    extras = names - PINNED_TOOLS
    print(
        f"init tools of this Claude Code: {sorted(init['tools'])}; outside the pinned set: {sorted(extras)}"
    )
    assert not (set(init["tools"]) & DENIED)
    assert rt.REQUIRED_TOOLS <= names, f"missing: {sorted(rt.REQUIRED_TOOLS - names)}"
    assert extras <= rt.OBSERVED_EXTRAS, (
        f"new unexpected tools: {sorted(extras - rt.OBSERVED_EXTRAS)}"
    )
    session = stored(live, doc)["meta"]["review_run"]["session"]
    assert (session["profile"], session["sandbox"], session["tools_checked"]) == (
        "bundled",
        "required",
        True,
    )
    assert session["tools_unexpected"] == len(extras)
    assert ("tools_unexpected" in doc["warnings"]) == bool(extras)


@pytest.mark.xfail(
    strict=False,
    reason="Claude Code 2.1.333 also lists NotebookEdit and McpTaskCheck; the bundled profile "
    "follow-up of #25 tracks it (docs/live-tests.md)",
)
def test_init_tools_equal_pinned_set(
    round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]],
) -> None:
    """The criterion of issue #25: no tool outside the pinned set in the init list."""
    _, _, init = round_trip
    names = {"Task" if t == "Agent" else t for t in init["tools"]}
    assert names - PINNED_TOOLS == set()


def test_init_lists_the_plugin_skill_exactly(
    round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]],
) -> None:
    _, _, init = round_trip
    assert "review-run:review-pr" in init["skills"]
    assert init["permissionMode"] == "dontAsk"
    assert init["mcp_servers"] == []


def test_model_output_discipline(
    live: rt.Live, round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]]
) -> None:
    """Line and side accuracy (the bug is on line 16 of the fixture) and honest coverage. Wording
    (a ``<`` or ``@`` in the model's text) is not asserted: it is model compliance, not a contract."""
    _, doc, _ = round_trip
    review = stored(live, doc)
    assert review["findings"], "the fixture's deliberate bug was not reported"
    for finding in review["findings"]:
        assert finding["path"] == "mathutil.py"
        assert finding["side"] == "right"
        assert 6 <= finding["line"] <= 17  # inside the one hunk (new lines 6 to 17)
    assert any(f["line"] == 16 for f in review["findings"])
    cov = review["meta"]["review_run"]["coverage"]
    assert (cov["status"], cov["reviewed"], cov["skipped"]) == ("full", ["f0001"], [])


def test_stored_artifact_is_a_single_link_regular_file(
    live: rt.Live, round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]]
) -> None:
    _, doc, _ = round_trip
    info = os.lstat(doc["artifact"]["path"])
    assert info.st_nlink == 1 and (info.st_mode & 0o170000) == 0o100000
    assert info.st_size == doc["artifact"]["size"]


def test_draft_check_shapes_of_the_real_pr_comment(
    live: rt.Live, round_trip: tuple[rt.Cli, dict[str, Any], dict[str, Any]]
) -> None:
    """Exit codes, pointers and kinds the product (and its fake) rely on, against the real tool."""
    _, doc, _ = round_trip
    base = stored(live, doc)

    def check(draft: Any, raw: bytes | None = None) -> tuple[int, dict[str, Any]]:
        data = (
            raw
            if raw is not None
            else json.dumps(
                draft, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        )
        done = live.tool("pr-comment", "draft", "check", "-", "--json", stdin=data)
        return done.returncode, json.loads(done.stdout)

    def edited(**fields: Any) -> dict[str, Any]:
        draft = copy.deepcopy(base)
        for key, value in fields.items():
            target = draft["findings"][0] if key.startswith("f_") else draft
            target[key.removeprefix("f_")] = value
        return draft

    assert check(base)[0] == 0
    code, out = check(None, b"notjson")
    assert (code, out["errors"]) == (
        2,
        [{"pointer": "", "message": "draft is not valid JSON", "kind": None}],
    )
    code, out = check(edited(body="x\x01y"))
    assert (
        code == 2
        and out["errors"][0]["pointer"] == "/body"
        and out["errors"][0]["kind"] == "control_character"
    )
    code, out = check(edited(f_suggestion={"lines": ["```suggestion"]}))
    assert code == 2 and out["errors"][0] == {
        "pointer": "/findings/0/suggestion/lines/0",
        "message": "suggestion fence",
        "kind": "suggestion_fence",
    }
    assert (
        check(edited(f_suggestion={"lines": ["```"]}))[0] == 0
    )  # only a suggestion fence is flagged
    code, out = check(edited(f_title="a b"))
    assert (
        code == 2
        and out["errors"][0]["pointer"] == "/findings/0/title"
        and out["errors"][0]["kind"] is None
    )
    code, out = check(edited(f_severity="huge"))
    assert code == 2 and out["errors"][0]["pointer"] == "/findings/0/severity"
    many = edited()
    many["findings"] = [dict(base["findings"][0], id=f"r{i}") for i in range(1, 502)]
    code, out = check(many)
    assert code == 2 and "/findings" in {e["pointer"] for e in out["errors"]}
    assert check(edited(body="⁥"))[0] == 0  # U+2065 (unassigned): only Cc and Cs are refused
    code, out = check(edited(body="x" * 70000))
    assert code == 2 and out["errors"][0]["pointer"] == "/body"
    code, out = (lambda d: (d.returncode, json.loads(d.stdout)))(
        live.tool("pr-comment", "draft", "check", str(live.root / "missing.json"), "--json")
    )
    assert (
        code == 2
        and out["valid"] is False
        and out["errors"][0]["message"] == "draft file cannot be opened"
    )


def test_dry_run_against_the_real_siblings(live: rt.Live) -> None:
    cli = live.cli("run", "--dry-run", "--json", live.pr)
    assert cli.rc == 0, cli.err
    doc = cli.doc
    validate_against("cli/run-dry-run.json", doc)
    argv = doc["launch_argv"]
    assert (doc["would_exit"], doc["would_fail"]) == (0, [])
    assert (
        argv[argv.index("--setting-sources") + 1] == ""
        and argv[argv.index("--env-allowlist-only") + 1] == "PATH"
    )
    assert {t["name"] for t in doc["tools"]} >= {
        "forgectl",
        "pr-comment",
        "agent-spawn",
        "claude-session",
    }


def test_missing_skill_ends_exit_22(live: rt.Live) -> None:
    """A plugin whose SKILL.md exists at preflight but that Claude Code does not list (an empty
    file): the lower tool ends 0 ``done`` and review-run ends the run ``skill_missing``. The plugin
    itself is valid (manifest, ``.mcp.json``, mode 0755/0644, no group/other write), so the proof is
    in the init object: the broken skill is absent while the bundled plugin's skill is listed."""
    plugin = live.root / "empty-skill-plugin"
    for sub in (".claude", ".claude-plugin", "skills/broken"):
        (plugin / sub).mkdir(parents=True, mode=0o755)
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        '{"name":"live-empty","version":"0.0.1","description":"live test"}'
    )
    (plugin / ".mcp.json").write_text('{"mcpServers": {}}')
    for name in ("CLAUDE.md", "CLAUDE.local.md", ".claude/.gitkeep", "skills/broken/SKILL.md"):
        (plugin / name).write_text("")
    for path in (plugin, *plugin.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    config = live.root / "empty-skill.yaml"
    config.write_text(f"plugin_dirs:\n  - {plugin}\n")
    cli = live.run("--config", str(config), "--skill", "live-empty:broken")
    doc = cli.doc
    assert cli.rc == 22, (cli.err, doc)
    assert (doc["state"], doc["reason"], doc["exit_code"]) == ("failed", "skill_missing", 22)
    assert doc["artifact"] is None
    init = live.session_of(doc, "missing_skill")
    assert "live-empty:broken" not in init["skills"]
    assert "review-run:review-pr" in init["skills"]


def test_notebook_edit_deny_leaves_write_working(live: rt.Live) -> None:
    """The bundled profile plus a ``NotebookEdit`` deny (as a configured profile): the tool leaves
    the init list and the session still writes ``artifacts/review.json`` and ends ``done``."""
    profile = json.loads((REPO / "plugin" / "permission_profile.json").read_text())
    profile["permissions"]["deny"].append("NotebookEdit")
    path = live.root / "profile-nb.json"
    path.write_text(json.dumps(profile))
    path.chmod(0o600)
    config = live.root / "profile-nb.yaml"
    config.write_text(f"permission_profile: {path}\n")
    cli = live.run("--config", str(config))
    doc = cli.doc
    assert cli.rc == 0, (cli.err, doc)
    assert doc["state"] == "done" and doc["artifact"] is not None
    init = live.session_of(doc, "notebook_edit_deny")
    assert "NotebookEdit" not in init["tools"]
    assert "tools_unchecked" in doc["warnings"]  # a configured profile is never compared


def test_launch_without_wait_then_wait(live: rt.Live) -> None:
    first = live.cli("run", "--no-wait", "--json", "--model", rt.MODEL, live.pr)
    assert first.rc == 0, first.err
    run = first.doc
    assert (run["state"], run["phase"]) == ("running", "session") and run["agent_id"]
    done = live.cli("wait", "--json", run["run_id"])
    assert done.rc == 0, done.err
    doc = done.doc
    assert (doc["state"], doc["exit_code"], doc["teardown"]) == ("done", 0, "done")
    live.session_of(doc, "no_wait_then_wait")


def test_cancel_a_running_session_stops_and_tears_down(live: rt.Live) -> None:
    first = live.cli("run", "--no-wait", "--json", "--model", rt.MODEL, live.pr)
    assert first.rc == 0, first.err
    run_id = first.doc["run_id"]
    cancel = live.cli("cancel", "--json", run_id)
    assert cancel.rc == 0, cancel.err
    live.record_costs("cancel")
    out = cancel.doc
    assert (
        out["changed"] is True
        and out["run"]["reason"] == "canceled"
        and out["run"]["exit_code"] == 143
    )
    assert out["run"]["teardown"] == "done"
    agents = live.tool("agent-spawn", "list", "--json")
    assert json.loads(agents.stdout)["agents"] == []


def test_sigterm_to_a_blocking_run_ends_it_canceled(live: rt.Live) -> None:
    proc = live.start("run", "--json", "--model", rt.MODEL, live.pr)

    def running() -> bool:
        listed = live.cli("list", "--json", timeout=60)
        return any(r["state"] == "running" and r["phase"] == "session" for r in listed.doc["runs"])

    try:
        assert rt.wait_for(running, 90), "the run never reached the session phase"
    finally:
        proc.send_signal(signal.SIGTERM)  # the exact recorded child
        out, err = proc.communicate(timeout=300)  # reaped and its pipes closed even on failure
        live.record_costs("sigterm")
    assert proc.returncode == 143, (out, err)
    doc = json.loads(out)
    assert (doc["state"], doc["reason"]) == ("failed", "canceled")
    agents = live.tool("agent-spawn", "list", "--json")
    assert json.loads(agents.stdout)["agents"] == []


def test_the_plain_pytest_never_collects_these(tmp_path: Path) -> None:
    """``addopts`` deselects ``live``: a collection run reports every test of this file deselected."""
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", str(Path(__file__))],
        capture_output=True, text=True, cwd=REPO, env={**os.environ, "PYTEST_ADDOPTS": ""}, timeout=300, check=False,
    )  # fmt: skip
    assert "test_round_trip_ends_done" not in done.stdout and "deselected" in done.stdout, (
        done.stdout
    )
