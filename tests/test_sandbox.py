"""The code-run sandbox (issue #33): argv golden, hostile inputs, the from-scratch environment,
``ro_binds`` by descriptor, the probe against the fake bwrap, and the decision matrix.

The fake ``bwrap`` is unverified against the real binary (see ``tests/fakebin/_bwrap.py``); what
these tests prove is that the argv is well formed by that grammar and says what the interface says.
"""

# ruff: noqa: E501

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from review_run import sandbox
from review_run.sandbox import Probe, RoBindRefused, SandboxSkip
from tests.fakebin import _bwrap
from tests.fakes import FakeBin

WORKDIR = "/srv/wt/wt-aaaaaaaa"
BWRAP = "/usr/bin/bwrap"
OK = Probe("ok", BWRAP, "0.9.0")


def system_part(wsl: bool = False) -> list[str]:
    out = [
        "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-net", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--proc", "/proc", "--dev", "/dev",
    ]  # fmt: skip
    for p in (
        "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/share", "/usr/include",
        "/usr/local", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl",
        "/etc/ca-certificates", "/etc/alternatives", "/etc/passwd", "/etc/group",
    ):  # fmt: skip
        out += ["--ro-bind-try", p, p]
    if wsl:
        out += ["--tmpfs", "/usr/lib/wsl"]
    out += ["--size", "67108864", "--tmpfs", "/home/sandbox"]
    out += ["--size", "67108864", "--tmpfs", "/tmp"]
    out += ["--dir", "/home/sandbox/.gh-empty", "--dir", "/home/sandbox/.glab-empty"]
    return out


# -- the argument list -------------------------------------------------------------------------


def test_the_argv_is_exactly_the_documented_profile() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["make", "test"], [(7, "/opt/rt")])
    assert argv == [
        BWRAP, *system_part(), "--ro-bind-fd", "7", "/opt/rt",
        "--bind", WORKDIR, WORKDIR, "--chdir", WORKDIR, "--", "make", "test",
    ]  # fmt: skip


def test_the_wsl_driver_store_is_hidden_only_when_asked() -> None:
    plain = sandbox.build_argv(BWRAP, WORKDIR, ["x"])
    wsl = sandbox.build_argv(BWRAP, WORKDIR, ["x"], wsl_dir=True)
    assert "/usr/lib/wsl" not in plain
    i = wsl.index("/usr/lib/wsl")
    assert wsl[i - 1] == "--tmpfs" and wsl.index("/etc/group") < i  # after the /usr/lib bind


def test_the_profile_never_shares_the_network_or_the_host() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(5, "/opt/a")])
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
    assert "/usr" not in argv and "/" not in argv and "/home" not in argv  # never all of /usr
    ro = {argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind-try"}
    assert ro.isdisjoint({"/run", "/var", "/mnt", "/sys", "/root", "/etc", "/home"})


def test_the_argv_is_accepted_by_the_fake_grammar_with_open_descriptors(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_PATH | os.O_DIRECTORY)
    try:
        argv = sandbox.build_argv(BWRAP, WORKDIR, ["make", "-j2"], [(fd, str(tmp_path))])
        parsed = _bwrap.parse(argv[1:], check_fds=True)
    finally:
        os.close(fd)
    assert parsed.command == ["make", "-j2"]
    assert parsed.args_of("--ro-bind-fd") == [(str(fd), str(tmp_path))]


def test_a_command_starting_with_a_dash_stays_after_the_separator() -> None:
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["--bind", "/", "/x"])
    assert _bwrap.parse(argv[1:]).command == ["--bind", "/", "/x"]
    assert _bwrap.parse(argv[1:]).args_of("--bind") == [(WORKDIR, WORKDIR)]


def test_the_fake_grammar_rejects_what_the_real_program_rejects() -> None:
    for bad in (
        ["--bogus", "--", "x"],
        ["--unshare-net", "--tmpfs"],
        ["--disable-userns", "--", "x"],  # without --unshare-user
        ["--size", "1", "--dir", "/x", "--", "x"],  # --size not before --tmpfs
        ["--ro-bind-try", "usr", "/usr", "--", "x"],
        ["--unshare-net"],  # no command
        ["--ro-bind-fd", "99999", "/x", "--", "x"],
    ):
        with pytest.raises(_bwrap.BwrapUsage):
            _bwrap.parse(bad, check_fds=True)


@pytest.mark.parametrize(
    "path",
    [
        "", "wt/x", "/", "//x", "/a/../b", "/a/./b", "/a//b", "/a/b/", "/a\nb", "/a\tb", "/a\x00b",
        "/proc/1/cwd", "/sys/x", "/dev/shm/x", "/run/x", "/usr/x", "/bin", "/etc/x", "/home/sandbox",
        "/home/sandbox/x",
    ],
)  # fmt: skip
def test_a_hostile_throwaway_path_is_refused(path: str) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, path, ["x"])


@pytest.mark.parametrize("command", [[], ["a\x00b"], "make test", [1]])
def test_a_bad_command_is_refused(command: Any) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, command)


@pytest.mark.parametrize(
    ("fd", "dest"), [(2, "/x"), (True, "/x"), (5, "x"), (5, "/a\nb"), (5, "/a\x00b")]
)
def test_a_bad_bind_descriptor_or_destination_is_refused(fd: Any, dest: str) -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv(BWRAP, WORKDIR, ["x"], [(fd, dest)])


def test_bwrap_must_be_an_absolute_path() -> None:
    with pytest.raises(ValueError):
        sandbox.build_argv("bwrap", WORKDIR, ["x"])


def test_untrusted_looking_command_words_are_single_argv_items() -> None:
    word = "x; rm -rf ~ $(id) `id` ‮"
    argv = sandbox.build_argv(BWRAP, WORKDIR, ["sh", "-c", word])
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


# -- ro_binds by descriptor --------------------------------------------------------------------


@pytest.fixture
def host(tmp_path: Path) -> dict[str, str]:
    """A private home (the autouse fixture's HOME) as the environment the checks read."""
    return {
        k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME")
    }


def open_fds() -> set[int]:
    return {int(n) for n in os.listdir("/proc/self/fd")}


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
    path = fb_on_path.install_bwrap(version="0.9.0")
    assert sandbox.probe("linux") == Probe("ok", path, "0.9.0")
    calls = [c.argv for c in fb_on_path.all_calls() if c.tool == "bwrap"]
    assert calls[0] == ["--version"] and calls[1] == ["--help"]
    assert calls[2][: len(system_part()[:10])] == system_part()[:10]
    assert calls[2][-2:] == ["--", "true"]
    assert all(c.exit == 0 for c in fb_on_path.all_calls())


def test_user_namespaces_unavailable_is_unavailable_with_the_version(fb_on_path: FakeBin) -> None:
    path = fb_on_path.install_bwrap(usable=False)
    assert sandbox.probe("linux") == Probe("unavailable", path, "0.9.0")


def test_a_bwrap_without_a_needed_flag_is_unavailable(fb_on_path: FakeBin) -> None:
    fb_on_path.install_bwrap(hide_flags=["--ro-bind-fd"])
    assert sandbox.probe("linux").state == "unavailable"


@pytest.mark.parametrize("version", ["not-a-version", "0.9", "0.9.0 extra"])
def test_an_unparsable_version_is_unavailable(fb_on_path: FakeBin, version: str) -> None:
    fb_on_path.install_bwrap(version=version)
    assert sandbox.probe("linux").state == "unavailable"


@pytest.mark.parametrize("platform", ["darwin", "win32", "freebsd14"])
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
        ("preferred", "unsupported", ("preferred", False, True)),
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
        (fd,) = plan.pass_fds
        assert ["--ro-bind-fd", str(fd), str(rt)] == plan.argv[plan.argv.index("--ro-bind-fd") :][
            :3
        ]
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


def test_prepare_env_comes_only_from_the_given_host_environment(
    tmp_path: Path, host: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    monkeypatch.setenv("CANARY_VALUE", "canary-1234567890")
    with sandbox.prepare(cfg(), str(work), probe_fn=lambda: OK, host_env=host) as plan:
        assert "canary-1234567890" not in "".join(plan.env.values())
        assert plan.argv is not None and "canary-1234567890" not in "".join(plan.argv)
