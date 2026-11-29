"""Interactive mode (issue #39): ``--mode interactive`` passes through to agent-spawn's window
placement, always with ``--no-promote``, and the run is still waited for and validated."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from review_run.errors import ReviewRunError
from review_run.preflight import RunRequest, plan_run
from tests.golden_harness import GOLDEN, render
from tests.helpers import Result, run_cli
from tests.run_helpers import PR_URL, World
from tests.test_meta import artifact_text
from tests.test_resume import ANSWER, answer_file, do_resume

INTERACTIVE = {"mode": "interactive"}


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    world.config()  # writes config.yaml

    def call(*argv: str) -> Result:
        return run_cli(capsys, "--config", str(world.tmp / "config.yaml"), *argv)

    return call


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
        "skill_checked": False,
    }
    path = GOLDEN / "run-interactive-launch.json"
    text = render(doc)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.write_text(text, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == text
    assert "skill_unchecked" in doc["warnings"]


def test_an_interactive_run_is_not_checked_and_says_so(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="done", artifact_text=artifact_text())
    run = world.run(request=INTERACTIVE)
    assert run.state == "done"
    assert sorted(run.warnings) == ["skill_unchecked", "tools_unchecked"]
    assert run.mode == "interactive"


def test_a_window_closed_without_a_report_ends_unreported_exit_14(world: World) -> None:
    world.fb.use("agent-spawn", "outcome", outcome="exited-unreported")
    run = world.run(request=INTERACTIVE)
    assert (run.state, run.reason, run.exit_code) == ("failed", "unreported", 14)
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
    assert answered.returncode in (0, 13), answered.stderr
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
