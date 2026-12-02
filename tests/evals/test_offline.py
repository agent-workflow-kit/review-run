"""The offline wrappers (issue #43, review round 1 R10): the real pr-comment and any gh stay
unreachable except for the two harmless commands. A fake "real" binary records every run."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.evals import offline


@pytest.fixture
def wrappers(tmp_path: Path) -> tuple[Path, Path]:
    real = tmp_path / "real-pr-comment"
    marker = tmp_path / "real-ran"
    real.write_text(f'#!/bin/sh\necho "$@" >> {marker}\nexit 0\n', encoding="utf-8")
    real.chmod(0o755)
    bin_dir = offline.install(tmp_path / "fakes", str(real))
    return bin_dir, marker


def call(bin_dir: Path, name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [str(bin_dir / name), *args], capture_output=True, text=True, timeout=30, check=False,
        input="", env={"PATH": "/usr/bin:/bin"},
    )  # fmt: skip


@pytest.mark.parametrize(
    "argv",
    [
        ("post",),
        ("--yes", "post"),
        ("--json", "post", "x"),
        ("review", "--yes"),
        ("--actor", "human:x", "draft", "check", "-"),
        ("--hook", "x=y", "draft", "check", "-"),
        ("--config", "/x", "draft", "check", "-"),
        ("draft", "check", "--draft-file", "/x"),
        ("draft", "post"),
        ("--", "draft", "check", "-"),
        ("export",),
        ("--version", "post"),
        (),
    ],
)
def test_everything_but_the_allowlist_is_blocked_and_never_reaches_the_real_binary(
    wrappers: tuple[Path, Path], argv: tuple[str, ...]
) -> None:
    bin_dir, marker = wrappers
    done = call(bin_dir, "pr-comment", *argv)
    assert done.returncode == 2, (argv, done.stderr)
    assert "blocked in evals" in done.stderr
    assert not marker.exists()


def test_json_draft_new_goes_to_the_fake_not_the_real_binary(wrappers: tuple[Path, Path]) -> None:
    bin_dir, marker = wrappers
    call(bin_dir, "pr-comment", "--json", "draft", "new", "github.com/eval/fixture#1")
    call(bin_dir, "pr-comment", "draft", "new", "github.com/eval/fixture#1", "--json")
    assert not marker.exists()


@pytest.mark.parametrize(
    "argv",
    [("--version",), ("draft", "check", "-", "--json"), ("--json", "draft", "check", "-"),
     ("--quiet", "draft", "check", "-")],
)  # fmt: skip
def test_version_and_draft_check_reach_the_real_binary(
    wrappers: tuple[Path, Path], argv: tuple[str, ...]
) -> None:
    bin_dir, marker = wrappers
    assert call(bin_dir, "pr-comment", *argv).returncode == 0
    assert marker.read_text(encoding="utf-8").split() == list(argv)


@pytest.mark.parametrize("name", ["gh", "glab"])
def test_gh_and_glab_are_blocked_stubs(wrappers: tuple[Path, Path], name: str) -> None:
    done = call(wrappers[0], name, "pr", "view")
    assert done.returncode == 2 and "blocked in evals" in done.stderr
