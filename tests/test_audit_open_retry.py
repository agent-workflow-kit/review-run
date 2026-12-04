"""``audit._open_safe`` retries an ``O_CREAT`` open that answers ENOENT on macOS only (#44)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from review_run import audit


def _enoent_then_real(times: int, calls: list[int], real_open: object) -> object:
    def fake(name: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        calls.append(flags)
        if len(calls) <= times:
            raise FileNotFoundError(2, "No such file or directory", name)
        return real_open(name, flags, mode, dir_fd=dir_fd)  # type: ignore[operator]

    return fake


def test_a_create_open_that_answers_enoent_once_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(audit, "_PLATFORM", "darwin")
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(1, calls, os.open))
    try:
        fd = audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT)  # noqa: SLF001
    finally:
        os.close(dir_fd)
    os.close(fd)
    assert len(calls) == 2 and (tmp_path / "a.jsonl").exists()
    assert all(c & os.O_NOFOLLOW and c & os.O_CREAT for c in calls)  # every retry as the first


def test_a_persistent_enoent_still_fails_after_the_bounded_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(audit, "_PLATFORM", "darwin")
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(10_000, calls, os.open))
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(calls) == audit._CREATE_RETRIES  # noqa: SLF001


def test_an_open_without_create_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(audit, "_PLATFORM", "darwin")
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(10_000, calls, os.open))
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("missing.jsonl", dir_fd, os.O_RDWR)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(calls) == 1


def test_a_persistent_enoent_retries_with_the_same_flags_and_mode_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit, "_PLATFORM", "darwin")
    seen: list[tuple[int, int]] = []

    def fake(name: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        seen.append((flags, mode))
        raise FileNotFoundError(2, "No such file or directory", name)

    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", fake)
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT, 0o600)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(seen) == audit._CREATE_RETRIES  # noqa: SLF001
    assert len(set(seen)) == 1
    flags, mode = seen[0]
    assert flags & os.O_NOFOLLOW and mode == 0o600


def test_enoent_with_create_is_not_retried_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux unchanged: an unlinked directory also answers ENOENT, and that is a real error."""
    monkeypatch.setattr(audit, "_PLATFORM", "linux")
    calls: list[int] = []
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(10_000, calls, os.open))
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(calls) == 1 and calls[0] & os.O_NOFOLLOW
