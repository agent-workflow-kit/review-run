"""review-run imports and runs its read-only commands on a platform without Linux-only names
(issue #152: ``os.O_PATH`` was read at import in ``prune.py``, so every command crashed on macOS).

``tests/non_linux_harness.py`` makes a fresh interpreter look like macOS: ``sys.platform`` is
``darwin`` and the Linux-only names are deleted before review-run is imported. A static scan
then keeps new import-level uses of such names out of ``src/``.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from review_run import prune, sandbox

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "review_run"
HARNESS = ROOT / "tests" / "non_linux_harness.py"


def run_harness(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "NO_COLOR": "1",
    }
    return subprocess.run(
        [sys.executable, "-I", str(HARNESS), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )


def test_every_module_imports_without_linux_only_names(tmp_path: Path) -> None:
    res = run_harness(tmp_path, "import")
    assert res.returncode == 0, res.stderr
    assert int(res.stdout.strip()) >= 50  # every module under src/review_run was imported


def test_version_runs(tmp_path: Path) -> None:
    res = run_harness(tmp_path, "cli", "--version")
    assert (res.returncode, res.stdout.startswith("review-run ")) == (0, True), res.stderr


def test_list_json_on_an_empty_store(tmp_path: Path) -> None:
    res = run_harness(tmp_path, "cli", "--json", "list")
    assert res.returncode == 0, res.stderr
    assert isinstance(json.loads(res.stdout), dict)


def test_validate_with_a_bad_config_exits_2(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("not_a_key: [1\n")
    res = run_harness(tmp_path, "cli", "--json", "validate", "--config", str(bad))
    assert res.returncode == 2, res.stderr
    assert json.loads(res.stdout)["error"]["code"] == "config_invalid"


# -- the static scan ----------------------------------------------------------------------------

#: Names that exist on Linux only (absent on macOS), by module.
LINUX_ONLY: dict[str, frozenset[str]] = {
    "os": frozenset(
        {
            "O_PATH", "O_TMPFILE", "O_NOATIME", "O_DIRECT", "pidfd_open", "P_PIDFD",
            "memfd_create", "posix_fadvise", "posix_fallocate", "sched_getaffinity",
            "sched_setaffinity", "sched_getscheduler", "sched_setscheduler", "waitid", "eventfd",
            "copy_file_range", "splice", "pipe2", "getresuid", "getresgid", "setresuid",
            "setresgid", "getxattr", "setxattr", "listxattr", "removexattr",
        }
    ),
    "signal": frozenset({"pidfd_send_signal", "SIGPWR", "SIGSTKFLT", "SIGRTMIN", "SIGRTMAX"}),
    "select": frozenset({"epoll", "EPOLLIN", "EPOLLOUT"}),
    "socket": frozenset({"SO_PEERCRED", "AF_NETLINK", "AF_PACKET"}),
}  # fmt: skip

#: Direct uses inside a function body (run only after a platform check): (file, name) -> count.
#: A new entry needs a platform branch next to it and a reason here.
FUNCTION_ALLOWED: dict[tuple[str, str], int] = {
    # prune: the Linux branch of _pin_flags, taken only when sys.platform is linux
    ("prune.py", "os.O_PATH"): 1,
    # sandbox.open_ro_binds: bwrap exists only on Linux (decide() never sandboxes elsewhere);
    # the function refuses first when the platform has no O_PATH
    ("sandbox.py", "os.O_PATH"): 1,
    # gateway._leader_exited: guarded by hasattr(os, "waitid"), poll() otherwise
    ("gateway.py", "os.waitid"): 1,
}


def uses(source: str) -> tuple[list[str], list[str]]:
    """``(import-level, function-level)`` references to a Linux-only name, as ``mod.name``."""
    tree = ast.parse(source)
    top: list[str] = []
    inner: list[str] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.attr in LINUX_ONLY.get(node.value.id, frozenset())
        ):
            (inner if in_function else top).append(f"{node.value.id}.{node.attr}")
        entering = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
        for child in ast.iter_child_nodes(node):
            visit(child, in_function or entering)

    visit(tree, False)
    return top, inner


def test_the_scan_sees_import_level_and_function_level_uses() -> None:
    top, inner = uses("import os\nX = os.O_PATH | 1\ndef f():\n    return os.pidfd_open(1)\n")
    assert (top, inner) == (["os.O_PATH"], ["os.pidfd_open"])
    assert uses("import os\nX = getattr(os, 'O_PATH', 0)\n") == ([], [])


def test_no_module_reads_a_linux_only_name_at_import() -> None:
    bad = {
        p.name: top
        for p in sorted(SRC.glob("*.py"))
        if (top := uses(p.read_text(encoding="utf-8"))[0])
    }
    assert bad == {}


def test_function_level_uses_of_linux_only_names_are_the_allowed_ones() -> None:
    found: dict[tuple[str, str], int] = {}
    for p in sorted(SRC.glob("*.py")):
        for name in uses(p.read_text(encoding="utf-8"))[1]:
            found[(p.name, name)] = found.get((p.name, name), 0) + 1
    assert found == FUNCTION_ALLOWED


@pytest.mark.parametrize("name", ["prune.py", "sandbox.py"])
def test_a_function_level_use_sits_beside_a_platform_check(name: str) -> None:
    text = (SRC / name).read_text(encoding="utf-8")
    assert "sys.platform" in text


# -- the prune chmod and the ro_binds opener off Linux ------------------------------------------


def on_platform(monkeypatch: pytest.MonkeyPatch, module: object, platform: str) -> None:
    """Make one module see another ``sys.platform`` (the real one is left alone)."""
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))


@pytest.fixture
def locked(tmp_path: Path) -> Iterator[tuple[int, Path, os.stat_result]]:
    """A directory under an open parent descriptor, mode 0500 (owner readable, as a stand-in for
    the unreadable one: the macOS branch is exercised with ``O_RDONLY`` where ``O_EVTONLY`` does
    not exist)."""
    parent = tmp_path / "parent"
    parent.mkdir()
    victim = parent / "victim"
    victim.mkdir(mode=0o700)
    victim.chmod(0o500)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd, victim, os.stat(victim)
    finally:
        victim.chmod(0o700)
        os.close(fd)


def test_prune_chmods_through_fchmod_on_macos(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")
    monkeypatch.setattr(prune, "_DARWIN_O_EVTONLY", os.O_RDONLY)  # the flag does not exist here
    real_chmod = os.chmod
    paths: list[object] = []

    def spy(path: object, mode: int, **kw: Any) -> None:
        paths.append(path)
        real_chmod(path, mode, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(prune.os, "chmod", spy)
    prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    assert victim.stat().st_mode & 0o777 == 0o700
    assert paths == []  # never a path-based chmod, never /proc


def test_prune_on_macos_refuses_an_entry_that_is_not_the_one_seen(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")
    monkeypatch.setattr(prune, "_DARWIN_O_EVTONLY", os.O_RDONLY)
    stale = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)
    with pytest.raises(prune.RemoveError) as err:
        prune._chmod_directory(fd, "victim", stale)  # type: ignore[arg-type]  # noqa: SLF001
    assert err.value.code == "unsafe_path"
    assert victim.stat().st_mode & 0o777 == 0o500


def test_prune_on_macos_never_follows_a_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    victim.chmod(0o700)
    victim.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o500)
    victim.symlink_to(elsewhere, target_is_directory=True)
    on_platform(monkeypatch, prune, "darwin")
    monkeypatch.setattr(prune, "_DARWIN_O_EVTONLY", os.O_RDONLY)
    try:
        with pytest.raises(OSError):
            prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
        assert elsewhere.stat().st_mode & 0o777 == 0o500
    finally:
        elsewhere.chmod(0o700)


def test_prune_on_another_platform_chmods_nothing(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "freebsd14")
    with pytest.raises(prune.RemoveError) as err:
        prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    assert err.value.code == "delete_failed"
    assert victim.stat().st_mode & 0o777 == 0o500


def test_open_ro_binds_refuses_cleanly_off_linux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    on_platform(monkeypatch, sandbox, "darwin")
    with pytest.raises(sandbox.RoBindRefused):
        sandbox.open_ro_binds([str(tmp_path)])
