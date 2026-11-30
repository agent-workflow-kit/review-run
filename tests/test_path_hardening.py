"""Issue #99: a tool is never resolved through a relative ``PATH`` component.

Every test puts an executable named like a tool in the current directory, with a ``PATH`` that
reaches it only through ``.``, an empty component or a relative directory. The executable writes a
marker file when it runs, so "never executed" is observed, not assumed.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_run import cron, preflight, sandbox, validate
from review_run import gateway as gw
from review_run.errors import ReviewRunError
from review_run.gateway import SystemGateway, ToolMissing
from tests.conftest import REAL_WHICH

TRAP = "#!/bin/sh\ntouch ran-marker\necho 'bubblewrap 0.10.0'\nexit 0\n"
GOOD = "#!/bin/sh\necho good\n"


def executable(directory: Path, name: str, text: str = TRAP) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The current directory, holding a trap for every tool name, plus ``bin/`` with the same."""
    work = tmp_path / "work"
    work.mkdir()
    for name in (*preflight.REQUIRED_TOOLS, "wtctl", "bwrap", "crontab", "review-run", "git"):
        executable(work, name)
        executable(work / "bin", name)
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def system_gateway() -> Iterator[None]:
    previous = gw.set_gateway(SystemGateway())
    yield
    gw.set_gateway(previous)


def no_marker(cwd: Path) -> None:
    assert not (cwd / "ran-marker").exists()
    assert not (cwd / "bin" / "ran-marker").exists()


RELATIVE_PATHS = [".", "", ":", ".:", ":.", "bin", "./bin", "..", "a/../bin", ".:bin:", "bin:."]


# -- the resolver ------------------------------------------------------------------------------


@pytest.mark.parametrize("path", RELATIVE_PATHS)
def test_resolver_ignores_every_non_absolute_component(cwd: Path, path: str) -> None:
    assert gw.resolve_program("forgectl", path) is None


def test_resolver_returns_an_absolute_path_and_keeps_symlinks(cwd: Path, tmp_path: Path) -> None:
    real = executable(tmp_path / "real", "tool", GOOD)
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    (link_dir / "forgectl").symlink_to(real)
    found = gw.resolve_program("forgectl", f".:{link_dir}")
    assert found == str(link_dir / "forgectl")


def test_resolver_first_absolute_match_wins_and_skips_non_executables(
    cwd: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "forgectl").write_text("x")  # not executable
    (plain / "dirtool").mkdir()
    good = executable(tmp_path / "good", "forgectl", GOOD)
    path = f"bin::{plain}:{good.parent}"
    assert gw.resolve_program("forgectl", path) == str(good)
    assert gw.resolve_program("dirtool", path) is None


def test_resolver_uses_the_default_path_when_none_is_given(cwd: Path) -> None:
    assert gw.resolve_program("definitely-not-a-tool-99", None) is None


@pytest.mark.parametrize("name", ["", "a/b", "../x", "./forgectl", "/bin/sh", "a\0b"])
def test_resolver_only_resolves_bare_names(cwd: Path, name: str) -> None:
    assert gw.resolve_program(name, "/bin:/usr/bin") is None


def test_an_absolute_entry_is_unchanged(cwd: Path, tmp_path: Path) -> None:
    good = executable(tmp_path / "abs", "forgectl", GOOD)
    assert gw.resolve_program("forgectl", f"{good.parent}:.") == str(good)


# -- the gateway -------------------------------------------------------------------------------


@pytest.mark.parametrize("path", RELATIVE_PATHS)
def test_run_does_not_execute_a_tool_from_a_relative_component(cwd: Path, path: str) -> None:
    with pytest.raises(ToolMissing):
        SystemGateway().run(["forgectl", "--version"], timeout=30, env={"PATH": path})
    no_marker(cwd)


def test_run_without_env_uses_our_path_and_ignores_relative_components(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", ".::bin")
    with pytest.raises(ToolMissing):
        SystemGateway().run(["forgectl"], timeout=30)
    no_marker(cwd)


def test_run_starts_the_tool_by_its_absolute_path(cwd: Path, tmp_path: Path) -> None:
    good = executable(tmp_path / "abs", "forgectl", GOOD)
    done = SystemGateway().run(["forgectl", "x"], timeout=30, env={"PATH": f".:bin:{good.parent}"})
    assert done.argv == (str(good), "x") and done.stdout == "good\n"
    no_marker(cwd)


def test_run_with_an_explicit_path_is_not_looked_up(cwd: Path, tmp_path: Path) -> None:
    good = executable(tmp_path / "abs", "forgectl", GOOD)
    done = SystemGateway().run([str(good)], timeout=30, env={"PATH": "."})
    assert done.argv == (str(good),)


def test_the_child_never_gets_a_relative_component_in_its_own_path(
    cwd: Path, tmp_path: Path
) -> None:
    show = executable(tmp_path / "abs", "showpath", '#!/bin/sh\nprintf "%s" "$PATH"\n')
    done = SystemGateway().run(
        ["showpath"], timeout=30, env={"PATH": f".:bin::{show.parent}:/usr/bin:rel"}
    )
    assert done.stdout == f"{show.parent}:/usr/bin"


def test_the_child_path_is_the_default_when_nothing_absolute_is_left(
    cwd: Path, tmp_path: Path
) -> None:
    show = executable(tmp_path / "abs", "showpath", '#!/bin/sh\nprintf "%s" "$PATH"\n')
    done = SystemGateway().run([str(show)], timeout=30, env={"PATH": ".:"})
    assert done.stdout == os.defpath


def test_lookup_never_falls_back_to_the_default_path_for_an_empty_path(cwd: Path) -> None:
    """An explicitly empty ``PATH`` finds nothing (only the child's ``PATH`` gets the default);
    an unset one looks on ``os.defpath``."""
    with pytest.raises(ToolMissing):
        SystemGateway().run(["sh"], timeout=30, env={"PATH": ""})
    assert gw.resolve_program("sh", None) == gw.resolve_program("sh", os.defpath)
    assert gw.resolve_program("sh", None) is not None


def test_spawn_detached_does_not_execute_from_a_relative_component(cwd: Path) -> None:
    with pytest.raises(ToolMissing):
        SystemGateway().spawn_detached(["forgectl"], timeout=30, env={"PATH": ".:bin:"})
    no_marker(cwd)


def _finish(handle: gw.CommandHandle) -> gw.CommandExit:
    """Wait for the supervised command to finish on its own (a slow start under load is fine)."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        done = handle.poll()
        if done is not None:
            return done
        time.sleep(0.02)
    state = _proc_state(handle.pid)
    children = _proc_state_of_children(handle.pid)
    handle.stop(1.0)  # cleanup only; the stop result is not a test outcome
    pytest.fail(
        f"the supervised command did not finish within 60 s (issue #111: the supervisor lost the "
        f"command's status once); supervisor pid {handle.pid} state {state}, children {children}"
    )


def _proc_state(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0].decode()
    except (OSError, IndexError):
        return "gone"


def _proc_state_of_children(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="ascii") as f:
            kids = f.read().split()
    except OSError:
        return "unreadable"
    return ", ".join(f"{k}:{_proc_state(int(k))}" for k in kids) or "none"


def test_start_command_starts_a_found_command_by_its_absolute_path(
    cwd: Path, tmp_path: Path
) -> None:
    # the current directory holds a same-named trap and comes first on the PATH
    executable(cwd, "mytool", TRAP)
    good = executable(tmp_path / "abs", "mytool", '#!/bin/sh\nprintf "%s" "$0"\n')
    out_path = tmp_path / "out"
    out = os.open(out_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        handle = SystemGateway().start_command(
            ["mytool"], env={"PATH": f".:{good.parent}"}, out_fd=out, cwd=str(cwd),
            supervised=True, limits=False, grace=1.0,
        )  # fmt: skip
        finished = _finish(handle)
        assert finished.incomplete is None
        assert finished.code == 0
    finally:
        os.close(out)
    assert out_path.read_text(encoding="utf-8") == str(good)
    no_marker(cwd)


def test_start_command_does_not_run_a_same_named_file_in_the_current_directory(
    cwd: Path, tmp_path: Path
) -> None:
    out = os.open(tmp_path / "out", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        handle = SystemGateway().start_command(
            ["forgectl"], env={"PATH": ".:bin:"}, out_fd=out, cwd=str(cwd),
            supervised=True, limits=False, grace=1.0,
        )  # fmt: skip
        finished = _finish(handle)
        assert finished.incomplete is None
        assert finished.code == 127
    finally:
        os.close(out)
    no_marker(cwd)


# -- every lookup ------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [".", "", "bin", ".:bin:"])
def test_preflight_check_tools_reports_tool_missing(
    cwd: Path, system_gateway: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("PATH", path)
    with pytest.raises(ReviewRunError) as caught:
        preflight.check_tools()
    assert caught.value.reason == "tool_missing"
    no_marker(cwd)


def test_preflight_tool_fact_never_reports_a_relative_tool(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", f".::bin:{sys.exec_prefix}/nonexistent")
    fact = preflight._tool_fact("forgectl", None)  # pyright: ignore[reportPrivateUsage]
    assert fact.path is None


def test_preflight_tool_fact_is_absolute(
    cwd: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = executable(tmp_path / "abs", "forgectl", GOOD)
    monkeypatch.setenv("PATH", f".:{good.parent}")
    fact = preflight._tool_fact("forgectl", None)  # pyright: ignore[reportPrivateUsage]
    assert fact.path == str(good)


def test_validate_wtctl_check_is_missing_not_executed(
    cwd: Path, system_gateway: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", ".:bin:")
    assert validate._wtctl(["required"]) is True  # pyright: ignore[reportPrivateUsage]
    no_marker(cwd)


def test_validate_reports_tool_missing_without_executing_a_relative_tool(
    cwd: Path, system_gateway: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", ".:bin:")
    config = tmp_path / "config.yaml"
    config.write_text("repos: {}\n", encoding="utf-8")
    config.chmod(0o600)
    with pytest.raises(ReviewRunError) as caught:
        validate.validate(config)
    assert caught.value.reason == "tool_missing"
    no_marker(cwd)


@pytest.mark.parametrize("path", [".", "", "bin", ".:bin:"])
def test_sandbox_probe_does_not_find_bwrap_in_a_relative_component(
    cwd: Path, system_gateway: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    # Regression guard: ``probe`` already refused a non-absolute result before #99 (this passes on
    # the old code too; ``test_sandbox_which_ignores_relative_components`` is the one that fails
    # there). The autouse fixture filters _which to fakes under tmp_path, and the work directory
    # is one: it would hide the lookup under test, so the real function is put back.
    monkeypatch.setattr(sandbox, "_which", REAL_WHICH)
    assert sandbox.probe("linux", {"PATH": path}) == sandbox.Probe("unavailable")
    no_marker(cwd)


def test_sandbox_which_ignores_relative_components(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_which", REAL_WHICH)
    assert sandbox._which("bwrap", ".:bin:") is None  # pyright: ignore[reportPrivateUsage]


def test_cron_crontab_lookup_ignores_relative_components(cwd: Path) -> None:
    """Regression guard only: ``Crontab.find`` already filtered relative components before #99,
    so this passes on the old code too (``locate_binary`` below is the one that failed)."""
    with pytest.raises(ReviewRunError) as caught:
        cron.Crontab.find({"PATH": ".:bin:", "HOME": str(cwd)})
    assert caught.value.reason == "tool_missing"
    no_marker(cwd)


def test_cron_locates_review_run_only_through_absolute_components(cwd: Path) -> None:
    with pytest.raises(ReviewRunError) as caught:
        cron.locate_binary("python", ".:bin:")
    assert caught.value.reason == "tool_missing"
    with pytest.raises(ReviewRunError):
        cron.locate_binary("review-run", ".:bin:")


def test_cron_path_dirs_never_takes_a_sibling_from_a_relative_component(
    cwd: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: ``path_dirs`` drops relative components before it looks up a sibling
    (as it did before #99), so a trap named like a sibling in the current directory is not used."""
    monkeypatch.setattr(cron, "_isdir", lambda p: p not in cron.SYSTEM_DIRS)
    good = executable(tmp_path / "abs", "review-run", GOOD)
    dirs = cron.path_dirs(str(good), f".:bin:{good.parent}", str(tmp_path / "home"))
    assert str(cwd) not in dirs and "bin" not in dirs and "." not in dirs


def test_cron_locates_review_run_on_an_absolute_component(cwd: Path, tmp_path: Path) -> None:
    good = executable(tmp_path / "abs", "review-run", GOOD)
    assert cron.locate_binary("python", f".:{good.parent}") == str(good)
