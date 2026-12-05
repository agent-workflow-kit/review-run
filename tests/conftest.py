"""Shared fixtures: a private HOME/XDG guard, a umask guard and JSON-schema helpers."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from review_run import gateway, procid, sandbox
from tests.fake_gateway import fake_gateway  # noqa: F401  (fixture)
from tests.fakes import fakebin, launch_inputs  # noqa: F401  (fixtures)
from tests.linux_only import LINUX_ONLY
from tests.proc_guard import REAL_POPEN, proc_tracker  # noqa: F401  (autouse fixture)
from tests.run_helpers import routed, world  # noqa: F401  (fixtures)

# The real sandbox lookup, before the autouse fixture below filters it (for the lookup's tests).
REAL_WHICH = sandbox._which  # pyright: ignore[reportPrivateUsage]


def _short_temp_root() -> None:
    """macOS's per-user temp directory (/var/folders/xx/.../T, 100+ characters once resolved) makes
    every test path long enough to cross limits that Linux's /tmp never reaches: the 200-character
    human error line (the fix command names the plugin path only if it fits) and the 104-byte
    AF_UNIX path. Linux tests live in /tmp; give macOS a short root too. A BSD directory hands
    its group to what is created in it, and /tmp's group is not the user's, so the root gets the
    user's own group (the config tests rely on a file's group being the effective one)."""
    root = Path(f"/tmp/rrt-{os.getuid()}")  # noqa: S108

    def private() -> bool:  # a link, another owner's directory or a loose mode is never used
        info = root.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_mode & 0o777 == 0o700
        )

    try:
        root.mkdir(mode=0o700, exist_ok=True)
        if private():  # checked before the chown, which would follow a link
            os.chown(root, -1, os.getegid())
            if private():
                # the directory stays after the tests (pytest keeps the last 3 base temps in it)
                os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(root))
    except OSError:
        pass  # keep the default temp directory


if sys.platform == "darwin":
    _short_temp_root()

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


@pytest.fixture(autouse=True)
def private_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point HOME and every XDG directory at a private temp dir for every test.

    Nothing a test starts may read or write the real home, config or state directories.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name, sub in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_STATE_HOME", ".local/state"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"),
    ):
        path = home / sub
        path.mkdir(parents=True)
        monkeypatch.setenv(name, str(path))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    for name in list(os.environ):
        if name.startswith("REVIEW_RUN_"):
            monkeypatch.delenv(name)
    yield home


class IsolationLeak(BaseException):
    """A test reached the real state root, config or HOME. A BaseException so no ``except
    Exception`` in the code under test can swallow it."""


# The test directory the guard enforces; None outside a test (the wrappers then pass through).
_PRIVATE_ROOT: Path | None = None
# Every leak message raised during the running test. A leak raised in a thread, an ``atexit``
# hook or swallowed by an ``except BaseException`` would otherwise vanish: the teardown of the
# test fails on a non-empty list.
_LEAKS: list[str] = []


def _fail_on_leaks() -> None:
    """Fail the current test if a leak was recorded since it started, then forget them."""
    leaks = list(_LEAKS)
    _LEAKS.clear()
    if leaks:
        pytest.fail("isolation leaks during the test: " + "; ".join(leaks), pytrace=False)


def _check_private(what: str, path: object) -> None:
    if _PRIVATE_ROOT is None:
        return
    resolved = os.path.realpath(os.fspath(path))  # type: ignore[arg-type]
    base = os.path.realpath(_PRIVATE_ROOT)
    if resolved != base and not resolved.startswith(base + os.sep):
        message = (
            f"{what} resolves to {resolved}, outside the test's directory {base}: "
            "HOME / XDG_* isolation was lost (monkeypatch.undo()? delenv?)"
        )
        _LEAKS.append(message)
        raise IsolationLeak(message)


def _wrapped(real: Any, what: str, *, path_arg: bool, env_arg: int | None) -> Any:
    def guard(*args: Any, **kwargs: Any) -> Any:
        if path_arg:
            _check_private(what, args[0] if args else next(iter(kwargs.values())))
        result = real(*args, **kwargs)
        if env_arg is not None:
            env = args[env_arg] if len(args) > env_arg else kwargs.get("env")
            # a resolver run on the process environment (None, or ``os.environ`` itself) must
            # stay private
            if env is None or env is os.environ:
                _check_private(what, result)
        return result

    return guard


@pytest.fixture(scope="session", autouse=True)
def real_dirs_guard_installed() -> Iterator[None]:
    """Wrap, once per session, every function that opens the state root, audit/log files or the
    default config path, so it fails with ``IsolationLeak`` before touching a directory outside
    the running test's own.

    The wrappers are not ``monkeypatch`` patches: a test's ``monkeypatch.undo()`` (which restores
    whatever was there before the test, i.e. the wrapper) cannot remove them, and patches a test
    makes on the same names undo in any order. Explicit config files (``--config``, repo
    fixtures) are plain inputs and not guarded; the default config path is.

    A name imported into a test module at import time (``from review_run.store import
    default_state_root``) is bound before this wrapping and bypasses it: call the seams through
    their modules (``store.default_state_root()``).
    """
    from review_run import audit, cli, config, dryrun, preflight, store, validate

    saved: list[tuple[Any, str, Any]] = []

    def put(module: Any, name: str, what: str, **how: Any) -> None:
        if hasattr(module, name):
            real = module.__dict__[name]
            saved.append((module, name, real))
            setattr(module, name, _wrapped(real, what, **how))

    for mod in (store, audit, preflight):
        put(mod, "ensure_state_root", "the state root", path_arg=True, env_arg=None)
    put(audit, "_open_root", "the audit/log root", path_arg=True, env_arg=None)
    for mod in (store, dryrun):
        put(mod, "peek_leaked_throwaway_count", "the throwaway peek", path_arg=True, env_arg=None)
    for mod in (store, cli, preflight, validate):
        put(mod, "default_state_root", "the default state root", path_arg=False, env_arg=0)
    put(config, "default_config_path", "the default config path", path_arg=False, env_arg=0)
    real_open = store.Store.open.__func__  # type: ignore[attr-defined]

    def guarded_open(cls: Any, root: Path | str, *args: Any, **kwargs: Any) -> Any:
        _check_private("the store root", root)
        return real_open(cls, root, *args, **kwargs)

    saved.append((store.Store, "open", store.Store.__dict__["open"]))
    store.Store.open = classmethod(guarded_open)  # type: ignore[method-assign,assignment]
    try:
        yield
    finally:
        for target, name, original in reversed(saved):
            setattr(target, name, original)


@pytest.fixture(autouse=True)
def real_dirs_guard(tmp_path: Path, real_dirs_guard_installed: None) -> Iterator[None]:
    """Arm the guard for this test: only paths under its ``tmp_path`` may be opened."""
    global _PRIVATE_ROOT  # noqa: PLW0603
    _PRIVATE_ROOT = tmp_path
    _LEAKS.clear()
    try:
        yield
    finally:
        _PRIVATE_ROOT = None
        _fail_on_leaks()


@pytest.fixture(autouse=True)
def no_real_bwrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sandbox probe finds only a ``bwrap`` under the test's own directory (a fake), never the
    machine's real one, so a run's outcome does not depend on what is installed."""
    real = REAL_WHICH

    def only_fakes(name: str, search: str) -> str | None:
        found = real(name, search)
        return found if found is not None and found.startswith(str(tmp_path) + os.sep) else None

    monkeypatch.setattr(sandbox, "_which", only_fakes)
    # a Mac's real /usr/bin/sandbox-exec is never found either (the macOS probe answers
    # ``unsupported`` as before D-52); tests of it pass their own ``exists`` and gateway
    monkeypatch.setattr(sandbox, "_exists", lambda _path: False)


@pytest.fixture(autouse=True)
def linux_sandbox_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sandbox's platform seam says Linux by default, on any host: the unit tests describe the
    ``bwrap`` paths (a code run under the default ``sandbox: required`` is skipped on macOS, D-52),
    so they must not depend on the machine they run on. A test of the macOS behavior sets its own
    seam (``monkeypatch.setattr(sandbox, "sys", ...)``) after this fixture ran. On Linux this sets
    what the platform already is."""
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "linux"}))


@pytest.fixture(autouse=True)
def temp_roots_not_reserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test's directories live in ``/tmp``, which ``ro_binds`` refuses (it holds host
    sockets): the refusal of the temporary roots is switched off, and ``strict_temp_roots`` (the
    tests of the refusal itself) switches it back on."""
    from review_run import config_semantic

    monkeypatch.setattr(config_semantic, "_TEMP_BIND_ROOTS", ())


@pytest.fixture
def strict_temp_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    from review_run import config_semantic

    monkeypatch.setattr(config_semantic, "_TEMP_BIND_ROOTS", ("/tmp", "/var/tmp"))  # noqa: S108


_BOOT_ID_CACHE: dict[tuple[str, ...], gateway.CompletedRun] = {}


@pytest.fixture(autouse=True)
def macos_process_identity(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """On macOS the process identity of a PID comes from ``ps`` and ``sysctl`` (no ``/proc``).
    Tests that store or check a runner identity would then reach the process guard and the fake
    gateway on every call. Give them the real, read-only tools directly, outside the gateway; on
    Linux nothing changes. ``tests/test_procid_macos.py`` tests the gateway path itself and keeps
    the real one."""
    if sys.platform != "darwin" or request.module.__name__.endswith("test_procid_macos"):
        return

    def direct(argv: list[str]) -> gateway.CompletedRun | None:
        key = tuple(argv)
        if key in _BOOT_ID_CACHE:  # the boot session does not change while the tests run
            return _BOOT_ID_CACHE[key]
        done = _direct(argv)
        if done is not None and argv[0] == procid._SYSCTL and done.returncode == 0:  # pyright: ignore[reportPrivateUsage]
            _BOOT_ID_CACHE[key] = done
        return done

    def _direct(argv: list[str]) -> gateway.CompletedRun | None:
        try:
            proc = REAL_POPEN(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(procid._MAC_ENV),  # pyright: ignore[reportPrivateUsage]
            )
        except OSError:
            return None
        try:
            out, err = proc.communicate(timeout=procid._MAC_TIMEOUT)  # pyright: ignore[reportPrivateUsage]
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return None
        return gateway.CompletedRun(
            tuple(argv), proc.returncode, gateway.decode(out), gateway.decode(err)
        )

    monkeypatch.setattr(procid, "_mac_run", direct)


@pytest.fixture(autouse=True)
def restore_umask() -> Iterator[None]:
    """`main()` sets umask 077 for the process; give every test the original back."""
    original = os.umask(0o022)
    os.umask(original)
    yield
    os.umask(original)


def _registry() -> Registry[Any]:
    registry: Registry[Any] = Registry()
    for path in sorted(SCHEMAS.rglob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        registry = registry.with_resource(doc["$id"], Resource.from_contents(doc))
    return registry


def validate_against(schema_name: str, instance: object) -> None:
    """Validate ``instance`` against ``schemas/<schema_name>`` (e.g. ``cli/error.json``)."""
    doc = json.loads((SCHEMAS / schema_name).read_text(encoding="utf-8"))
    Draft202012Validator(doc, registry=_registry()).validate(instance)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Off Linux, skip the tests named in ``tests/linux_only.py``, each with its stated reason."""
    if sys.platform.startswith("linux"):
        return
    for item in items:
        reason = LINUX_ONLY.get(item.nodeid.split("[", 1)[0])
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture
def linux_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``sandbox.probe`` judge the host as Linux (identity there). On macOS it would answer
    ``unsupported`` before reaching the fake ``bwrap``; a test of the logic around the probe (the
    skip order, the leak cap, the prompt) needs the fake's verdict. Tests of the platform answer
    itself patch the probe the other way and must not request this."""
    real = sandbox.probe
    monkeypatch.setattr(sandbox, "probe", lambda **kw: real("linux", **kw))
