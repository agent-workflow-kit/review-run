"""The code-run sandbox (issue #33): argv golden, hostile inputs, the from-scratch environment,
``ro_binds`` by descriptor, the probe against the fake bwrap, and the decision matrix.

The fake ``bwrap`` was compared with a real bubblewrap 0.13.1 (``tests/live``, issue #36; see
``tests/fakebin/_bwrap.py``); what these tests prove is that the argv is well formed by that
grammar and says what the interface says.
"""

# ruff: noqa: E501

from __future__ import annotations

import dataclasses
import errno
import os
from pathlib import Path
from typing import Any

import pytest

from review_run import sandbox, seccomp
from review_run.sandbox import Probe, RoBindRefused, SandboxSkip
from tests.fakebin import _bwrap
from tests.fakes import FakeBin

WORKDIR = "/srv/wt/wt-aaaaaaaa"
BWRAP = "/usr/bin/bwrap"
FD = 12  # the seccomp descriptor of an argv under test
OK = Probe("ok", BWRAP, "0.10.0")
SIZE = ["--size", "67108864"]
ROOT_RO = ["--remount-ro", "/"]


def system_part(wsl: bool = False) -> list[str]:
    out = [
        "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-net", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--proc", "/proc", "--dev", "/dev", *SIZE, "--tmpfs", "/dev/shm", "--remount-ro", "/dev",
    ]  # fmt: skip
    for p in (
        "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/share",
        "/usr/include", "/usr/local", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl",
        "/etc/ca-certificates", "/etc/alternatives", "/etc/passwd", "/etc/group",
    ):  # fmt: skip
        out += ["--ro-bind-try", p, p]
    if wsl:
        out += [*SIZE, "--tmpfs", "/usr/lib/wsl"]
    out += [*SIZE, "--tmpfs", "/home/sandbox"]
    out += [*SIZE, "--tmpfs", "/tmp"]
    out += ["--dir", "/home/sandbox/.gh-empty", "--dir", "/home/sandbox/.glab-empty"]
    return out


@pytest.fixture(autouse=True)
def plain_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's own ``/lib`` may be a link: the golden argv is that of a layout without links
    (``test_a_merged_usr_layout...`` covers links)."""

    def not_a_link(path: str) -> str:
        raise OSError(22, "not a link", path)

    monkeypatch.setattr(sandbox, "_host_readlink", not_a_link)


# -- the argument list -------------------------------------------------------------------------


def test_the_argv_is_exactly_the_documented_profile() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["make", "test"], [(7, "/opt/rt")], seccomp_fd=FD)
    assert argv == [
        BWRAP, *system_part(), "--ro-bind-fd", "7", "/opt/rt",
        "--bind", WORKDIR, WORKDIR, *ROOT_RO, "--chdir", WORKDIR,
        "--seccomp", str(FD), "--", "make", "test",
    ]  # fmt: skip


def test_the_wsl_driver_store_is_hidden_only_when_asked() -> None:
    plain = sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD)
    wsl = sandbox.build_argv(BWRAP, WORKDIR, ["x"], wsl_dir=True, seccomp_fd=FD)
    assert "/usr/lib/wsl" not in plain
    i = wsl.index("/usr/lib/wsl")
    assert wsl[i - 3 : i] == [*SIZE, "--tmpfs"] and wsl.index("/etc/group") < i  # after /usr/lib


def test_every_tmpfs_is_sized_and_the_root_is_remounted_read_only_last() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(7, "/opt/rt")], wsl_dir=True, seccomp_fd=FD)
    tmpfs = [i for i, a in enumerate(argv) if a == "--tmpfs"]
    assert [argv[i + 1] for i in tmpfs] == ["/dev/shm", "/usr/lib/wsl", "/home/sandbox", "/tmp"]
    for i in tmpfs:
        assert argv[i - 2 : i] == SIZE
    dev = argv.index("--dev")
    assert argv[dev : dev + 8] == [
        "--dev",
        "/dev",
        *SIZE,
        "--tmpfs",
        "/dev/shm",
        "--remount-ro",
        "/dev",
    ]
    remounts = [i for i, a in enumerate(argv) if a == "--remount-ro"]
    assert [argv[i + 1] for i in remounts] == ["/dev", "/"]
    last = remounts[-1]
    assert all(
        a not in ("--bind", "--ro-bind-fd", "--tmpfs", "--dir")
        for a in argv[last : argv.index("--")]
    )
    assert argv.index("--bind") < last < argv.index("--chdir")


MERGED = {"/bin": "usr/bin", "/sbin": "usr/sbin", "/lib": "usr/lib", "/lib64": "usr/lib64"}


def merged_usr(path: str) -> str:
    if path in MERGED:
        return MERGED[path]
    raise OSError(22, "not a link", path)


def test_a_merged_usr_layout_recreates_the_links_instead_of_binding_them_again() -> None:
    argv = sandbox.build_argv(
        BWRAP, WORKDIR, ["x"], wsl_dir=True, readlink=merged_usr, seccomp_fd=FD
    )
    for path, target in MERGED.items():
        i = argv.index(path)
        assert argv[i - 2 : i + 1] == ["--symlink", target, path]
        assert ["--ro-bind-try", path, path] != argv[i - 2 : i + 1]
    assert argv.index("/lib") > argv.index("/usr/lib")  # after the /usr binds
    assert argv.index("/lib") < argv.index("/usr/lib/wsl")
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind-try"]
    assert "/lib" not in binds and "/usr/lib" in binds and "/etc/ssl" in binds
    _bwrap.parse(argv[1:])


def test_every_symlink_target_in_usr_is_covered_by_an_earlier_bind() -> None:
    argv = sandbox.build_argv(
        BWRAP, WORKDIR, ["x"], wsl_dir=False, readlink=merged_usr, seccomp_fd=FD
    )
    bound: list[str] = []
    for i, a in enumerate(argv):
        if a == "--ro-bind-try":
            bound.append(argv[i + 1])
        elif a == "--symlink":
            target = "/" + argv[i + 1]
            assert any(target == b or target.startswith(b + "/") for b in bound), target
    assert "/usr/sbin" in bound


def test_a_link_leading_outside_usr_or_a_plain_directory_is_still_bound() -> None:
    def outside(path: str) -> str:
        if path == "/lib":
            return "/opt/lib"
        if path == "/lib64":
            return "../usr/lib64"  # relative, resolves to /usr/lib64
        raise OSError(22, "not a link", path)

    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], readlink=outside, seccomp_fd=FD)

    def entry(path: str) -> list[str]:
        i = next(
            i
            for i, a in enumerate(argv)
            if a in ("--ro-bind-try", "--symlink") and argv[i + 2] == path
        )
        return argv[i : i + 3]

    assert entry("/lib") == ["--ro-bind-try", "/lib", "/lib"]
    assert entry("/lib64") == ["--symlink", "../usr/lib64", "/lib64"]
    assert entry("/bin") == ["--ro-bind-try", "/bin", "/bin"]


def test_the_profile_never_shares_the_network_or_the_host() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(5, "/opt/a")], seccomp_fd=FD)
    for forbidden in (
        "--share-net",
        "--unshare-all",
        "--dev-bind",
        "--bind-try",
        "--setenv",
        "--clearenv",
    ):
        assert forbidden not in argv
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
    assert binds == [WORKDIR]  # the throwaway is the only writable host path
    assert "/usr" not in argv and "/home" not in argv  # never all of /usr
    assert [a for i, a in enumerate(argv) if a == "/" and argv[i - 1] != "--remount-ro"] == []
    ro = {argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind-try"}
    assert ro.isdisjoint({"/run", "/var", "/mnt", "/sys", "/root", "/etc", "/home"})


def test_the_argv_is_accepted_by_the_fake_grammar_with_open_descriptors(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_PATH | os.O_DIRECTORY)
    sfd = seccomp.open_fd()
    try:
        argv = sandbox.build_argv(
            BWRAP, WORKDIR, ["make", "-j2"], [(fd, str(tmp_path))], seccomp_fd=sfd
        )
        parsed = _bwrap.parse(argv[1:], check_fds=True)
    finally:
        os.close(fd)
        os.close(sfd)
    assert parsed.command == ["make", "-j2"]
    assert parsed.args_of("--ro-bind-fd") == [(str(fd), str(tmp_path))]
    assert parsed.args_of("--seccomp") == [(str(sfd),)]


def test_a_command_starting_with_a_dash_stays_after_the_separator() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["--bind", "/", "/x"], seccomp_fd=FD)
    assert _bwrap.parse(argv[1:]).command == ["--bind", "/", "/x"]
    assert _bwrap.parse(argv[1:]).args_of("--bind") == [(WORKDIR, WORKDIR)]


def test_the_fake_grammar_accepts_what_the_real_program_accepts() -> None:
    for good in (
        ["--perms", "0755", "--size", "0x400", "--tmpfs", "/x", "--", "x"],  # both, any order
        ["--size", "12345678901234", "--tmpfs", "/x", "--", "x"],  # not limited to 9 digits
        ["--perms", "700", "--dir", "/x", "--", "x"],
        ["--remount-ro", "/", "--", "x"],
        ["--unshare-user", "--disable-userns", "--", "x"],
        ["--disable-userns", "--unshare-user", "--", "x"],  # in any order
        ["--hostname", "h", "--unshare-uts", "--", "x"],  # in any order
        ["--assert-userns-disabled", "--", "x"],  # no cross-check in the source
        ["--cap-drop", "cap_net_admin", "--", "x"],
    ):
        _bwrap.parse(good)


def test_help_and_version_act_when_parsed_and_need_no_command() -> None:
    assert _bwrap.parse(["--help"]).flags() == ["--help"]
    assert _bwrap.parse(["--unshare-net", "--version", "--bogus"]).flags() == [
        "--unshare-net",
        "--version",
    ]
    with pytest.raises(_bwrap.BwrapUsage):  # what comes before is read
        _bwrap.parse(["--bogus", "--help"])


def test_the_fake_help_is_the_golden_upstream_usage_not_derived_from_its_table() -> None:
    text = _bwrap.HELP_TEXT.read_text(encoding="utf-8")
    assert text.startswith("usage: bwrap [OPTIONS...] [--] COMMAND [ARGS...]")
    for flag in sandbox.REQUIRED_HELP_FLAGS:
        assert flag in text
    assert _bwrap._help_text(set()) == text  # pyright: ignore[reportPrivateUsage]
    assert "--ro-bind-fd" not in _bwrap._help_text({"--ro-bind-fd"})  # pyright: ignore[reportPrivateUsage]
    # a flag the table knows but upstream's usage does not list would not be in the golden text
    assert "--ro-bind-fd FD DEST" in text


def test_a_relative_destination_is_refused_by_the_fake_only() -> None:
    """Stricter than real bwrap; the profile's own guarantee is ``build_argv``'s absolute paths."""
    with pytest.raises(_bwrap.BwrapUsage):
        _bwrap.parse(["--ro-bind-try", "usr", "/usr", "--", "x"])
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(5, "/opt/a")], seccomp_fd=FD)
    for flag in (
        "--bind",
        "--ro-bind-try",
        "--ro-bind-fd",
        "--symlink",
        "--tmpfs",
        "--dir",
        "--chdir",
        "--remount-ro",
    ):
        for i, a in enumerate(argv[: argv.index("--")]):
            if a == flag and flag != "--symlink":
                assert argv[i + _bwrap.FLAGS[flag]].startswith("/")


def test_the_fake_grammar_rejects_what_the_real_program_rejects() -> None:
    for bad in (
        ["--bogus", "--", "x"],
        ["--unshare-net", "--tmpfs"],
        ["--disable-userns", "--", "x"],  # without --unshare-user
        ["--size", "1", "--dir", "/x", "--", "x"],  # --size not before --tmpfs
        ["--ro-bind-try", "usr", "/usr", "--", "x"],
        ["--unshare-net"],  # no command
        ["--ro-bind-fd", "99999", "/x", "--", "x"],
        ["--unshare-uts", "--hostname"],  # a missing argument
        ["--perms", "9", "--dir", "/x", "--", "x"],  # not octal
        ["--perms", "10000", "--dir", "/x", "--", "x"],  # above 07777
        ["--perms", "755", "--perms", "700", "--dir", "/x", "--", "x"],  # twice
        ["--perms", "755", "--bind", "/a", "/b", "--", "x"],  # --bind creates no file
        ["--size", "0", "--tmpfs", "/x", "--", "x"],
        ["--size", "1", "--size", "2", "--tmpfs", "/x", "--", "x"],
        ["--size", "1", "--perms", "755", "--dir", "/x", "--", "x"],
        ["--size", "9223372036854775808", "--tmpfs", "/x", "--", "x"],  # above SSIZE_MAX
        ["--cap-drop", "NOT_A_CAP", "--", "x"],
        ["--remount-ro", "--", "x"],  # --remount-ro takes one argument
        ["--unshare-uts", "--hostname", "h", "--disable-userns", "--", "x"],
    ):
        with pytest.raises(_bwrap.BwrapUsage):
            _bwrap.parse(bad, check_fds=True)


@pytest.mark.parametrize(
    "path",
    [
        "", "wt/x", "/", "//x", "/a/../b", "/a/./b", "/a//b", "/a/b/", "/a\nb", "/a\tb", "/a\x00b",
        "/proc/1/cwd", "/sys/x", "/dev/shm/x", "/run/x", "/usr/x", "/bin", "/etc/x", "/home/sandbox",
        "/home/sandbox/x", "/var/run/x", "/lib", "/lib64", "/lib32/x", "/libx32", "/libfoo/x",
        "/home", "/root", "/tmp", "/var", "/mnt", "/media", "/opt", "/srv",
    ],
)  # fmt: skip
def test_a_hostile_throwaway_path_is_refused(path: str) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, path, ["x"], seccomp_fd=FD)


@pytest.mark.parametrize(
    "path", ["/srv/wt", "/tmp/x", "/home/u/wt", "/var/lib/wt", "/opt/a", "/library"]
)
def test_a_child_of_a_top_level_directory_is_fine_except_lib(path: str) -> None:
    if path == "/library":  # a first component starting with "lib" is refused
        with pytest.raises(ValueError):
            sandbox.check_workdir(path)
    else:
        sandbox.check_workdir(path)


@pytest.mark.parametrize("command", [[], ["a\x00b"], "make test", [1]])
def test_a_bad_command_is_refused(command: Any) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, command, seccomp_fd=FD)


@pytest.mark.parametrize(
    ("fd", "dest"), [(2, "/x"), (True, "/x"), (5, "x"), (5, "/a\nb"), (5, "/a\x00b")]
)
def test_a_bad_bind_descriptor_or_destination_is_refused(fd: Any, dest: str) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(fd, dest)], seccomp_fd=FD)


def test_bwrap_must_be_an_absolute_path() -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv("bwrap", WORKDIR, ["x"], seccomp_fd=FD)


def test_untrusted_looking_command_words_are_single_argv_items() -> None:
    word = "x; rm -rf ~ $(id) `id` ‮"
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["sh", "-c", word], seccomp_fd=FD)
    assert argv[-1] == word and argv.count(word) == 1


# -- the environment ---------------------------------------------------------------------------


def test_the_environment_is_built_from_scratch() -> None:
    host = {"PATH": "/home/u/bin", "HOME": "/home/u", "CANARY": "canary-value-1234", "GIT_DIR": "/x",
            "GH_TOKEN": "t", "SSH_AUTH_SOCK": "/tmp/agent", "ANTHROPIC_API_KEY": "k", "LANG": "de_DE"}  # fmt: skip
    env = sandbox.build_env(host)
    assert env == {
        "PATH": sandbox.SANDBOX_PATH, "LANG": "C.UTF-8", "TERM": "dumb", "HOME": "/home/sandbox",
        "GH_CONFIG_DIR": "/home/sandbox/.gh-empty", "GLAB_CONFIG_DIR": "/home/sandbox/.glab-empty",
    }  # fmt: skip
    assert "canary-value-1234" not in "".join(env.values())


def test_env_allow_copies_only_safe_names_that_exist() -> None:
    host = {"CI": "1", "JAVA_HOME": "/opt/jdk", "GIT_DIR": "/x", "git_dir": "/y", "GH_TOKEN": "t",
            "HOME": "/evil", "TERM": "xterm", "GH_CONFIG_DIR": "/evil", "LANG": "en_US.UTF-8",
            "PATH": "/opt/bin", "HUGE": "x" * 5000, "BAD": "a\x00b"}  # fmt: skip
    env = sandbox.build_env(
        host,
        ["CI", "JAVA_HOME", "GIT_DIR", "git_dir", "GH_TOKEN", "HOME", "TERM", "GH_CONFIG_DIR",
         "LANG", "PATH", "MISSING", "HUGE", "BAD", "bad name", "A=B", "", 5],  # type: ignore[list-item]
    )  # fmt: skip
    assert env["CI"] == "1" and env["JAVA_HOME"] == "/opt/jdk"
    assert (
        env["LANG"] == "en_US.UTF-8" and env["PATH"] == "/opt/bin"
    )  # the two that may be replaced
    assert env["HOME"] == "/home/sandbox" and env["TERM"] == "dumb"
    assert env["GH_CONFIG_DIR"] == "/home/sandbox/.gh-empty"
    for absent in (
        "GIT_DIR",
        "git_dir",
        "GH_TOKEN",
        "MISSING",
        "HUGE",
        "BAD",
        "bad name",
        "A=B",
        "",
    ):
        assert absent not in env


@pytest.mark.parametrize(
    "name",
    ["LD_PRELOAD", "LD_LIBRARY_PATH", "ld_audit", "GCONV_PATH", "LOCPATH", "NLSPATH", "HOSTALIASES",
     "BASH_ENV", "ENV", "BWRAP", "BWRAP_X", "TMPDIR", "XDG_RUNTIME_DIR", "tmpdir"],
)  # fmt: skip
def test_loader_shell_and_temp_directory_names_are_never_passed(name: str) -> None:
    assert name not in sandbox.build_env({name: "/x", "CI": "1"}, [name, "CI"])
    assert sandbox.build_env({name: "/x", "CI": "1"}, [name, "CI"])["CI"] == "1"


def test_an_env_value_is_limited_in_bytes_not_characters() -> None:
    fits = "x" * 4096
    two_byte = "é" * 2048  # 2048 characters, 4096 bytes
    over = "é" * 2049  # 2049 characters, 4098 bytes
    four_byte = "😀" * 1025  # 1025 characters, 4100 bytes
    escaped = "\udcff" * 4097  # undecodable bytes carried by surrogateescape: 4097 bytes
    env = sandbox.build_env(
        {"A": fits, "B": two_byte, "C": over, "D": four_byte, "E": escaped, "F": "\ud800"},
        ["A", "B", "C", "D", "E", "F"],
    )
    assert "A" in env and "B" in env
    for name in "CDEF":
        assert name not in env


# -- ro_binds by descriptor --------------------------------------------------------------------


@pytest.fixture
def host(tmp_path: Path) -> dict[str, str]:
    """A private home (the autouse fixture's HOME) as the environment the checks read."""
    return {
        k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME")
    }


def open_fds() -> set[int]:
    fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"  # macOS: /dev/fd
    return {int(n) for n in os.listdir(fd_dir)}


def test_an_ro_bind_is_opened_validated_and_bound_by_descriptor(
    tmp_path: Path, host: dict[str, str]
) -> None:
    rt = tmp_path / "runtime"
    rt.mkdir()
    before = open_fds()
    opened = sandbox.open_ro_binds([str(rt)], host)
    try:
        ((fd, dest),) = opened.binds
        assert dest == str(rt) and os.readlink(f"/proc/self/fd/{fd}") == str(rt)
    finally:
        opened.close()
    assert open_fds() == before  # closed


def test_a_directory_swapped_for_a_symlink_after_the_check_still_binds_the_original(
    tmp_path: Path, host: dict[str, str]
) -> None:
    rt = tmp_path / "runtime"
    rt.mkdir()
    secret = Path(host["HOME"]) / ".ssh"
    secret.mkdir()
    opened = sandbox.open_ro_binds([str(rt)], host)
    try:
        moved = tmp_path / "moved"
        rt.rename(moved)
        rt.symlink_to(secret)  # the swap: the path now leads to the credential directory
        ((fd, dest),) = opened.binds
        assert os.readlink(f"/proc/self/fd/{fd}") == str(moved)  # the descriptor is the original
        assert dest == str(rt)
    finally:
        opened.close()
    with pytest.raises(RoBindRefused):  # opened again, the link itself is refused
        sandbox.open_ro_binds([str(rt)], host)


def test_a_symlinked_credential_directory_is_refused_by_where_it_leads(
    tmp_path: Path, host: dict[str, str]
) -> None:
    dotfiles = tmp_path / "dotfiles" / "ssh"
    dotfiles.mkdir(parents=True)
    (Path(host["HOME"]) / ".ssh").symlink_to(dotfiles)  # a dotfile manager's layout
    canary = dotfiles / "canary-key"
    canary.write_text("canary", encoding="utf-8")
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([str(dotfiles)], host)
    with pytest.raises(RoBindRefused):  # the link is the final component: not followed
        sandbox.open_ro_binds([str(Path(host["HOME"]) / ".ssh")], host)
    with pytest.raises(RoBindRefused):  # a directory holding it
        sandbox.open_ro_binds([host["HOME"]], host)


def test_a_link_in_an_earlier_component_is_judged_by_where_it_led(
    tmp_path: Path, host: dict[str, str]
) -> None:
    ssh = Path(host["HOME"]) / ".ssh"
    ssh.mkdir()
    (tmp_path / "via").symlink_to(ssh.parent)
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([str(tmp_path / "via" / ".ssh")], host)


@pytest.mark.parametrize(
    "entry",
    [
        "/",
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/root",
        "/mnt",
        "/media",
        "relative",
        "",
        "/a\nb",
        "/nonexistent-dir-xyz",
    ],
)
def test_system_and_unusable_entries_are_refused(entry: str, host: dict[str, str]) -> None:
    before = open_fds()
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([entry], host)
    assert open_fds() == before


@pytest.mark.parametrize(
    "entry",
    [
        "/tmp",
        "/var/tmp",
        "/var",
        "/run",
        "/var/run",
        "/mnt/wsl",
        "/usr/lib/wsl",
        "/usr",
        "/usr/lib",
    ],
)
def test_locations_holding_host_sockets_or_the_wsl_store_are_refused_by_equal_contains_inside(
    entry: str, host: dict[str, str], strict_temp_roots: None
) -> None:
    before = open_fds()
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([entry], host)
    assert open_fds() == before


def test_a_child_of_tmp_and_a_symlink_to_tmp_are_refused(
    host: dict[str, str], strict_temp_roots: None, tmp_path: Path
) -> None:
    child = tmp_path / "tools"  # pytest's directory is below /tmp
    child.mkdir()
    link = tmp_path / "to-tmp"
    link.symlink_to("/tmp")
    for entry in (str(child), str(link), str(tmp_path / "to-tmp" / "." / "x")):
        with pytest.raises(RoBindRefused):
            sandbox.open_ro_binds([entry], host)
    real = os.path.realpath(tmp_path)
    if real.startswith("/tmp/"):
        with pytest.raises(RoBindRefused):
            sandbox.open_ro_binds([str(tmp_path)], host)


def test_an_entry_equal_to_containing_or_inside_the_throwaway_is_refused(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    (work / "inside").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    for entry in (str(work), str(work / "inside"), str(tmp_path)):
        before = open_fds()
        with pytest.raises(RoBindRefused):
            sandbox.open_ro_binds([str(other), entry], host, str(work))
        assert open_fds() == before
    sandbox.open_ro_binds([str(other)], host, str(work)).close()  # a sibling is fine


def test_prepare_refuses_a_bind_containing_the_throwaway(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    with pytest.raises(SandboxSkip) as info:
        with sandbox.prepare(
            cfg(ro_binds=[str(tmp_path)]), str(work), probe_fn=lambda: OK, host_env=host
        ):
            raise AssertionError("not reached")
    assert info.value.reason == "ro_bind_refused"


def test_the_home_directory_and_credential_components_are_refused(
    tmp_path: Path, host: dict[str, str]
) -> None:
    home = Path(host["HOME"])
    (home / ".cargo" / "registry").mkdir(parents=True)
    (home / "proj" / ".npmrc").mkdir(parents=True)
    for entry in (str(home), str(home.parent), str(home / ".cargo"), str(home / "proj" / ".npmrc")):
        with pytest.raises(RoBindRefused):
            sandbox.open_ro_binds([entry], host)
    ok = sandbox.open_ro_binds([str(home / ".cargo" / "registry")], host)  # narrowed: allowed
    ok.close()


def test_a_file_is_refused_and_one_bad_entry_closes_the_good_ones(
    tmp_path: Path, host: dict[str, str]
) -> None:
    good = tmp_path / "good"
    good.mkdir()
    afile = tmp_path / "file"
    afile.write_text("x", encoding="utf-8")
    before = open_fds()
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([str(good), str(afile)], host)
    assert open_fds() == before


def test_duplicates_are_bound_once_and_the_count_is_bounded(
    tmp_path: Path, host: dict[str, str]
) -> None:
    d = tmp_path / "d"
    d.mkdir()
    opened = sandbox.open_ro_binds([str(d), str(d)], host)
    assert len(opened.binds) == 1
    opened.close()
    with pytest.raises(RoBindRefused):
        sandbox.open_ro_binds([str(d)] * 65, host)


# -- the probe ---------------------------------------------------------------------------------


@pytest.fixture
def fb_on_path(fakebin: FakeBin, monkeypatch: pytest.MonkeyPatch) -> FakeBin:
    monkeypatch.setenv("PATH", str(fakebin.bin))
    return fakebin


def test_a_missing_bwrap_is_unavailable(fb_on_path: FakeBin) -> None:
    assert sandbox.probe("linux") == Probe("unavailable")


def test_a_usable_bwrap_is_ok_and_the_trial_uses_the_real_profile(fb_on_path: FakeBin) -> None:
    path = fb_on_path.install_bwrap(version="0.10.0")
    assert sandbox.probe("linux") == Probe("ok", path, "0.10.0")
    calls = [c.argv for c in fb_on_path.all_calls() if c.tool == "bwrap"]
    assert calls[0] == ["--version"] and calls[1] == ["--help"]
    wsl = os.path.isdir(sandbox.WSL_DIR)
    assert calls[2] == [*system_part(wsl), *ROOT_RO, "--seccomp", "0", "--", "true"]
    assert all(c.exit == 0 for c in fb_on_path.all_calls())


def test_user_namespaces_unavailable_is_unavailable_with_the_version(fb_on_path: FakeBin) -> None:
    path = fb_on_path.install_bwrap(usable=False)
    assert sandbox.probe("linux") == Probe("unavailable", path, "0.10.0")


def test_a_failing_trial_run_is_unavailable_with_the_version(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--version`` and ``--help`` pass and the trial exits 1 (the filter is refused, or user
    namespaces are blocked): ``unavailable``, with the path and version of what was found."""
    path = fb_on_path.install_bwrap()
    real = sandbox.gateway.run

    def trial_fails(argv: Any, **kw: Any) -> Any:
        done = real(argv, **kw)
        if len(argv) > 2:  # the trial is the only call with more than one flag
            return dataclasses.replace(done, returncode=1)
        return done

    monkeypatch.setattr(sandbox.gateway, "run", trial_fails)
    assert sandbox.probe("linux") == Probe("unavailable", path, "0.10.0")


def test_a_bwrap_without_a_needed_flag_is_unavailable(fb_on_path: FakeBin) -> None:
    fb_on_path.install_bwrap(hide_flags=["--ro-bind-fd"])
    assert sandbox.probe("linux").state == "unavailable"


@pytest.mark.parametrize("step", ["--version", "--help", "trial"])
def test_a_gateway_failure_at_any_probe_step_is_unavailable(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    fb_on_path.install_bwrap()
    real = sandbox.gateway.run

    def failing(argv: Any, **kw: Any) -> Any:
        last = argv[1] if len(argv) == 2 else "trial"
        if last == step:
            raise sandbox.gateway.GatewayError("boom")
        return real(argv, **kw)

    monkeypatch.setattr(sandbox.gateway, "run", failing)
    found = sandbox.probe("linux")
    assert found.state == "unavailable" and found.path is not None


def test_the_probe_reads_bwrap_from_the_given_host_environment(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = fb_on_path.install_bwrap()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert sandbox.probe("linux").state == "unavailable"
    assert sandbox.probe("linux", {"PATH": str(fb_on_path.bin)}).path == path


@pytest.mark.parametrize("version", ["not-a-version", "0.9", "0.10.0 extra"])
def test_an_unparsable_version_is_unavailable(fb_on_path: FakeBin, version: str) -> None:
    fb_on_path.install_bwrap(version=version)
    assert sandbox.probe("linux").state == "unavailable"


@pytest.mark.parametrize("platform", ["win32", "freebsd14"])
def test_a_platform_that_is_not_linux_is_unsupported_without_a_call(
    fb_on_path: FakeBin, platform: str
) -> None:
    fb_on_path.install_bwrap()
    assert sandbox.probe(platform) == Probe("unsupported")
    assert fb_on_path.all_calls() == []


def test_the_probe_never_uses_review_runs_environment(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch
) -> None:
    fb_on_path.install_bwrap()
    monkeypatch.setenv("CANARY_SECRET_VALUE", "canary-1234567890")
    sandbox.probe("linux")
    for call in fb_on_path.all_calls():
        if call.tool == "bwrap":
            assert "canary-1234567890" not in "".join(call.env.values())


# -- the decision ------------------------------------------------------------------------------


def bad(state: str) -> Probe:
    return Probe(state, BWRAP if state != "unsupported" else None)


@pytest.mark.parametrize(
    ("mode", "state", "result"),
    [
        ("required", "ok", ("required", True, False)),
        ("required", "unavailable", "sandbox_unavailable"),
        ("required", "unsupported", "sandbox_unsupported"),
        ("preferred", "ok", ("preferred", True, False)),
        ("preferred", "unavailable", ("preferred", False, True)),
        ("preferred", "unsupported", ("preferred", False, True)),  # not Linux: no bwrap at all
        ("off", "ok", ("off", False, False)),
        ("off", "unavailable", ("off", False, False)),
        ("off", "unsupported", ("off", False, False)),
        ("none", "ok", "sandbox_unavailable"),  # never an unsandboxed run from a guess
        ("", "ok", "sandbox_unavailable"),
    ],
)
def test_the_decision_matrix(mode: str, state: str, result: Any) -> None:
    probe = Probe(state, BWRAP if state == "ok" else None)
    if isinstance(result, str):
        with pytest.raises(SandboxSkip) as info:
            sandbox.decide(mode, lambda: probe)
        assert info.value.reason == result
    else:
        d = sandbox.decide(mode, lambda: probe)
        assert (d.mode, d.sandboxed, d.lowered) == result


def test_off_never_probes_and_a_probe_that_is_not_ok_without_a_path_is_not_usable() -> None:
    def explode() -> Probe:
        raise AssertionError("probed")

    assert sandbox.decide("off", explode).sandboxed is False
    with pytest.raises(SandboxSkip):
        sandbox.decide("required", lambda: Probe("ok", None))


def test_the_decision_matrix_with_a_missing_filter() -> None:
    for state, reason in (
        ("unsupported", "sandbox_unsupported"),
        ("unavailable", "sandbox_unavailable"),
    ):
        found = Probe(state, BWRAP, "0.10.0", filter_missing=True)
        for mode in ("required", "preferred"):
            assert sandbox.would_skip(mode, found) == reason
            with pytest.raises(SandboxSkip) as info:
                sandbox.decide(mode, lambda f=found: f)
            assert info.value.reason == reason
        assert sandbox.would_skip("off", found) is None
        assert sandbox.decide("off", lambda f=found: f).sandboxed is False


def test_would_skip_mirrors_the_decision() -> None:
    assert sandbox.would_skip("required", bad("unavailable")) == "sandbox_unavailable"
    assert sandbox.would_skip("required", bad("unsupported")) == "sandbox_unsupported"
    assert sandbox.would_skip("required", OK) is None
    assert sandbox.would_skip("preferred", bad("unavailable")) is None
    assert sandbox.would_skip("off", bad("unsupported")) is None


def test_the_audit_sandbox_values() -> None:
    assert sandbox.decide("required", lambda: OK).audit_sandbox == "required"
    assert sandbox.decide("preferred", lambda: OK).audit_sandbox == "required"
    assert (
        sandbox.decide("preferred", lambda: bad("unavailable")).audit_sandbox
        == "preferred_fallback"
    )
    assert sandbox.decide("off").audit_sandbox == "off"


# -- prepare -----------------------------------------------------------------------------------


def cfg(**kw: Any) -> dict[str, Any]:
    return {
        "command": ["make", "test"],
        "sandbox": "required",
        "env_allow": [],
        "ro_binds": [],
        **kw,
    }


def test_prepare_builds_the_plan_and_closes_descriptors(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    rt = tmp_path / "rt"
    rt.mkdir()
    before = open_fds()
    with sandbox.prepare(
        cfg(ro_binds=[str(rt)]), str(work), probe_fn=lambda: OK, host_env=host
    ) as plan:
        assert plan.argv is not None and plan.argv[0] == BWRAP
        fd, _hosts, _nss, _conf, filter_fd = plan.pass_fds
        assert ["--ro-bind-fd", str(fd), str(rt)] == plan.argv[plan.argv.index("--ro-bind-fd") :][
            :3
        ]
        assert plan.argv[plan.argv.index("--seccomp") :][:2] == ["--seccomp", str(filter_fd)]
        assert os.read(filter_fd, 65536) == seccomp.build()  # the filter is in the descriptor
        assert plan.env["HOME"] == "/home/sandbox"
        assert plan.command == ("make", "test")
    assert open_fds() == before


def test_prepare_skips_for_a_refused_bind_and_closes_everything(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    good = tmp_path / "good"
    good.mkdir()
    before = open_fds()
    with pytest.raises(SandboxSkip) as info:
        with sandbox.prepare(
            cfg(ro_binds=[str(good), "/proc"]), str(work), probe_fn=lambda: OK, host_env=host
        ):
            raise AssertionError("not reached")
    assert info.value.reason == "ro_bind_refused" and open_fds() == before


def test_prepare_refuses_a_throwaway_that_is_a_symlink_or_reserved(
    tmp_path: Path, host: dict[str, str]
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    for path in (str(link), str(tmp_path / "missing"), "/proc/self", "relative"):
        with pytest.raises(SandboxSkip) as info:
            with sandbox.prepare(cfg(), path, probe_fn=lambda: OK, host_env=host):
                raise AssertionError("not reached")
        assert info.value.reason == "throwaway_failed"


def test_prepare_with_off_or_a_lowered_sandbox_has_no_argv_and_ignores_binds(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    for mode, probe in (("off", OK), ("preferred", bad("unavailable"))):
        with sandbox.prepare(
            cfg(sandbox=mode, ro_binds=["/proc"]),
            str(work),
            probe_fn=lambda p=probe: p,
            host_env=host,
        ) as plan:
            assert plan.argv is None and plan.pass_fds == ()
            assert plan.decision.lowered is (mode == "preferred")


@pytest.mark.parametrize("command", [["a\x00b"], [""], [1], "make test", []])
@pytest.mark.parametrize("mode", ["off", "preferred", "required"])
def test_prepare_validates_the_command_whatever_the_mode(
    tmp_path: Path, host: dict[str, str], mode: str, command: Any
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    bad_probe = bad("unavailable") if mode == "preferred" else OK
    with pytest.raises(SandboxSkip) as info:
        with sandbox.prepare(
            cfg(sandbox=mode, command=command), str(work), probe_fn=lambda: bad_probe, host_env=host
        ):
            raise AssertionError("not reached")
    assert info.value.reason == "throwaway_failed"


def test_prepare_env_comes_only_from_the_given_host_environment(
    tmp_path: Path, host: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    monkeypatch.setenv("CANARY_VALUE", "canary-1234567890")
    with sandbox.prepare(cfg(), str(work), probe_fn=lambda: OK, host_env=host) as plan:
        assert "canary-1234567890" not in "".join(plan.env.values())
        assert plan.argv is not None and "canary-1234567890" not in "".join(plan.argv)


# -- the seccomp filter (issue #46, D-47) ------------------------------------------------------------


def test_build_argv_cannot_be_called_without_the_filter_descriptor() -> None:
    with pytest.raises(TypeError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"])  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("bad", [-1, 0, 1, 2, True, False, "5", None, 3.0])
def test_a_bad_filter_descriptor_is_refused(bad: Any) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=bad)


def test_the_filter_descriptor_cannot_also_be_a_bind() -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(FD, "/opt/a")], seccomp_fd=FD)


def test_the_argv_has_exactly_one_seccomp_flag_before_the_separator() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["--seccomp", "9"], seccomp_fd=FD)
    sep = argv.index("--")
    assert argv[:sep].count("--seccomp") == 1
    assert argv[sep + 1 :] == ["--seccomp", "9"]  # the command's own words stay data


def test_the_probe_requires_the_seccomp_flag(fb_on_path: FakeBin) -> None:
    fb_on_path.install_bwrap(hide_flags=["--seccomp"])
    assert sandbox.probe("linux").state == "unavailable"
    assert "--seccomp" in sandbox.REQUIRED_HELP_FLAGS


@pytest.mark.parametrize("machine", ["i686", "armv7l", "riscv64", "s390x", "ppc64le", ""])
def test_a_machine_without_a_filter_is_unsupported_and_only_the_bare_profile_is_run(
    fb_on_path: FakeBin, machine: str
) -> None:
    """bwrap is usable (the profile passes without the filter): ``filter_missing``; the only
    trial run is the one without ``--seccomp``."""
    path = fb_on_path.install_bwrap()
    assert sandbox.probe("linux", machine=machine) == Probe(
        "unsupported", path, "0.10.0", filter_missing=True
    )
    calls = [c.argv for c in fb_on_path.all_calls() if c.tool == "bwrap"]
    assert len(calls) == 3 and all("--seccomp" not in c[:-2] for c in calls[2:])
    assert calls[2][-2:] == ["--", "true"]


def test_a_machine_without_a_filter_and_without_a_usable_bwrap_is_plain_unavailable(
    fb_on_path: FakeBin,
) -> None:
    path = fb_on_path.install_bwrap(usable=False)
    assert sandbox.probe("linux", machine="riscv64") == Probe("unavailable", path, "0.10.0")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64", "arm64", "amd64"])
def test_a_machine_with_a_filter_is_probed(fb_on_path: FakeBin, machine: str) -> None:
    fb_on_path.install_bwrap()
    assert sandbox.probe("linux", machine=machine).state == "ok"


def test_the_trial_run_gets_the_filter_on_stdin_bit_for_bit(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway encodes ``stdin`` as UTF-8 with surrogateescape; bwrap reads the program from
    it to EOF (``--seccomp 0``), so the bytes must survive the round trip."""
    fb_on_path.install_bwrap()
    seen: list[tuple[list[str], str | None]] = []
    real = sandbox.gateway.run

    def spy(argv: Any, **kwargs: Any) -> Any:
        seen.append((list(argv), kwargs.get("stdin")))
        return real(argv, **kwargs)

    monkeypatch.setattr(sandbox.gateway, "run", spy)
    assert sandbox.probe("linux", machine="x86_64").state == "ok"
    argv, stdin = seen[-1]
    assert argv[argv.index("--seccomp") :][:2] == ["--seccomp", "0"]
    assert stdin is not None
    assert stdin.encode("utf-8", "surrogateescape") == seccomp.build("x86_64")
    program = seccomp.build("x86_64")
    assert b"\0" in program and any(b >= 0x80 for b in program)  # the awkward bytes are there


@pytest.fixture
def unsandboxed_spy(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every gateway call that is not bubblewrap itself (an unsandboxed command would be one)."""
    others: list[list[str]] = []
    real_run, real_start = sandbox.gateway.run, sandbox.gateway.start_command

    def run(argv: Any, **kw: Any) -> Any:
        if os.path.basename(argv[0]) != "bwrap":
            others.append(list(argv))
        return real_run(argv, **kw)

    def start(argv: Any, *a: Any, **kw: Any) -> Any:
        others.append(list(argv))
        return real_start(argv, *a, **kw)

    monkeypatch.setattr(sandbox.gateway, "run", run)
    monkeypatch.setattr(sandbox.gateway, "start_command", start)
    return others


def _filter_failure(case: str, fb: FakeBin, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The probe of a host where bwrap works but the filter cannot be made or loaded."""
    fb.install_bwrap()
    if case == "no_bwrap":
        return lambda: sandbox.probe("linux")
    if case == "unsupported_arch":
        return lambda: sandbox.probe("linux", machine="riscv64")
    if case == "build_failure":

        def boom(machine: str | None = None) -> bytes:
            raise RuntimeError("cannot build")

        monkeypatch.setattr(seccomp, "build", boom)
        return lambda: sandbox.probe("linux")
    real = sandbox.gateway.run

    def load_fails(argv: Any, **kw: Any) -> Any:  # only the trial with the filter fails
        done = real(argv, **kw)
        return dataclasses.replace(done, returncode=1) if kw.get("stdin") else done

    monkeypatch.setattr(sandbox.gateway, "run", load_fails)
    return lambda: sandbox.probe("linux")


@pytest.mark.parametrize("mode", ["preferred", "required"])
@pytest.mark.parametrize(
    ("case", "state", "reason"),
    [
        ("unsupported_arch", "unsupported", "sandbox_unsupported"),
        ("build_failure", "unavailable", "sandbox_unavailable"),
        ("load_failure", "unavailable", "sandbox_unavailable"),
    ],
)
def test_a_missing_filter_skips_in_both_modes_and_never_runs_unsandboxed(
    fb_on_path: FakeBin,
    monkeypatch: pytest.MonkeyPatch,
    unsandboxed_spy: list[list[str]],
    mode: str,
    case: str,
    state: str,
    reason: str,
    tmp_path: Path,
    host: dict[str, str],
) -> None:
    probe_fn = _filter_failure(case, fb_on_path, monkeypatch)
    found = probe_fn()
    assert found.state == state and found.filter_missing and found.path is not None
    assert sandbox.would_skip(mode, found) == reason
    with pytest.raises(SandboxSkip) as info:
        sandbox.decide(mode, probe_fn)
    assert (info.value.reason, info.value.filter_missing) == (reason, True)
    work = tmp_path / "wt"
    work.mkdir()
    with pytest.raises(SandboxSkip) as info:
        with sandbox.prepare(cfg(sandbox=mode), str(work), probe_fn=probe_fn, host_env=host):
            raise AssertionError("no plan, sandboxed or not, may exist without the filter")
    assert info.value.reason == reason
    assert unsandboxed_spy == []


@pytest.mark.parametrize("mode", ["preferred", "required"])
def test_without_a_usable_bwrap_preferred_lowers_and_required_skips(
    fb_on_path: FakeBin, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    probe_fn = _filter_failure("no_bwrap", fb_on_path, monkeypatch)
    os.unlink(fb_on_path.bin / "bwrap")
    found = probe_fn()
    assert found == Probe("unavailable") and not found.filter_missing
    if mode == "preferred":
        assert sandbox.would_skip(mode, found) is None
        lowered = sandbox.decide(mode, probe_fn)
        assert lowered.sandboxed is False and lowered.lowered is True
    else:
        with pytest.raises(SandboxSkip) as info:
            sandbox.decide(mode, probe_fn)
        assert (info.value.reason, info.value.filter_missing) == ("sandbox_unavailable", False)


def test_a_filter_that_loads_costs_one_trial_run(fb_on_path: FakeBin) -> None:
    fb_on_path.install_bwrap()
    assert sandbox.probe("linux", machine="x86_64").state == "ok"
    assert len([c for c in fb_on_path.all_calls() if c.tool == "bwrap"]) == 3


@pytest.mark.parametrize("mode", ["preferred", "required"])
def test_prepare_runs_nothing_when_the_filter_cannot_be_made(
    tmp_path: Path, host: dict[str, str], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    for failure, reason in (  # no ro_binds: nothing here needs O_PATH, so it runs off Linux too
        (seccomp.UnsupportedArch("x"), "sandbox_unsupported"),
        (OSError(24, "Too many open files"), "sandbox_unavailable"),
    ):

        def broken(machine: str | None = None, failure: Exception = failure) -> int:
            raise failure

        monkeypatch.setattr(seccomp, "open_fd", broken)
        before = open_fds()
        with pytest.raises(SandboxSkip) as info:
            with sandbox.prepare(cfg(sandbox=mode), str(work), probe_fn=lambda: OK, host_env=host):
                raise AssertionError("a plan without the filter must never exist")
        assert info.value.reason == reason
        assert info.value.filter_missing is True
        assert open_fds() == before  # nothing was left open


def test_prepare_never_yields_an_argv_without_the_filter(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    with sandbox.prepare(cfg(), str(work), probe_fn=lambda: OK, host_env=host) as plan:
        assert plan.argv is not None
        assert plan.argv.count("--seccomp") == 1
        assert int(plan.argv[plan.argv.index("--seccomp") + 1]) in plan.pass_fds


# -- the synthetic /etc/hosts and /etc/nsswitch.conf (issue #166, D-54) --------------------------

HOSTS_TEXT = "127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n"
NSSWITCH_TEXT = "passwd: files\ngroup: files\nhosts: files\n"
HOST_CONF_TEXT = "multi on\n"
ETC_FDS = [(8, "/etc/hosts"), (9, "/etc/nsswitch.conf"), (10, "/etc/host.conf")]


def read_all(fd: int) -> str:
    """Everything up to EOF (the write end is closed); a pipe, so it can be read once."""
    return os.read(fd, 65536).decode()


def test_the_synthetic_files_have_exactly_the_documented_content() -> None:
    assert sandbox.HOSTS_TEXT == HOSTS_TEXT
    assert sandbox.NSSWITCH_TEXT == NSSWITCH_TEXT
    assert sandbox.HOST_CONF_TEXT == HOST_CONF_TEXT
    opened = sandbox.open_synthetic_etc()
    try:
        assert [dest for _, dest in opened.binds] == [
            "/etc/hosts",
            "/etc/nsswitch.conf",
            "/etc/host.conf",
        ]
        assert [read_all(fd) for fd, _ in opened.binds] == [HOSTS_TEXT, NSSWITCH_TEXT, HOST_CONF_TEXT]  # fmt: skip
    finally:
        opened.close()


def test_the_synthetic_files_are_pipes_not_host_files() -> None:
    opened = sandbox.open_synthetic_etc()
    try:
        for fd, _ in opened.binds:
            assert os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:")  # no path anywhere
            assert fd >= 3
            assert os.get_inheritable(fd) is False  # only the child's pass_fds makes it visible
    finally:
        opened.close()


def test_the_synthetic_hosts_names_no_host_address_or_name() -> None:
    host = os.uname().nodename
    for line in sandbox.HOSTS_TEXT.splitlines():
        assert line.split()[0] in ("127.0.0.1", "::1")
    assert host == "localhost" or host not in sandbox.HOSTS_TEXT + sandbox.NSSWITCH_TEXT


def test_the_synthetic_files_are_closed_on_close() -> None:
    before = open_fds()
    opened = sandbox.open_synthetic_etc()
    assert open_fds() != before
    opened.close()
    assert open_fds() == before


def test_the_argv_binds_the_synthetic_files_read_only_by_descriptor() -> None:
    argv = sandbox.build_argv(
        BWRAP, WORKDIR, ["make"], [(7, "/opt/rt")], seccomp_fd=FD,
        etc_fds=ETC_FDS,
    )  # fmt: skip
    assert argv == [
        BWRAP, *system_part(),
        "--perms", "0444", "--ro-bind-data", "8", "/etc/hosts",
        "--perms", "0444", "--ro-bind-data", "9", "/etc/nsswitch.conf",
        "--perms", "0444", "--ro-bind-data", "10", "/etc/host.conf",
        "--ro-bind-fd", "7", "/opt/rt",
        "--bind", WORKDIR, WORKDIR, *ROOT_RO, "--chdir", WORKDIR,
        "--seccomp", str(FD), "--", "make",
    ]  # fmt: skip


def test_no_host_etc_file_for_names_is_ever_bound() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD, etc_fds=ETC_FDS)
    for name in ("hosts", "nsswitch.conf", "resolv.conf", "host.conf", "gai.conf", "hostname"):
        path = f"/etc/{name}"
        for flag in ("--ro-bind", "--ro-bind-try", "--bind", "--ro-bind-fd", "--symlink"):
            assert all(
                not (a == flag and path in argv[i + 1 : i + 3]) for i, a in enumerate(argv)
            ), (flag, path)
        assert "/etc/resolv.conf" not in argv


@pytest.mark.parametrize("bad", [-1, 0, 2, True, "8", None, 3.0])
def test_a_bad_synthetic_descriptor_is_refused(bad: Any) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD, etc_fds=[(bad, "/etc/hosts")])


@pytest.mark.parametrize("dest", ["etc/hosts", "/etc/ho\nsts", "", "/etc/\x00"])
def test_a_bad_synthetic_destination_is_refused(dest: str) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD, etc_fds=[(8, dest)])


def test_the_synthetic_descriptor_cannot_also_be_the_filter_or_a_bind() -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD, etc_fds=[(FD, "/etc/hosts")])
    with pytest.raises(ValueError):
        sandbox.build_argv(
            BWRAP, WORKDIR, ["x"], [(8, "/opt/a")], seccomp_fd=FD, etc_fds=[(8, "/etc/hosts")]
        )


def test_prepare_passes_the_synthetic_files_to_the_child_and_closes_them(
    tmp_path: Path, host: dict[str, str]
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    before = open_fds()
    with sandbox.prepare(cfg(), str(work), probe_fn=lambda: OK, host_env=host) as plan:
        assert plan.argv is not None
        hosts_fd, nss_fd, conf_fd, filter_fd = plan.pass_fds
        i = plan.argv.index("--ro-bind-data")
        assert plan.argv[i - 2 : i + 3] == [
            "--perms",
            "0444",
            "--ro-bind-data",
            str(hosts_fd),
            "/etc/hosts",
        ]
        assert plan.argv[i + 3 : i + 8] == ["--perms", "0444", "--ro-bind-data", str(nss_fd), "/etc/nsswitch.conf"]  # fmt: skip
        assert plan.argv[i + 8 : i + 13] == ["--perms", "0444", "--ro-bind-data", str(conf_fd), "/etc/host.conf"]  # fmt: skip
        assert read_all(hosts_fd) == HOSTS_TEXT and read_all(nss_fd) == NSSWITCH_TEXT
        assert read_all(conf_fd) == HOST_CONF_TEXT
        assert plan.argv.count("--ro-bind-data") == 3
    assert open_fds() == before


def test_every_synthetic_bind_is_preceded_by_perms_0444() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], seccomp_fd=FD, etc_fds=ETC_FDS)
    idx = [i for i, a in enumerate(argv) if a == "--ro-bind-data"]
    assert len(idx) == 3
    for i in idx:
        assert argv[i - 2 : i] == ["--perms", "0444"], argv[i - 2 : i + 3]
    assert argv.count("--perms") == 3


# -- a failure while opening the synthetic files is throwaway_failed (review round 1) ------------


def _fail_pipe_on(monkeypatch: pytest.MonkeyPatch, call: int) -> None:
    real = os.pipe
    count = {"n": 0}

    def pipe() -> tuple[int, int]:
        count["n"] += 1
        if count["n"] == call:
            raise OSError(errno.EMFILE, "too many open files")
        return real()

    monkeypatch.setattr(sandbox.os, "pipe", pipe)


def _fail_write_once(monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.write
    count = {"n": 0}

    def write(fd: int, data: Any) -> int:
        count["n"] += 1
        if count["n"] == 1:
            raise OSError(errno.EIO, "input/output error")
        return real(fd, data)

    monkeypatch.setattr(sandbox.os, "write", write)


@pytest.mark.parametrize("mode", ["pipe1", "pipe2", "write1"])
@pytest.mark.parametrize("setting", ["required", "preferred"])
def test_a_failure_opening_the_synthetic_files_is_throwaway_failed_and_leaks_nothing(
    tmp_path: Path,
    host: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    setting: str,
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    before = open_fds()
    if mode == "pipe1":
        _fail_pipe_on(monkeypatch, 1)
    elif mode == "pipe2":
        _fail_pipe_on(monkeypatch, 2)
    else:
        _fail_write_once(monkeypatch)
    with pytest.raises(sandbox.SandboxSkip) as err:
        with sandbox.prepare(cfg(sandbox=setting), str(work), probe_fn=lambda: OK, host_env=host):
            raise AssertionError("no plan may be yielded")
    assert err.value.reason == "throwaway_failed"
    assert open_fds() == before
