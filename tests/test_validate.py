"""``review-run validate`` (issue #55): offline, read-only, closed output, distinct exit codes."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

import pytest

from review_run import sandbox
from review_run.gateway import CompletedRun, ToolMissing
from review_run.sandbox import Probe
from tests.conftest import validate_against
from tests.golden_harness import check_golden
from tests.helpers import Result, run_cli
from tests.run_helpers import World

REPO = "github.com/o/r"


def hide(world: World, monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    """``tool`` is not on PATH: its calls raise ``ToolMissing`` before any answer."""
    inner = world.router.run

    def run(argv: Sequence[str], **kwargs: Any) -> CompletedRun:
        if argv[0] == tool:
            raise ToolMissing(f"{tool} not found")
        return inner(argv, **kwargs)

    monkeypatch.setattr(world.router, "run", run)


CODE = f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n"


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("XDG_STATE_HOME", str(world.tmp / "xdg-state"))
    probes: list[str] = []

    def fake_probe(*_a: object, **_k: object) -> Probe:
        probes.append("probe")
        return Probe("ok", "/usr/bin/bwrap", "0.10.0")

    monkeypatch.setattr(sandbox, "probe", fake_probe)

    def call(*argv: str, config: str | None = None) -> Result:
        path = world.tmp / "config.yaml"
        path.write_text(config or world.config_text, encoding="utf-8")
        path.chmod(0o600)
        return run_cli(capsys, "--config", str(world.tmp / "config.yaml"), *argv)

    call.probes = probes  # type: ignore[attr-defined]
    return call


def test_a_valid_config_prints_the_schema_valid_object_and_exits_0(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate")
    assert res.code == 0
    check_golden("validate_ok.json", "cli/validate.json", res.envelope())


def test_the_same_ok_result_in_human_mode(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("validate")
    assert res.code == 0 and res.err == ""
    assert res.out.splitlines()[-1] == "ok"
    assert "tool agent-spawn: " in res.out


def test_quiet_prints_nothing_human(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--quiet", "validate")
    assert (res.code, res.out) == (0, "")


def test_an_invalid_config_is_exit_2_naming_the_key(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate", config="mode: sideways\n")
    assert res.code == 2
    doc = res.envelope()
    validate_against("cli/error.json", doc)
    assert (doc["error"]["code"], doc["error"]["details"]["key"]) == ("config_invalid", "mode")


def test_a_bad_entry_of_a_repo_is_reported(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate", config=f"repos:\n  {REPO}:\n    plugin_dirs: [relative]\n")
    assert res.code == 2
    assert "plugin_dirs" in res.envelope()["error"]["details"]["key"]


def test_a_missing_tool_is_exit_12_tool_missing(
    cli, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    hide(world, monkeypatch, "forgectl")
    res = cli("--json", "validate")
    assert res.code == 12
    doc = res.envelope()
    validate_against("cli/error.json", doc)
    assert (doc["error"]["reason"], doc["error"]["tool"]) == ("tool_missing", "forgectl")


def test_a_tool_that_is_too_old_is_exit_12(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("agent-spawn", "--version", {"stdout_raw": "agent-spawn 0.1.0\n"})
    res = cli("--json", "validate")
    assert res.code == 12
    assert res.envelope()["error"]["reason"] == "tool_too_old"


def test_an_unsafe_state_root_is_exit_12(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    target = world.tmp / "elsewhere"
    target.mkdir()
    state = world.tmp / "xdg-state"
    state.mkdir()
    os.symlink(target, state / "review-run")
    res = cli("--json", "validate")
    assert res.code == 12
    assert res.envelope()["error"]["reason"] == "state_unsafe"


def test_a_writable_bundled_plugin_is_config_invalid(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.plugin.chmod(0o775)
    res = cli("--json", "validate")
    assert res.code == 2
    assert res.envelope()["error"]["code"] == "config_invalid"


def test_a_code_run_without_wtctl_warns(cli, world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    hide(world, monkeypatch, "wtctl")
    res = cli("--json", "validate", config=CODE)
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/validate.json", doc)
    assert doc["warnings"] == ["wtctl_missing"] and doc["code_run"] is True
    assert doc["sandbox_probe"] == "ok"


@pytest.mark.parametrize(
    ("state", "mode", "expected"),
    [
        ("unavailable", "required", ["sandbox_unavailable"]),
        ("unsupported", "required", ["sandbox_unsupported"]),
        ("unavailable", "preferred", ["sandbox_lowered"]),
        ("ok", "required", []),
    ],
)
def test_sandbox_warnings(  # type: ignore[no-untyped-def]
    cli, monkeypatch: pytest.MonkeyPatch, state: str, mode: str, expected: list[str]
) -> None:
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe(state))
    config = f"{CODE}      sandbox: {mode}\n"
    res = cli("--json", "validate", config=config)
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/validate.json", doc)
    assert doc["warnings"] == expected
    assert doc["sandbox_probe"] == state


def test_nothing_is_probed_without_a_code_run_or_with_sandbox_off(cli) -> None:  # type: ignore[no-untyped-def]
    assert cli("--json", "validate").envelope()["sandbox_probe"] == "not_applicable"
    res = cli("--json", "validate", config=f"{CODE}      sandbox: off\n")
    assert res.envelope()["sandbox_probe"] == "not_applicable"
    assert cli.probes == []  # type: ignore[attr-defined]


def test_it_is_read_only_and_runs_only_version_calls(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate")
    assert res.code == 0
    assert not (world.tmp / "xdg-state" / "review-run").exists()
    assert all(call[1:] == ("--version",) for call in world.router.calls)
    assert {call[0] for call in world.router.calls} == {
        "forgectl", "pr-comment", "agent-spawn", "claude-session"
    }  # fmt: skip


def test_the_output_is_deterministic(cli) -> None:  # type: ignore[no-untyped-def]
    assert cli("--json", "validate").out == cli("--json", "validate").out


def test_without_home_or_xdg_it_still_answers(
    cli, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("HOME")
    res = cli("--json", "validate")
    assert res.code in (0, 12)
    doc = res.envelope()
    if res.code == 0:
        validate_against("cli/validate.json", doc)
    else:
        validate_against("cli/error.json", doc)


def test_no_untrusted_text_is_echoed(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("pr-comment", "--version", {"stdout_raw": "pr-comment \x1b[31mevil 1.2.3\n"})
    res = cli("--json", "validate")
    assert res.code == 0
    assert "evil" not in res.out + res.err and "\x1b" not in res.out + res.err
    assert res.envelope()["warnings"] == ["tool_version_unknown"]
