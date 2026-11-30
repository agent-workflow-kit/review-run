"""The autouse guard in conftest fails any test that reaches the real state root, config or HOME.

Every probe below uses an unwritable, nonexistent location: the guard must raise before anything
is opened, so no real directory is touched.

Seams are called through their modules (``store.default_state_root()``), never imported by name:
a name bound into a test module at collection time is the unwrapped original (the guard wraps
the module attributes once the session starts).
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import review_run
from review_run import audit, config, store
from tests import conftest
from tests.conftest import IsolationLeak

OUTSIDE = "/nonexistent-review-run-guard/home"


@pytest.fixture(autouse=True)
def expect_leaks(real_dirs_guard: None) -> Iterator[None]:
    """These tests provoke leaks on purpose: forget them before the guard's teardown check."""
    yield
    conftest._LEAKS.clear()  # noqa: SLF001


def test_store_open_outside_the_test_directory_fails() -> None:
    with pytest.raises(IsolationLeak):
        store.Store.open(Path(OUTSIDE) / "state")


def test_audit_files_outside_the_test_directory_fail() -> None:
    with pytest.raises(IsolationLeak):
        audit.AuditWriter(Path(OUTSIDE) / "state")._file.append_line(b"{}\n")  # noqa: SLF001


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


def test_a_config_discovered_from_a_lost_environment_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", OUTSIDE)
    with pytest.raises(IsolationLeak):
        config.load_config(None)


def test_the_process_environment_passed_explicitly_is_still_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", OUTSIDE)
    with pytest.raises(IsolationLeak):
        store.default_state_root(os.environ)
    with pytest.raises(IsolationLeak):
        store.default_state_root(env=os.environ)


def test_the_throwaway_peek_outside_the_test_directory_fails() -> None:
    with pytest.raises(IsolationLeak):
        store.peek_leaked_throwaway_count(Path(OUTSIDE) / "state")


def test_private_paths_and_explicit_environments_are_allowed(tmp_path: Path) -> None:
    assert store.default_state_root().is_relative_to(tmp_path)
    assert store.default_state_root(os.environ).is_relative_to(tmp_path)
    assert store.default_state_root({"XDG_STATE_HOME": "/x/y"}) == Path("/x/y/review-run")
    assert config.default_config_path().is_relative_to(tmp_path)


def test_undoing_the_private_home_is_caught_before_anything_is_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #104 mechanism: ``monkeypatch.undo()`` brings the real HOME/XDG back."""
    monkeypatch.undo()
    with pytest.raises(IsolationLeak):
        store.default_state_root()
    real_root = Path(os.path.expanduser("~")) / ".local" / "state" / "review-run"
    with pytest.raises(IsolationLeak):
        store.Store.open(real_root)


def test_a_leak_raised_in_a_thread_is_recorded() -> None:
    seen: list[BaseException] = []

    def work() -> None:
        try:
            store.Store.open(Path(OUTSIDE) / "state")
        except BaseException as exc:  # noqa: BLE001
            seen.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert len(seen) == 1
    assert len(conftest._LEAKS) == 1  # noqa: SLF001


def test_a_swallowed_leak_is_still_recorded() -> None:
    try:
        store.Store.open(Path(OUTSIDE) / "state")
    except BaseException:  # noqa: BLE001, S110
        pass
    assert len(conftest._LEAKS) == 1  # noqa: SLF001


def test_the_teardown_check_fails_a_test_with_recorded_leaks() -> None:
    conftest._LEAKS.append("a leak")  # noqa: SLF001
    with pytest.raises(pytest.fail.Exception):
        conftest._fail_on_leaks()  # noqa: SLF001
    conftest._fail_on_leaks()  # noqa: SLF001  (the list was cleared; nothing more to report)


SEAMS = (
    "default_state_root",
    "ensure_state_root",
    "default_config_path",
    "peek_leaked_throwaway_count",
    "_open_root",
)


def test_every_module_that_binds_a_guarded_seam_has_it_wrapped() -> None:
    found = 0
    for info in pkgutil.iter_modules(review_run.__path__):
        if info.name.startswith("__"):
            continue
        module = importlib.import_module(f"review_run.{info.name}")
        for name in SEAMS:
            if name in vars(module):
                found += 1
                qualname = getattr(module, name).__qualname__
                assert qualname.startswith("_wrapped.<locals>.guard"), (info.name, name)
    assert found >= len(SEAMS)
