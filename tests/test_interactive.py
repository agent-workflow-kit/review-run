"""Interactive mode (issue #39): ``--mode interactive`` passes through to agent-spawn's window
placement, always with ``--no-promote``, and the run is still waited for and validated."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from review_run.errors import ReviewRunError
from review_run.preflight import RunRequest, plan_run
from tests.conftest import validate_against
from tests.golden_harness import GOLDEN, render
from tests.helpers import Result, run_cli
from tests.run_helpers import PR_URL, World
from tests.test_meta import artifact_text
from tests.test_outcome import python_shell
from tests.test_resume import ANSWER, answer_file, do_resume

INTERACTIVE = {"mode": "interactive"}


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    world.config()  # writes config.yaml

    def call(*argv: str) -> Result:
        return run_cli(capsys, "--config", str(world.tmp / "config.yaml"), *argv)

    return call


def stored_meta(run: Any) -> dict[str, Any]:
    return json.loads(Path(run.artifact_path).read_bytes())["meta"]["review_run"]  # type: ignore[no-any-return]


def launch_calls(world: World) -> list[Any]:
    return world.fb.calls("agent-spawn", "launch")


def normalized(world: World, argv: list[str], run_id: str) -> list[str]:
    return [a.replace(str(world.tmp), "<tmp>").replace(run_id, "<run>") for a in argv]


def test_the_launch_arguments_of_an_interactive_run_are_golden(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    run = world.run(request=INTERACTIVE)
    assert (run.state, run.reason) == ("done", None), run.failure
    (call,) = [c for c in launch_calls(world) if "--dry-run" not in c.argv]
    argv = list(call.argv)
    assert "--no-promote" in argv and "--wait" not in argv
    doc = {
        "launch_argv": normalized(world, argv, run.run_id),
        "warnings": sorted(run.warnings),
        "skill_checked": stored_meta(run)["skill_checked"],
    }
    path = GOLDEN / "run-interactive-launch.json"
    text = render(doc)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.write_text(text, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == text


def test_an_interactive_run_is_not_checked_and_says_so(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    run = world.run(request=INTERACTIVE)
    assert run.state == "done"
    assert sorted(run.warnings) == ["skill_unchecked", "tools_unchecked"]
    assert run.mode == "interactive"


def test_a_session_that_exits_without_a_report_ends_unreported_exit_14(world: World) -> None:
    """claude quit without a report (e.g. the user typed /exit): outcome exited-unreported."""
    world.fb.use("agent-spawn", "outcome", outcome="exited-unreported", end_reason="user_exit")
    run = world.run(request=INTERACTIVE)
    assert (run.state, run.reason, run.exit_code) == ("failed", "unreported", 14)
    assert run.mode == "interactive"
    assert world.fb.calls("agent-spawn", "teardown")


def test_a_window_closed_kills_the_session_and_ends_killed_exit_15(world: World) -> None:
    """Closing the window hangs up the session: claude-session reports outcome killed with end
    reason forwarded_hup, which review-run maps like any killed session (failed, killed, 15)."""
    world.fb.use("agent-spawn", "outcome", outcome="killed", end_reason="forwarded_hup")
    run = world.run(request=INTERACTIVE)
    assert (run.state, run.reason, run.exit_code) == ("failed", "killed", 15)
    assert run.mode == "interactive"
    assert world.fb.calls("agent-spawn", "teardown")


def test_no_tmux_exits_12_before_anything_is_allocated(world: World) -> None:
    world.fb.use("agent-spawn", "dry_run_no_tmux")
    with pytest.raises(ReviewRunError) as info:
        plan_run(RunRequest(pr=PR_URL, mode="interactive"), world.config(), world.root)
    assert (info.value.reason, info.value.exit_code) == ("no_tmux", 12)
    assert not (world.root / "runs").exists() or not list((world.root / "runs").iterdir())
    assert [c for c in launch_calls(world) if "--dry-run" not in c.argv] == []


def test_resume_of_an_interactive_run_passes_no_mode_or_placement(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    escalated = world.run(request=INTERACTIVE)
    assert escalated.state == "escalated" and escalated.mode == "interactive"
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", artifact_text=artifact_text())
    do_resume(world, answer_file(world, ANSWER))
    (call,) = world.fb.calls("agent-spawn", "resume")
    assert "--mode" not in call.argv and "--placement" not in call.argv
    assert "--no-promote" in call.argv


def test_the_post_run_payload_counts_zero_unexpected_tools_when_unchecked(world: World) -> None:
    out = world.tmp / "post.json"
    cmd = f"import sys;open({str(out)!r},'w').write(sys.stdin.read())"
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    run = world.run(request=INTERACTIVE, flag_hooks=(f"post-run={cmd}",))
    assert run.state == "done"
    payload = json.loads(out.read_text())
    assert (payload["tools_checked"], payload["tools_unexpected"]) == (False, 0)


def test_a_human_answer_through_agent_spawn_is_finalized_later_by_show(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    first = cli("--json", "run", PR_URL, "--mode", "interactive", "--actor", "human:alice")
    assert first.code == 13
    run_id = first.envelope()["run_id"]
    agent = first.envelope()["agent_id"]
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", artifact_text=artifact_text())
    answered = world.fb.run("agent-spawn", "resume", agent, "--wait", "--json")
    assert answered.returncode == 0, answered.stderr
    res = cli("--json", "show", run_id)
    assert res.code == 0
    doc = res.envelope()
    assert (doc["state"], doc["mode"]) == ("done", "interactive")
    assert "skill_unchecked" in doc["warnings"]


def test_the_cli_exits_12_no_tmux_and_allocates_nothing(world: World, cli) -> None:  # type: ignore[no-untyped-def]
    world.fb.use("agent-spawn", "dry_run_no_tmux")
    res = cli("--json", "run", PR_URL, "--mode", "interactive")
    assert res.code == 12
    doc = res.envelope()
    assert doc["error"]["reason"] == "no_tmux"
    assert cli("--json", "list").envelope()["runs"] == []


def test_a_headless_run_answered_with_resume_mode_interactive_is_finalized_unchecked(
    world: World,
    cli,  # type: ignore[no-untyped-def]
) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="needs-input")
    first = cli("--json", "run", PR_URL, "--actor", "human:alice")
    assert first.code == 13
    run_id, agent = first.envelope()["run_id"], first.envelope()["agent_id"]
    assert first.envelope()["mode"] == "headless"
    world.fb.use("agent-spawn", "resume_outcome", outcome="done", artifact_text=artifact_text())
    answered = world.fb.run(
        "agent-spawn", "resume", agent, "--mode", "interactive", "--wait", "--json"
    )
    assert answered.returncode == 0, answered.stderr
    res = cli("--json", "show", run_id)
    assert res.code == 0, res.err
    doc = res.envelope()
    assert doc["state"] == "done" and doc["mode"] == "headless"
    assert "skill_unchecked" in doc["warnings"] and "tools_unchecked" in doc["warnings"]
    assert doc.get("reason") is None


def post_run_payload(world: World, config_text: str, **request: Any) -> dict[str, Any]:
    out = world.tmp / "post-variant.json"
    cmd = f"import sys;open({str(out)!r},'w').write(sys.stdin.read())"
    world.config_text = config_text
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    run = world.run(request={**INTERACTIVE, **request}, flag_hooks=(f"post-run={cmd}",))
    assert run.state == "done", run.failure
    return json.loads(out.read_text())  # type: ignore[no-any-return]


def test_the_post_run_payload_is_unchecked_for_a_custom_profile(world: World) -> None:
    profile = world.tmp / "profile.json"
    profile.write_text(json.dumps({"permissions": {"allow": ["Skill"]}}))
    profile.chmod(0o600)
    payload = post_run_payload(
        world, f"skill: review-run:review-pr\npermission_profile: {profile}\n"
    )
    assert (payload["tools_checked"], payload["tools_unexpected"]) == (False, 0)
    validate_against("hooks/post-run.json", payload)


def test_the_post_run_payload_is_unchecked_for_the_subagents_profile(world: World) -> None:
    payload = post_run_payload(world, "skill: review-run:review-pr\nsubagents: true\n")
    assert (payload["tools_checked"], payload["tools_unexpected"]) == (False, 0)
    validate_against("hooks/post-run.json", payload)


def test_the_post_run_payload_of_an_unreported_run_validates(world: World) -> None:
    out = world.tmp / "post-unreported.json"
    cmd = f"import sys;open({str(out)!r},'w').write(sys.stdin.read())"
    world.fb.use("agent-spawn", "outcome", outcome="exited-unreported", end_reason="user_exit")
    run = world.run(request=INTERACTIVE, flag_hooks=(f"post-run={cmd}",))
    assert (run.state, run.reason) == ("failed", "unreported")
    payload = json.loads(out.read_text())
    assert (payload["state"], payload["reason"], payload["exit_code"]) == (
        "failed",
        "unreported",
        14,
    )
    assert "tools_checked" not in payload
    validate_against("hooks/post-run.json", payload)


def test_show_finalizes_an_unreported_interactive_run(  # type: ignore[no-untyped-def]
    world: World, cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_shell(monkeypatch, "review_run.recovery", "AgentFinalize")
    out = world.tmp / "show-post.json"
    cmd = f"import sys;open({str(out)!r},'w').write(sys.stdin.read())"
    world.fb.use("agent-spawn", "outcome", outcome="exited-unreported", end_reason="user_exit")
    first = cli("--json", "run", PR_URL, "--mode", "interactive", "--no-wait")
    assert first.code == 0, first.err
    run_id, agent = first.envelope()["run_id"], first.envelope()["agent_id"]
    assert world.fb.run("agent-spawn", "wait", agent, "--json").returncode == 14
    (world.tmp / "config.yaml").write_text(
        f"skill: review-run:review-pr\nhooks:\n  post-run:\n    - cmd: {json.dumps(cmd)}\n"
    )
    (world.tmp / "config.yaml").chmod(0o600)
    res = cli("--json", "show", run_id)
    assert res.code == 0, res.err
    doc = res.envelope()
    assert (doc["state"], doc["reason"], doc["exit_code"], doc["mode"]) == (
        "failed", "unreported", 14, "interactive",
    )  # fmt: skip
    validate_against("hooks/post-run.json", json.loads(out.read_text()))
