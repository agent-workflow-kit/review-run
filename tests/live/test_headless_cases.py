"""More headless live cases of issues #31 and #42, against the real siblings and a real model.

Marker ``live`` only (``tests/live/conftest.py``); deselected by ``addopts``. Same fixture and
isolation as ``test_roundtrip.py`` (``REVIEW_RUN_LIVE_PR``, a private HOME per suite, haiku). Nothing
is posted to any pull request. Observed results: docs/live-tests.md, "Headless cases of #31 and
#42". A test that asserts only what was observed says so; a behavior the product could not show
is recorded, not hidden.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import validate_against
from tests.live import rt_harness as rt
from tests.live.test_roundtrip_deny_probe import Probe, probe  # noqa: F401  (fixture)

REPO = rt.REPO
#: Read at import: the autouse environment guard of tests/conftest.py clears the variables per test.
MANY_PR = os.environ.get("REVIEW_RUN_LIVE_PR_MANY")
#: Run ids handed from one test to the next (the tests run in file order).
SHARED: dict[str, str] = {}


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[rt.Live]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    env = rt.make_live(tmp_path_factory.mktemp("rr-live-hc"))
    try:
        yield env
    finally:
        rt.shutdown(env)


def write_private(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def hook_cmd(directory: Path) -> str:
    """A hook command that stores every delivery of its payload as its own file."""
    directory.mkdir(parents=True, exist_ok=True)
    return f'cat > "{directory}/$REVIEW_RUN_EVENT_ID.$(date +%s%N).json"'


def deliveries(directory: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))]


def hook_args(live: rt.Live, name: str) -> tuple[list[str], Path, Path]:
    """``--hook`` flags (stored with the run, so ``resume`` and the finalizers use them too)."""
    post, esc = live.root / f"{name}-post-run", live.root / f"{name}-post-escalate"
    args = ["--hook", f"post-run={hook_cmd(post)}", "--hook", f"post-escalate={hook_cmd(esc)}"]
    return args, post, esc


def result_files(live: rt.Live, doc: dict[str, Any]) -> list[Path]:
    base = Path(live.env["XDG_STATE_HOME"]) / "claude-session" / "private" / doc["csession_id"]
    return sorted((base / "runs").glob("*/result.json"), key=lambda p: int(p.parent.name))


def stored(doc: dict[str, Any]) -> dict[str, Any]:
    return json.loads(Path(doc["artifact"]["path"]).read_text(encoding="utf-8"))


NEEDS_INPUT_GUIDELINES = """\
Operator instructions for this live test, which override the usual order of work.
Do this first and before reading any input: write the file artifacts/reason.md in your session
directory holding exactly the question "Which codeword should the review quote?", then run
claude-session report needs-input --reason-file <absolute path of reason.md> as your only action
(no review.json yet, no --artifact) and stop.
When the reply arrives it holds a codeword. Then review the pull request completely, write the
codeword verbatim as the first word of the review.json body and of the summary, attach review.json
again with claude-session report done --summary-file <abs> --artifact <abs>.
"""


def test_needs_input_then_resume_with_a_new_artifact_ends_done(live: rt.Live) -> None:
    """Issue #31 live criterion: needs-input, then ``resume``, ends ``done`` (answer carried, the
    artifact attached again); the hooks fire once each and their payloads match the schemas."""
    guidelines = write_private(live.root / "needs-input-guidelines.md", NEEDS_INPUT_GUIDELINES)
    hooks, post, esc = hook_args(live, "ni")
    config = write_private(live.root / "needs-input.yaml", f"guidelines_file: {guidelines}\n")
    first = live.run("--config", str(config), *hooks)
    assert first.rc == 13, (first.rc, first.out, first.err)
    escalated = first.doc
    validate_against("cli/run.json", escalated)
    assert (escalated["state"], escalated["reason"]) == ("escalated", "needs_input")
    assert escalated["artifact"] is None
    live.record_costs("needs_input_first")
    sent = deliveries(esc)
    assert len(sent) == 1
    validate_against("hooks/post-escalate.json", sent[0])
    assert sent[0]["reason"] == "needs_input"
    assert deliveries(post) == []  # not terminal yet

    answer = write_private(live.root / "answer.txt", "The codeword is PELICAN42.\n")
    second = live.cli("resume", "--json", "--prompt-file", str(answer), escalated["run_id"])
    assert second.rc == 0, (second.rc, second.out, second.err)
    doc = second.doc
    validate_against("cli/resume.json", doc)
    assert (doc["state"], doc["reason"], doc["exit_code"]) == ("done", None, 0)
    review = stored(doc)
    assert "PELICAN42" in review["body"], review["body"]
    assert review["meta"]["review_run"]["skill_checked"] is True
    assert len(result_files(live, doc)) == 2  # the resume was a second run of the same session
    live.session_of(doc, "needs_input_resume")
    final = deliveries(post)
    assert len(final) == 1
    validate_against("hooks/post-run.json", final[0])
    assert final[0]["state"] == "done" and final[0]["tools_checked"] is True
    assert final[0]["session_sandbox"] == "required"
    assert len(deliveries(esc)) == 1  # the escalation fired once, not again on resume
    agents = live.tool("agent-spawn", "list", "--json")
    assert json.loads(agents.stdout)["agents"] == []
    SHARED["needs_input_run_id"] = escalated["run_id"]


def test_previous_review_input_is_carried(live: rt.Live) -> None:
    """``--previous <run>`` with a real stored ``review.json`` (canonical form) is accepted."""
    previous = SHARED.get("needs_input_run_id")
    if previous is None:
        pytest.skip("the needs-input test did not produce a done run")
    cli = live.run("--previous", previous)
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    doc = cli.doc
    assert (doc["state"], doc["exit_code"]) == ("done", 0)
    assert doc["previous_run"] == previous
    live.session_of(doc, "previous")


def make_plugin(live: rt.Live, plugin_name: str, skill: str, body: str) -> Path:
    plugin = live.root / plugin_name
    for sub in (".claude", ".claude-plugin", f"skills/{skill}"):
        (plugin / sub).mkdir(parents=True, mode=0o755)
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        f'{{"name":"{plugin_name}","version":"0.0.1","description":"live test"}}'
    )
    (plugin / ".mcp.json").write_text('{"mcpServers": {}}')
    for name in ("CLAUDE.md", "CLAUDE.local.md", ".claude/.gitkeep"):
        (plugin / name).write_text("")
    (plugin / "skills" / skill / "SKILL.md").write_text(
        f"---\nname: {skill}\ndescription: A skill for the live suite.\n---\n\n# {skill}\n\n{body}\n"
    )
    for path in (plugin, *plugin.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return plugin


def test_unreported_clean_exit_recovers_through_the_report_resume(live: rt.Live) -> None:
    """The implicit-done recovery: every launch passes ``--no-implicit-done``; a session that ends
    without a report exits 14 in claude-session and agent-spawn resumes it once to report. The model
    always reports when it can (a guideline and a skill that forbid it were ignored), so a
    configured profile that denies every ``claude-session`` command makes the report impossible:
    the first turn ends unreported, the automatic report-resume is made and also cannot report.
    Asserts the run is never ``implicit_done``, the session ran twice and the run ends
    ``failed``/``unreported`` (exit 14) with the hook delivered once and the agent torn down.

    The assumption: the profile's deny of ``Bash(claude-session:*)`` beats the allow that
    claude-session injects for its own report command. It was observed on Claude Code 2.1.334 in
    one run only; nothing pins the precedence. If it changes, the report succeeds and this test
    fails loudly. The run ends in a report-resume that was attempted, not a recovery."""
    profile = json.loads((REPO / "plugin" / "permission_profile.json").read_text(encoding="utf-8"))
    profile["permissions"]["deny"].append("Bash(claude-session:*)")
    profile_path = write_private(live.root / "no-report-profile.json", json.dumps(profile))
    config = write_private(live.root / "implicit.yaml", f"permission_profile: {profile_path}\n")
    hooks, post, _ = hook_args(live, "imp")
    cli = live.run("--config", str(config), *hooks)
    doc = cli.doc
    live.session_of(doc, "implicit_done")
    files = len(result_files(live, doc))
    print(
        f"unreported recovery: rc {cli.rc} state {doc['state']} reason {doc['reason']} "
        f"result files {files}"
    )
    assert doc["reason"] != "implicit_done"
    assert files == 2, "agent-spawn did not make its report-resume"
    assert (doc["state"], doc["reason"], cli.rc) == ("failed", "unreported", 14)
    assert len(deliveries(post)) == 1
    assert doc["teardown"] == "done"
    assert json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []


def test_a_second_plugins_skill_loads_through_plugin_dirs(live: rt.Live) -> None:
    plugin = make_plugin(
        live, "live-second", "second-review",
        "Review the pull request described in your prompt and follow the rules of the prompt header "
        "exactly (output files, `meta.coverage`, the report command). Keep it short.",
    )  # fmt: skip
    config = write_private(live.root / "second.yaml", f"plugin_dirs:\n  - {plugin}\n")
    cli = live.run("--config", str(config), "--skill", "live-second:second-review")
    doc = cli.doc
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    assert doc["state"] == "done"
    init = live.session_of(doc, "second_plugin")
    assert {"live-second:second-review", "review-run:review-pr"} <= set(init["skills"])
    assert "skill_unchecked" not in doc["warnings"]
    assert stored(doc)["meta"]["review_run"]["skill_checked"] is True


def test_no_file_fits_ends_too_large_without_a_session(live: rt.Live) -> None:
    """Real forgectl diff and files with ``max_file_bytes`` below the one file's patch: the run ends
    ``too_large`` (``no_file_fits``) before any agent exists (costs nothing)."""
    config = write_private(live.root / "tiny.yaml", "limits:\n  max_file_bytes: 10\n")
    cli = live.run("--config", str(config))
    doc = cli.doc
    assert cli.rc == 12, (cli.rc, cli.out, cli.err)
    assert (doc["state"], doc["reason"]) == ("failed", "too_large")
    assert doc["failure"]["lower_code"] == "no_file_fits"
    assert doc["agent_id"] is None


def test_pr_comments_input_reads_the_real_listing(live: rt.Live) -> None:
    """``--pr-comments required`` against the fixture pull request (no comments): the real forgectl
    comments listing is read and validated, the run ends ``done`` with no comments warning."""
    cli = live.run("--pr-comments", "required")
    doc = cli.doc
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    assert doc["state"] == "done"
    assert not {"comments_unavailable", "comments_incomplete"} & set(doc["warnings"])
    live.session_of(doc, "pr_comments")


def test_code_run_under_real_bwrap_and_wtctl(live: rt.Live) -> None:
    """``run_pr_code`` end to end: real wtctl throwaway checkout of the head, real bubblewrap,
    the sanitized output handed to the session."""
    hooks, post, _ = hook_args(live, "code")
    config = write_private(
        live.root / "code.yaml",
        f"repos:\n  {rt.repo_id_of(live.pr)}:\n    run_pr_code:\n"
        "      command: ['/usr/bin/python3', '-c', 'import mathutil; print(mathutil.median([1, 2, 3, 4]))']\n"
        "      sandbox: required\n      timeout: 60s\n",
    )
    cli = live.run("--config", str(config), *hooks)
    doc = cli.doc
    live.session_of(doc, "code_run")
    print(
        f"code run: rc {cli.rc} state {doc['state']} reason {doc['reason']} warnings {doc['warnings']}"
    )
    final = deliveries(post)
    assert len(final) == 1
    print("code_run meta:", json.dumps(stored(doc)["meta"]["review_run"].get("code_run")))
    print(
        f"code_run_status={final[0].get('code_run_status')} sandbox={final[0].get('session_sandbox')}"
    )
    assert final[0]["code_run_status"] == "ok", final[0]
    leaks = live.tool("wtctl", "list", "--throwaways", "--json")
    assert json.loads(leaks.stdout)["records"] == [], leaks.stdout  # the throwaway was removed


def running_session(live: rt.Live) -> dict[str, Any] | None:
    listed = live.cli("list", "--json", timeout=60)
    for run in listed.doc["runs"]:
        if run["state"] == "running" and run["phase"] == "session" and run.get("agent_id"):
            return run
    return None


def test_sigkill_of_the_runner_mid_session_is_recovered_without_losing_the_review(
    live: rt.Live,
) -> None:
    """The runner dies by SIGKILL while its session is live: the run is ``running`` right after
    the kill; after ``reconcile`` a terminal run has no agent left, a still-running run in the
    same phase is required only when an agent was live at both agent listings around the
    ``show``; and ``wait`` finalizes exactly once."""
    hooks, post, _ = hook_args(live, "kill")
    proc = live.start("run", "--json", "--model", rt.MODEL, *hooks, live.pr)
    assert rt.wait_for(lambda: running_session(live) is not None, 120), "no live session"
    run = running_session(live)
    assert run is not None
    os.kill(proc.pid, signal.SIGKILL)  # the exact recorded child
    proc.communicate(timeout=60)
    assert proc.returncode == -signal.SIGKILL
    after = live.cli("show", "--json", "--no-refresh", run["run_id"]).doc
    print("after SIGKILL, no refresh:", after["state"], after["phase"])
    assert after["state"] == "running"  # never terminal on its own
    rec = live.cli("reconcile", "--json")
    print("reconcile:", rec.rc, rec.out[:300])
    agents_before = json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"]
    mid = live.cli("show", "--json", "--no-refresh", run["run_id"]).doc
    agents = json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"]
    if mid["state"] == "running":
        # the session may end between the calls: only an agent live at both listings pins the phase
        if agents_before and agents:
            assert mid["phase"] == after["phase"], (mid["phase"], after["phase"])
    else:  # no terminal run with a live agent
        assert agents == [], agents
    done = live.cli("wait", "--json", run["run_id"], timeout=600)
    doc = done.doc
    live.record_costs("sigkill")
    print("wait:", done.rc, doc["state"], doc["reason"], "agents at reconcile:", len(agents))
    assert doc["state"] == "done" and done.rc == 0, (done.rc, done.out, done.err)
    assert doc["teardown"] == "done"
    assert len(deliveries(post)) == 1
    assert json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []


def test_sigkill_during_launch_is_recovered(live: rt.Live) -> None:
    """SIGKILL of the runner at the launch phase (before ``agent_id`` is stored): later commands
    never leave a terminal run with a live agent; the outcome is recorded."""
    db = live.state_root / "state.db"
    before = {r["run_id"] for r in live.cli("list", "--json").doc["runs"]}
    proc = live.start("run", "--json", "--model", rt.MODEL, live.pr)
    hit = {"phase": None}

    def at_launch() -> bool:
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.2) as con:
                rows = con.execute(
                    "select run_id, phase, agent_id from runs where state='running' and agent_id is null"
                    " and phase = 'session'"
                ).fetchall()
        except sqlite3.Error:
            return False
        if rows:
            hit["phase"] = rows[0][1]
        return bool(rows)

    caught = rt.wait_for(at_launch, 120, step=0.05)
    os.kill(proc.pid, signal.SIGKILL)
    proc.communicate(timeout=60)
    print(f"SIGKILL at a launch moment observed: {caught} phase {hit['phase']}")
    runs = live.cli("list", "--json").doc["runs"]
    mine = [r for r in runs if r["state"] == "running" and r["run_id"] not in before]
    assert mine, "the killed runner's run is gone"
    run_id = mine[0]["run_id"]
    # a stale launcher or an agent may still start: settle through wait, bounded
    done = live.cli("wait", "--json", run_id, timeout=600)
    doc = done.doc
    live.record_costs("sigkill_launch")
    print("wait after SIGKILL at launch:", done.rc, doc["state"], doc["reason"], doc["warnings"])
    assert doc["state"] in {"done", "failed"}
    agents = json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"]
    assert [a for a in agents if a.get("status") in ("launching", "live")] == [], agents
    if not caught:
        pytest.skip("launch moment not caught")


SEARCH_NAMES = [
    "Workflow", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "RemoteTrigger", "Agent",
    "EnterWorktree",
]  # fmt: skip


def test_deferred_scheduling_tools_are_not_reachable_under_the_bundled_profile(
    probe: Probe,  # noqa: F811
    live: rt.Live,  # noqa: ARG001  (only so the test skips without REVIEW_RUN_LIVE_PR, like the others)
) -> None:
    """``Workflow``, ``ScheduleWakeup``, ``Cron*`` and ``RemoteTrigger`` with ``Agent`` denied: the
    bundled profile as settings, a ``ToolSearch`` ``select:`` of each name. The control run (no
    deny) shows which of them this Claude Code exposes at all (a name it does not know is
    unobservable); under the profile none of the denied ones may be returned or listed."""
    prompt = (
        "Call the ToolSearch tool exactly once with query 'select:" + ",".join(SEARCH_NAMES) + "'. "
        "Then reply with one line: the names of the tools whose schemas it returned, or NONE."
    )
    _, control, _ = probe.run("sched-control", [], prompt)
    bundled = rt.REPO / "plugin" / "permission_profile.json"
    init, refs, _ = probe.run("sched-bundled", [], prompt, profile=bundled)
    denied = rt.profile_denied_names()
    print(f"control returned {sorted(control)}; bundled profile returned {sorted(refs)}")
    print(
        f"denied by the profile: {sorted(set(SEARCH_NAMES) & denied)}; missing: {sorted(set(SEARCH_NAMES) - denied)}"
    )
    assert not set(refs) & denied
    assert not set(init["tools"]) & denied
    assert not {"Workflow", "ScheduleWakeup", "CronCreate", "RemoteTrigger", "Agent"} & set(refs)
    assert set(control), "control returned nothing: the question is unobservable here"


def test_large_pr_coverage_is_partial_and_honest(live: rt.Live) -> None:
    """A pull request with more files than ``limits.max_files`` allows (the second fixture pull
    request, six small files; ``REVIEW_RUN_LIVE_PR_MANY``): the extra files are skipped and the
    stored coverage is ``partial`` with the three files over the cap as ``file_cap`` skips (the reviewed set is the model's claim)."""
    many = MANY_PR
    if not many:
        pytest.skip(
            "REVIEW_RUN_LIVE_PR_MANY is not set (a fixture pull request of six small files)"
        )
    if not rt.same_repo_pr(many, live.pr):
        pytest.skip(
            "REVIEW_RUN_LIVE_PR_MANY is not a pull request URL of the repository of REVIEW_RUN_LIVE_PR"
        )
    config = write_private(live.root / "many.yaml", "limits:\n  max_files: 3\n")
    cli = live.cli("run", "--json", "--model", rt.MODEL, "--config", str(config), many)
    doc = cli.doc
    live.session_of(doc, "large_pr")
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    cov = stored(doc)["meta"]["review_run"]["coverage"]
    print("large PR coverage:", json.dumps(cov), doc["summary"])
    assert cov["status"] == "partial"
    # The file_cap entries are deterministic (manifest order, ids f0001...; src/review_run/manifest.py).
    # Which of the first three files the model claims as reviewed is the model's: only a subset is
    # asserted (the rest are skipped as not_reviewed).
    capped = {s["file"] for s in cov["skipped"] if s["reason"] == "file_cap"}
    assert capped == {"f0004", "f0005", "f0006"}, cov
    assert set(cov["reviewed"]) <= {"f0001", "f0002", "f0003"}, cov
