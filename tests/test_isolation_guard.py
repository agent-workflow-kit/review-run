"""The autouse guard in conftest fails any test that reaches the real state root, config or HOME.

Every probe below uses an unwritable, nonexistent location: the guard must raise before anything
is opened, so no real directory is touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from review_run import config
from review_run.audit import AuditWriter
from review_run.store import Store, default_state_root
from tests.conftest import IsolationLeak

OUTSIDE = "/nonexistent-review-run-guard/home"


def test_store_open_outside_the_test_directory_fails() -> None:
    with pytest.raises(IsolationLeak):
        Store.open(Path(OUTSIDE) / "state")


def test_audit_files_outside_the_test_directory_fail() -> None:
    with pytest.raises(IsolationLeak):
        AuditWriter(Path(OUTSIDE) / "state")._file.append_line(b"{}\n")  # noqa: SLF001


def test_a_state_root_resolved_from_a_lost_environment_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from review_run import cli

    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", OUTSIDE)
    with pytest.raises(IsolationLeak):
        cli.default_state_root()


def test_a_config_path_resolved_from_a_lost_environment_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", OUTSIDE)
    with pytest.raises(IsolationLeak):
        config.default_config_path()


def test_private_paths_and_explicit_environments_are_allowed(tmp_path: Path) -> None:
    assert default_state_root().is_relative_to(tmp_path)
    assert default_state_root({"XDG_STATE_HOME": "/x/y"}) == Path("/x/y/review-run")
    assert config.default_config_path().is_relative_to(tmp_path)
