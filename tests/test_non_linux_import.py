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
from typing import NamedTuple

import pytest

from review_run import prune, sandbox, seatbelt
from tests import non_linux_harness as harness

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

#: Names that exist on Linux only (absent on macOS), by module: the harness's own list, so the
#: scan and the simulated platform never disagree.
LINUX_ONLY: dict[str, frozenset[str]] = {
    module.__name__: frozenset(names) for module, names in harness.LINUX_ONLY.items()
}

#: Direct uses inside a function body, by file: the names a function may use after its own
#: platform check (the scan also demands that check inside the function). A new name needs a
#: platform branch next to it and a reason here.
FUNCTION_ALLOWED: dict[str, frozenset[str]] = {
    # prune._chmod_directory: the Linux branch, taken only when sys.platform is linux
    "prune.py": frozenset({"os.O_PATH"}),
    # sandbox.open_ro_binds: bwrap exists only on Linux (decide() never sandboxes elsewhere);
    # the function refuses first when the platform has no O_PATH
    "sandbox.py": frozenset({"os.O_PATH"}),
    # gateway._leader_exited: guarded by hasattr(os, "waitid"), poll() otherwise
    "gateway.py": frozenset({"os.waitid"}),
}


class Use(NamedTuple):
    name: str  # ``mod.name``
    in_function: bool  # evaluated when a function runs, not at import
    guarded: bool  # inside a function that mentions sys.platform, hasattr or getattr


def _mentions_a_check(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "platform"
            and isinstance(node.value, ast.Name)
            and node.value.id == "sys"
        ) or (isinstance(node, ast.Name) and node.id in ("hasattr", "getattr")):
            return True
    return False


def scan(source: str) -> list[Use]:
    """Every reference to a Linux-only name: ``os.X``, ``import os as o`` then ``o.X``, and
    ``from os import X``. Default arguments and decorators run at import, so they count with the
    enclosing scope."""
    tree = ast.parse(source)
    aliases = {m: m for m in LINUX_ONLY}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name in LINUX_ONLY and item.asname:
                    aliases[item.asname] = item.name
    found: list[Use] = []

    def visit(node: ast.AST, func: ast.AST | None, in_function: bool) -> None:
        guarded = func is not None and _mentions_a_check(func)
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in aliases
            and node.attr in LINUX_ONLY[aliases[node.value.id]]
        ):
            found.append(Use(f"{aliases[node.value.id]}.{node.attr}", in_function, guarded))
        if isinstance(node, ast.ImportFrom) and node.module in LINUX_ONLY and node.level == 0:
            for item in node.names:
                if item.name in LINUX_ONLY[node.module]:
                    found.append(Use(f"{node.module}.{item.name}", in_function, guarded))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            args = node.args
            outer: list[ast.AST] = [*args.defaults, *(d for d in args.kw_defaults if d)]
            if not isinstance(node, ast.Lambda):
                outer.extend(node.decorator_list)
            for part in outer:
                visit(part, func, in_function)
            inner_func = node if not isinstance(node, ast.Lambda) else func
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            for stmt in body:
                visit(stmt, inner_func, True)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, func, in_function)

    visit(tree, None, False)
    return found


def uses(source: str) -> tuple[list[str], list[str]]:
    """``(import-level, function-level)`` references to a Linux-only name, as ``mod.name``."""
    found = scan(source)
    return [u.name for u in found if not u.in_function], [u.name for u in found if u.in_function]


def test_the_scan_sees_import_level_and_function_level_uses() -> None:
    top, inner = uses("import os\nX = os.O_PATH | 1\ndef f():\n    return os.pidfd_open(1)\n")
    assert (top, inner) == (["os.O_PATH"], ["os.pidfd_open"])
    assert uses("import os\nX = getattr(os, 'O_PATH', 0)\n") == ([], [])


def test_default_arguments_and_decorators_are_import_level() -> None:
    src = (
        "import os\ndef f(a=os.O_PATH):\n    pass\n"
        "@dec(os.O_PATH)\ndef g(*, k=os.O_PATH):\n    pass\n"
    )
    assert uses(src) == (["os.O_PATH"] * 3, [])
    assert uses("import os\nclass C:\n    def m(self, a=os.O_PATH):\n        pass\n")[0] == [
        "os.O_PATH"
    ]


def test_a_use_in_a_function_body_is_not_import_level() -> None:
    assert uses("import os\ndef f():\n    x = lambda a=os.O_PATH: a\n") == ([], ["os.O_PATH"])


def test_from_imports_and_aliases_are_seen() -> None:
    assert uses("from os import O_PATH, getcwd\n") == (["os.O_PATH"], [])
    assert uses("import os as _os\nX = _os.O_PATH\n") == (["os.O_PATH"], [])
    assert uses("def f():\n    from os import pidfd_open\n") == ([], ["os.pidfd_open"])
    assert uses("import os\nfrom os import path\n") == ([], [])


def test_the_guard_check_needs_a_platform_check_inside_the_function() -> None:
    bare = scan("import os\ndef f():\n    return os.O_PATH\n")
    assert [u.guarded for u in bare] == [False]
    checked = scan(
        "import os, sys\ndef f():\n    if sys.platform == 'x':\n        return os.O_PATH\n"
    )
    assert [u.guarded for u in checked] == [True]
    probed = scan("import os\ndef f():\n    return hasattr(os, 'waitid') and os.waitid\n")
    assert [u.guarded for u in probed] == [True]


def test_the_scan_list_matches_the_harness_list() -> None:
    assert "os.O_PATH" in {f"{m}.{n}" for m, names in LINUX_ONLY.items() for n in names}
    assert LINUX_ONLY["signal"] >= {"SIGPOLL", "SIGPWR"}
    assert LINUX_ONLY["time"] >= {"CLOCK_BOOTTIME"}


def sources() -> Iterator[Path]:
    yield from sorted(SRC.rglob("*.py"))


def test_no_module_reads_a_linux_only_name_at_import() -> None:
    bad = {
        str(p.relative_to(SRC)): top
        for p in sources()
        if (top := uses(p.read_text(encoding="utf-8"))[0])
    }
    assert bad == {}


def test_function_level_uses_of_linux_only_names_are_the_allowed_ones() -> None:
    found: dict[str, set[str]] = {}
    unguarded: list[tuple[str, str]] = []
    for p in sources():
        for use in scan(p.read_text(encoding="utf-8")):
            found.setdefault(p.name, set()).add(use.name)
            if not use.guarded:
                unguarded.append((p.name, use.name))
    assert found == {k: set(v) for k, v in FUNCTION_ALLOWED.items()}
    assert unguarded == []  # each use sits in a function that checks the platform itself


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


def _by_name_chmod(
    monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, int | None, bool]]
) -> None:
    """Linux cannot ``chmod`` with ``follow_symlinks=False``: record the call, then chmod by name
    below the descriptor (the real macOS call is in ``..._on_a_real_mac``)."""
    real_chmod = os.chmod

    def standin(
        path: str, mode: int, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> None:
        calls.append((path, dir_fd, follow_symlinks))
        real_chmod(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(prune.os, "chmod", standin)


def test_prune_chmods_by_name_below_the_descriptor_on_macos(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")
    calls: list[tuple[str, int | None, bool]] = []
    _by_name_chmod(monkeypatch, calls)
    prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    assert victim.stat().st_mode & 0o777 == 0o700
    assert calls == [("victim", fd, False)]  # relative to the descriptor, never following a link


def test_prune_on_macos_refuses_an_entry_that_is_not_the_one_seen(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")
    calls: list[tuple[str, int | None, bool]] = []
    _by_name_chmod(monkeypatch, calls)
    stale = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)
    with pytest.raises(prune.RemoveError) as err:
        prune._chmod_directory(fd, "victim", stale)  # type: ignore[arg-type]  # noqa: SLF001
    assert err.value.code == "unsafe_path"
    assert victim.stat().st_mode & 0o777 == 0o500
    assert calls == []  # refused before any chmod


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
    calls: list[tuple[str, int | None, bool]] = []
    _by_name_chmod(monkeypatch, calls)
    try:
        with pytest.raises(prune.RemoveError) as err:
            prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
        assert err.value.code == "unsafe_path"
        assert elsewhere.stat().st_mode & 0o777 == 0o500
        assert calls == []  # refused by the first comparison, before any chmod

        # the same entry as a real directory reaches the chmod, and only with the no-follow flag
        victim.unlink()
        victim.mkdir(mode=0o700)
        reached = os.stat(victim)
        prune._chmod_directory(fd, "victim", reached)  # noqa: SLF001
        assert calls == [("victim", fd, False)]
    finally:
        elsewhere.chmod(0o700)


def test_prune_on_macos_an_entry_swapped_for_a_link_during_the_chmod_is_unsafe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, locked: tuple[int, Path, os.stat_result]
) -> None:
    """The second comparison: the chmod stand-in swaps the entry for a link, never following it
    (``follow_symlinks=False`` is asserted: a call that followed would fail this test)."""
    fd, victim, info = locked
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o500)
    on_platform(monkeypatch, prune, "darwin")
    calls: list[tuple[str, int | None, bool]] = []
    real_chmod = os.chmod

    def swap(
        path: str, mode: int, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> None:
        calls.append((path, dir_fd, follow_symlinks))
        real_chmod(victim, 0o700)
        victim.rmdir()
        victim.symlink_to(elsewhere, target_is_directory=True)

    monkeypatch.setattr(prune.os, "chmod", swap)
    try:
        with pytest.raises(prune.RemoveError) as err:
            prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        if victim.is_symlink():
            victim.unlink()
            victim.mkdir(mode=0o700)  # the fixture's cleanup chmods it
        elsewhere.chmod(0o700)
    assert err.value.code == "unsafe_path"
    assert calls == [("victim", fd, False)]


def test_prune_on_macos_a_platform_without_nofollow_chmod_is_a_closed_failure(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    """``os.chmod(..., follow_symlinks=False)`` raises NotImplementedError where the platform has
    no ``fchmodat`` with ``AT_SYMLINK_NOFOLLOW``: nothing is deleted, the pass does not crash."""
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")

    def unsupported(*_a: object, **_kw: object) -> None:
        raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")

    monkeypatch.setattr(prune.os, "chmod", unsupported)
    try:
        with pytest.raises(prune.RemoveError) as err:
            prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    finally:
        monkeypatch.undo()
    assert err.value.code == "delete_failed"
    assert victim.stat().st_mode & 0o777 == 0o500


def test_prune_on_macos_a_failed_chmod_is_a_closed_failure(
    monkeypatch: pytest.MonkeyPatch, locked: tuple[int, Path, os.stat_result]
) -> None:
    fd, victim, info = locked
    on_platform(monkeypatch, prune, "darwin")

    def refuse(*_a: object, **_kw: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(prune.os, "chmod", refuse)
    try:
        with pytest.raises(prune.RemoveError) as err:
            prune._chmod_directory(fd, "victim", info)  # noqa: SLF001
    finally:
        monkeypatch.undo()  # the fixture's own cleanup chmods
    assert err.value.code == "delete_failed"
    assert victim.stat().st_mode & 0o777 == 0o500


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


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_prune_removes_a_mode_000_run_dir_through_the_macos_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end through ``remove_run_dir`` on a simulated Mac. The stand-in is the by-name
    ``chmod`` (Linux cannot do ``follow_symlinks=False``); the real call stays in
    ``test_prune_removes_a_mode_000_run_dir_on_a_real_mac``."""
    runs = tmp_path / "state" / "runs"
    run = runs / "rr-abcdefgh"
    (run / "inputs").mkdir(parents=True, mode=0o700)
    (run / "inputs" / "f").write_text("x")
    run.chmod(0o000)
    on_platform(monkeypatch, prune, "darwin")
    calls: list[tuple[str, int | None, bool]] = []
    _by_name_chmod(monkeypatch, calls)
    try:
        assert prune.remove_run_dir(tmp_path / "state", "rr-abcdefgh") is True
    finally:
        if run.exists():
            run.chmod(0o700)
    assert not run.exists()
    assert [c[0] for c in calls] == ["rr-abcdefgh"]  # the macOS branch ran


@pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the real macOS chmod of a mode-000 directory"
)
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_prune_removes_a_mode_000_run_dir_on_a_real_mac(tmp_path: Path) -> None:
    """The unsimulated macOS branch (issue #44): the real by-name ``chmod`` of a
    run directory with mode 000 and a file inside."""
    runs = tmp_path / "state" / "runs"
    run = runs / "rr-abcdefgh"
    (run / "inputs").mkdir(parents=True, mode=0o700)
    (run / "inputs" / "f").write_text("x")
    run.chmod(0o000)
    try:
        assert prune.remove_run_dir(tmp_path / "state", "rr-abcdefgh") is True
    finally:
        if run.exists():
            run.chmod(0o700)
    assert not run.exists()


# -- the sandbox is never opened off Linux ------------------------------------------------------


class Opened(Exception):
    """Raised by the patched ``open_ro_binds``: it must never be reached off Linux."""


@pytest.mark.parametrize("mode", ["preferred", "off"])
def test_the_dry_run_never_opens_ro_binds_off_linux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    from review_run import dryrun

    def refuse(*a: object, **k: object) -> None:
        raise Opened

    on_platform(monkeypatch, sandbox, "darwin")
    monkeypatch.setattr(seatbelt, "SANDBOX_EXEC", "/nonexistent/sandbox-exec")  # a Mac without it
    monkeypatch.setattr(sandbox, "open_ro_binds", refuse)
    config = {"sandbox": mode, "ro_binds": [str(tmp_path)]}
    _probe, reason = dryrun._sandbox_facts(config, {"PATH": "/usr/bin"})  # noqa: SLF001
    assert reason is None  # lowered (preferred) or off: runs unsandboxed, nothing to bind


@pytest.mark.parametrize("mode", ["preferred", "required"])
def test_the_sandbox_is_unsupported_off_linux(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """A Mac without ``sandbox-exec`` (D-51): unsupported, as before the Seatbelt profile."""
    on_platform(monkeypatch, sandbox, "darwin")
    monkeypatch.setattr(seatbelt, "SANDBOX_EXEC", "/nonexistent/sandbox-exec")
    assert sandbox.probe().state == "unsupported"
    if mode == "preferred":
        decision = sandbox.decide(mode)
        assert (decision.sandboxed, decision.lowered) == (False, True)
    else:
        with pytest.raises(sandbox.SandboxSkip) as skip:
            sandbox.decide(mode)
        assert skip.value.reason == "sandbox_unsupported"
    assert sandbox.decide("off").sandboxed is False


def test_validate_never_opens_ro_binds_off_linux() -> None:
    """``validate`` only probes (``sandbox.probe``); it has no path to ``open_ro_binds``."""
    src = (SRC / "validate.py").read_text(encoding="utf-8")
    assert "open_ro_binds" not in src
