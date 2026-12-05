"""``review-run validate`` (issue #55): offline, read-only, closed output, distinct exit codes."""

from __future__ import annotations

import os
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from review_run import installrun, sandbox
from review_run.gateway import CompletedRun, ToolMissing
from review_run.sandbox import Probe
from tests.conftest import validate_against
from tests.golden_harness import check_golden
from tests.helpers import Result, run_cli
from tests.run_helpers import World
from tests.test_preflight import extra_plugin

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
    # the platform seam: these tests describe Linux (bwrap) on any host; the macOS tests below
    # set their own seam after this fixture ran
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "linux"}))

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


def test_validate_explains_a_umask_002_checkout_and_passes_after_the_fix(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    for item in [world.plugin, *world.plugin.rglob("*")]:
        item.chmod(0o775 if item.is_dir() else 0o664)
    (world.plugin / "CLAUDE.md").chmod(0o775)  # an executable file exercises the mode mask
    res = cli("--json", "validate")
    error = res.envelope()["error"]
    assert res.code == 2 and error["code"] == "config_invalid"
    assert "umask 002" in error["message"]
    real = str(world.plugin.resolve())
    assert f"chmod -R g-w,o-w {shlex.quote(real)}" in error["message"]
    assert "details" not in error or "key" not in (error["details"] or {})
    for item in [Path(real), *Path(real).rglob("*")]:
        item.chmod(item.stat().st_mode & 0o7777 & ~0o022)  # `chmod -R g-w,o-w`
    assert cli("--json", "validate").code == 0


def test_a_world_writable_bundled_plugin_stays_refused_by_validate(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    (world.plugin / "CLAUDE.md").chmod(0o646)
    assert cli("--json", "validate").code == 2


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
        ("unsupported", "preferred", ["sandbox_lowered"]),  # not Linux: no bwrap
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


@pytest.mark.parametrize(
    ("state", "reason"),
    [("unsupported", "sandbox_unsupported"), ("unavailable", "sandbox_unavailable")],
)
@pytest.mark.parametrize("mode", ["preferred", "required"])
def test_a_missing_filter_warns_with_the_skip_reason_never_lowered(  # type: ignore[no-untyped-def]
    cli, monkeypatch: pytest.MonkeyPatch, state: str, reason: str, mode: str
) -> None:
    found = Probe(state, "/usr/bin/bwrap", "0.10.0", filter_missing=True)
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: found)
    res = cli("--json", "validate", config=f"{CODE}      sandbox: {mode}\n")
    doc = res.envelope()
    validate_against("cli/validate.json", doc)
    assert doc["warnings"] == [reason]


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


def test_with_private_home_and_xdg_dirs_it_answers_and_creates_nothing(
    cli, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:  # type: ignore[no-untyped-def]
    home = world.tmp / "private-home"
    for name, sub in (("XDG_CONFIG_HOME", "cfg"), ("XDG_STATE_HOME", "state")):
        (home / sub).mkdir(parents=True)
        monkeypatch.setenv(name, str(home / sub))
    monkeypatch.setenv("HOME", str(home))
    res = cli("--json", "validate")
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/validate.json", doc)
    assert doc["state_root"] == "absent"
    assert not (home / "state" / "review-run").exists()


def test_no_untrusted_text_is_echoed(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("pr-comment", "--version", {"stdout_raw": "pr-comment \x1b[31mevil 1.2.3\n"})
    res = cli("--json", "validate")
    assert res.code == 0
    assert "evil" not in res.out + res.err and "\x1b" not in res.out + res.err
    assert res.envelope()["warnings"] == ["tool_version_unknown"]


# -- plugin trees, skills, sandbox defaults, check order, wtctl --------------------------------


def refused_tree(tmp: Any, name: str) -> Any:
    """A plugin tree the run-time walk refuses (a fifo is a special file)."""
    base = extra_plugin(tmp, name)
    os.mkfifo(base / "pipe")
    return base


def test_a_failing_global_plugin_dirs_tree_is_exit_2_plugin_dirs(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    tree = refused_tree(world.tmp, "bad")
    res = cli("--json", "validate", config=f"plugin_dirs: [{tree}]\nskill: review-run:review-pr\n")
    assert res.code == 2
    error = res.envelope()["error"]
    assert (error["code"], error["details"]["key"]) == ("config_invalid", "plugin_dirs")


def test_a_failing_repo_plugin_dirs_tree_is_exit_2_plugin_dirs(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    tree = refused_tree(world.tmp, "bad")
    res = cli("--json", "validate", config=f"repos:\n  {REPO}:\n    plugin_dirs: [{tree}]\n")
    assert res.code == 2
    error = res.envelope()["error"]
    assert (error["code"], error["details"]["key"]) == ("config_invalid", "plugin_dirs")


def test_plugins_counts_the_bundled_tree_and_each_distinct_extra_tree(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    one = extra_plugin(world.tmp, "one")
    two = extra_plugin(world.tmp, "two")
    config = (
        f"plugin_dirs: [{one}]\nrepos:\n  {REPO}:\n    plugin_dirs: [{one}, {two}]\n"
        "  github.com/o/s:\n    plugin_dirs: [" + str(two) + "]\n"
    )
    res = cli("--json", "validate", config=config)
    assert res.code == 0
    assert res.envelope()["plugins"] == 3  # bundled, one, two: duplicates count once
    assert cli("--json", "validate").envelope()["plugins"] == 1


def test_an_omitted_sandbox_defaults_to_required(cli, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe("unavailable"))
    res = cli("--json", "validate", config=CODE)
    assert res.envelope()["warnings"] == ["sandbox_unavailable"]


def test_required_and_preferred_repos_warn_together(cli, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe("unavailable"))
    config = (
        f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make]\n      sandbox: required\n"
        "  github.com/o/s:\n    run_pr_code:\n      command: [make]\n      sandbox: preferred\n"
    )
    res = cli("--json", "validate", config=config)
    assert res.envelope()["warnings"] == ["sandbox_lowered", "sandbox_unavailable"]


def test_a_wtctl_that_fails_its_version_call_is_exit_12_lower_failed(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("wtctl", "--version", {"stdout_raw": "boom", "exit": 3})
    res = cli("--json", "validate", config=CODE)
    assert res.code == 12
    error = res.envelope()["error"]
    assert (error["reason"], error["tool"]) == ("lower_failed", "wtctl")


def test_wtctl_is_not_called_without_a_code_run(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("wtctl", "--version", {"stdout_raw": "boom", "exit": 3})
    assert cli("--json", "validate").code == 0


def test_the_config_is_checked_before_the_tools(
    cli, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    hide(world, monkeypatch, "forgectl")
    res = cli("--json", "validate", config="mode: sideways\n")
    assert res.code == 2
    assert res.envelope()["error"]["code"] == "config_invalid"


def test_a_sibling_that_fails_its_version_call_is_lower_failed(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    world.fb.script("pr-comment", "--version", {"stdout_raw": "", "exit": 3})
    res = cli("--json", "validate")
    assert res.code == 12
    error = res.envelope()["error"]
    assert (error["reason"], error["tool"]) == ("lower_failed", "pr-comment")


def test_an_existing_state_root_is_ok(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    (world.tmp / "xdg-state" / "review-run").mkdir(parents=True, mode=0o700)
    res = cli("--json", "validate")
    assert res.code == 0
    assert res.envelope()["state_root"] == "ok"


def test_human_mode_says_ok_with_warnings(
    cli, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    hide(world, monkeypatch, "wtctl")
    res = cli("validate", config=CODE)
    assert res.code == 0
    assert "warning: wtctl_missing" in res.out
    assert res.out.splitlines()[-1] == "ok, with warnings"


def test_an_unknown_skill_is_exit_2_skill_not_found(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate", config="skill: nosuch:thing\n")
    assert res.code == 2
    assert res.envelope()["error"]["reason"] == "skill_not_found"


def test_a_repos_unknown_skill_is_exit_2_skill_not_found(cli) -> None:  # type: ignore[no-untyped-def]
    res = cli("--json", "validate", config=f"repos:\n  {REPO}:\n    skill: review-run:nosuch\n")
    assert res.code == 2
    assert res.envelope()["error"]["reason"] == "skill_not_found"


def test_a_skill_of_a_configured_plugin_resolves(cli, world: World) -> None:  # type: ignore[no-untyped-def]
    tree = extra_plugin(world.tmp, "other", "deep")
    res = cli("--json", "validate", config=f"plugin_dirs: [{tree}]\nskill: other:deep\n")
    assert res.code == 0


def test_the_bundled_skill_is_ok(cli) -> None:  # type: ignore[no-untyped-def]
    assert cli("--json", "validate", config="skill: review-run:review-pr\n").code == 0


def test_the_sandbox_default_comes_from_the_config_module(
    cli, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from review_run import config as config_module

    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe("unavailable"))
    monkeypatch.setattr(
        config_module, "_run_pr_code_defaults", lambda: {"sandbox": "preferred", "command": []}
    )
    res = cli("--json", "validate", config=CODE)
    assert res.envelope()["warnings"] == ["sandbox_lowered"]


@pytest.mark.parametrize(
    ("mode", "state", "expected"),
    [
        (
            "required",
            "ok",
            ["sandbox_unsupported"],
        ),  # Seatbelt is weaker than bwrap: never `required`
        ("required", "unavailable", ["sandbox_unsupported"]),
        ("preferred", "ok", []),  # the code run is sandboxed by Seatbelt
        ("preferred", "unavailable", ["sandbox_lowered"]),
        ("preferred", "unsupported", ["sandbox_lowered"]),
        ("off", "ok", []),
    ],
)
def test_macos_sandbox_warnings(  # type: ignore[no-untyped-def]
    cli, monkeypatch: pytest.MonkeyPatch, mode: str, state: str, expected: list[str]
) -> None:
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "darwin"}))
    probed: list[int] = []

    def fake_probe(*a: object, **k: object) -> Probe:
        probed.append(1)
        return Probe(state, mechanism="seatbelt")

    monkeypatch.setattr(sandbox, "probe", fake_probe)
    res = cli("--json", "validate", config=f"{CODE}      sandbox: {mode}\n")
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/validate.json", doc)
    assert doc["warnings"] == expected
    if mode in ("required", "off"):  # `required` always skips on macOS and `off` never probes
        assert probed == [] and doc["sandbox_probe"] == "not_applicable"
    else:
        assert probed == [1] and doc["sandbox_probe"] == state


INSTALL_HOSTS = (
    f"{CODE}      install_command: [pip, install]\n      install_allow_hosts: [pypi.org]\n"
)


def test_an_install_phase_with_hosts_warns_when_the_host_has_no_python3(  # type: ignore[no-untyped-def]
    cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe("ok"))
    monkeypatch.setattr(installrun, "_python", lambda: None)
    doc = cli("--json", "validate", config=INSTALL_HOSTS).envelope()
    validate_against("cli/validate.json", doc)
    assert doc["warnings"] == ["sandbox_unavailable"]


def test_no_python3_warning_without_hosts_or_when_python3_exists(  # type: ignore[no-untyped-def]
    cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "probe", lambda *a, **k: Probe("ok"))
    monkeypatch.setattr(installrun, "_python", lambda: None)
    offline = f"{CODE}      install_command: [pip, install]\n"
    assert cli("--json", "validate", config=offline).envelope()["warnings"] == []
    assert cli("--json", "validate", config=CODE).envelope()["warnings"] == []
    monkeypatch.setattr(installrun, "_python", lambda: "/usr/bin/python3")
    assert cli("--json", "validate", config=INSTALL_HOSTS).envelope()["warnings"] == []
