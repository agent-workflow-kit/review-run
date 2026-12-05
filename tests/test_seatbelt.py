"""The macOS Seatbelt profile (issue #48, D-52), on any host: profile text, parameters, hostile
paths, argv, the probe against a fake gateway, the decision and the plan.

What these tests prove is that the profile is the one the interface describes and that nothing a
user or a repository controls becomes profile text. Whether the macOS kernel enforces it was
observed only on a GitHub-hosted macOS runner: ``tests/live/test_seatbelt.py`` (marker
``live_seatbelt``), results in ``docs/live-tests.md``.
"""

# ruff: noqa: E501

from __future__ import annotations

import dataclasses
import os
import re
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from review_run import codeexec, gateway, sandbox, seatbelt
from review_run.coderun import RunContext
from review_run.prompt import CodeRunInput
from review_run.sandbox import Probe, RoBindRefused, SandboxSkip
from review_run.seatbelt import SeatbeltRefused

GOLDEN = Path(__file__).parent / "golden" / "seatbelt-profile.sb"
WORK = "/Users/dev/wt/wt-aaaaaaaa"
SBX = "/usr/bin/sandbox-exec"


# -- the profile --------------------------------------------------------------------------------


def test_the_profile_is_the_golden_text() -> None:
    text = seatbelt.build_profile(ro_count=1, parent_count=2, toolchain=True)
    assert text == GOLDEN.read_text(encoding="utf-8")


def test_the_profile_starts_default_deny_and_never_allows_the_network_or_a_default() -> None:
    for args in ((0, 0, False), (3, 5, True)):
        text = seatbelt.build_profile(*args)
        assert text.startswith("(version 1)\n(deny default)\n")
        assert "(allow default)" not in text
        for word in ("network", "iokit", "task-", "ptrace", "user-preference"):
            assert word not in re.sub(r";;.*", "", text), word
        assert "(allow sysctl-read)" in text and "kern.proc" in text
        assert "(allow signal (target same-sandbox))" in text
        # the only write is the throwaway (and the null devices)
        writes = [ln for ln in text.splitlines() if "file-write" in ln]
        assert writes == [
            '(allow file-write* (subpath (param "WORKDIR")))',
            '(allow file-write-data (literal "/dev/null") (literal "/dev/dtracehelper"))',
        ]


def test_process_info_of_other_processes_and_procargs_are_denied_after_every_allow() -> None:
    lines = seatbelt.build_profile(1, 2, True).splitlines()
    rules = [ln for ln in lines if ln.startswith("(")]
    # process-info is never allowed, only denied, and only for other processes
    assert [ln for ln in rules if "process-info" in ln] == ["(deny process-info* (target others))"]
    sysctl_deny = next(ln for ln in rules if ln.startswith("(deny sysctl-read"))
    for prefix in ("kern.proc", "kern.procargs", "kern.nisdomainname"):
        assert f'(sysctl-name-prefix "{prefix}")' in sysctl_deny
    # a later rule wins in SBPL: both denies come after the broad sysctl allow and every other allow
    last_allow = max(i for i, ln in enumerate(rules) if ln.startswith("(allow"))
    assert rules.index("(deny process-info* (target others))") > last_allow
    assert rules.index(sysctl_deny) > rules.index("(allow sysctl-read)")


@pytest.mark.parametrize("home_part", ["/Users", "/Library/Keychains", "~", ".ssh", ".aws"])
def test_no_home_or_credential_location_is_named_in_the_profile(home_part: str) -> None:
    assert home_part + "/" not in seatbelt.build_profile(2, 4, True)
    assert f'"{home_part}"' not in seatbelt.build_profile(2, 4, True)


def test_the_profile_text_holds_only_fixed_strings_and_parameter_names() -> None:
    text = seatbelt.build_profile(3, 4, True)
    names = set(re.findall(r'\(param "([A-Za-z0-9]+)"\)', text))
    assert names == {
        "WORKDIR",
        "TOOLCHAIN",
        "RO0",
        "RO1",
        "RO2",
        "PARENT0",
        "PARENT1",
        "PARENT2",
        "PARENT3",
    }
    # every quoted string is a fixed path, a service name, a sysctl prefix or a parameter name
    for quoted in re.findall(r'"([^"]*)"', text):
        assert quoted in names or quoted.startswith(("/", "com.apple.", "apple.shm.", "kern.")), (
            quoted
        )


def test_the_parameters_match_the_names_the_profile_uses() -> None:
    ro = ["/opt/homebrew", "/Users/dev/.tools"]
    tool = "/Applications/Xcode.app/Contents/Developer"
    params = seatbelt.build_params(WORK, ro, tool)
    profile = seatbelt.build_profile(len(ro), len(seatbelt.parent_dirs(WORK, ro, tool)), True)
    used = set(re.findall(r'\(param "([A-Za-z0-9]+)"\)', profile))
    assert {k for k, _ in params} == used
    assert dict(params)["WORKDIR"] == WORK and dict(params)["RO1"] == "/Users/dev/.tools"


def test_parents_are_every_ancestor_once_and_never_root() -> None:
    assert seatbelt.parents(["/a/b/c", "/a/d"]) == ["/a", "/a/b"]
    assert seatbelt.parents(["/a"]) == []


def test_too_many_paths_are_refused() -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_profile(65, 0)
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_profile(0, seatbelt.MAX_PARENTS + 1)


# -- hostile paths ------------------------------------------------------------------------------

HOSTILE = [
    'a"b', "a\\b", "a\nb", "a\x00b", "a\rb", "a\x1bb", "relative/path", "", "/", "//x", "/a//b",
    "/a/../b", "/a/./b", "/a/", '/x") (allow default) (deny file-read* (literal "/y',
    "/x\n(allow network*)", 5, None, b"/x",
]  # fmt: skip


@pytest.mark.parametrize("path", HOSTILE)
def test_check_path_refuses_hostile_paths(path: Any) -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.check_path(path)


@pytest.mark.parametrize(
    "path",
    ["/Users", "/Users/dev", "/Users/Shared", "/System/Library", "/usr/local/x", "/etc/x",
     "/private/etc/x", "/Library/Keychains", "/Applications/Foo.app", "/var", "/tmp", "/dev/x",
     "/Volumes", "/private", "/private/var", "/opt/x", "/cores/x"],
)  # fmt: skip
def test_the_throwaway_is_never_a_reserved_location(path: str) -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.check_workdir(path)


@pytest.mark.parametrize(
    "path", ["/Users/dev/wt/wt-1", "/private/var/folders/ab/cd/T/wt", "/Volumes/Work/wt-1"]
)
def test_a_throwaway_below_a_home_or_in_the_user_temp_area_is_fine(path: str) -> None:
    assert seatbelt.check_workdir(path) == path


@pytest.mark.parametrize("bad", ['/x"y', "/x\\y", "/x\ny"])
def test_hostile_paths_never_reach_the_argv(bad: str) -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_argv(SBX, WORK, ["make"], [bad])
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_argv(SBX, "/Users/dev" + bad, ["make"])
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_argv(SBX, WORK, ["make"], toolchain=bad)


# -- the argument list --------------------------------------------------------------------------


def test_the_argv_is_parameters_then_the_profile_then_the_command() -> None:
    ro = ["/opt/homebrew"]
    argv = seatbelt.build_argv(SBX, WORK, ["make", "test", "-j2"], ro)
    parents = seatbelt.parent_dirs(WORK, ro)
    params = [("WORKDIR", WORK), ("RO0", "/opt/homebrew")] + [
        (f"PARENT{i}", p) for i, p in enumerate(parents)
    ]
    expected = [SBX]
    for k, v in params:
        expected += ["-D", f"{k}={v}"]
    expected += ["-p", seatbelt.build_profile(1, len(parents), False), "make", "test", "-j2"]
    assert argv == expected


def test_the_toolchain_is_a_parameter_too() -> None:
    tool = "/Applications/Xcode.app/Contents/Developer"
    argv = seatbelt.build_argv(SBX, WORK, ["cc"], toolchain=tool)
    assert f"TOOLCHAIN={tool}" in argv
    assert '(subpath (param "TOOLCHAIN"))' in argv[argv.index("-p") + 1]


@pytest.mark.parametrize(
    "command", [[], [""], ["-p", "(allow default)"], ["-f", "x"], ["a\0b"], "make", [1], None]
)
def test_the_command_is_a_plain_argv_that_cannot_be_read_as_an_option(command: Any) -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_argv(SBX, WORK, command)


def test_a_later_word_that_looks_like_an_option_is_just_an_argument() -> None:
    argv = seatbelt.build_argv(SBX, WORK, ["make", "-p", "-f"])
    assert argv[-3:] == ["make", "-p", "-f"]


def test_sandbox_exec_must_be_absolute() -> None:
    with pytest.raises(SeatbeltRefused):
        seatbelt.build_argv("sandbox-exec", WORK, ["make"])


# -- the toolchain ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/Applications/Xcode_16.app/Contents/Developer", "/Applications/Xcode_16.app"),
        ("/Applications/Tools/Dev", "/Applications/Tools/Dev"),
        ("/Library/Developer/CommandLineTools", None),
        ("/Library/Developer/CommandLineTools/usr", None),
        ("/Library/Developer/Other", "/Library/Developer/Other"),
        ("/Users/dev/xcode", None),
        ("/Applications/X\"y", None),
        ("relative", None),
        ("", None),
    ],
)  # fmt: skip
def test_the_toolchain_directory_is_taken_only_from_the_system_locations(
    target: str, expected: str | None
) -> None:
    assert seatbelt.toolchain_dir(lambda _p: target) == expected


def test_a_missing_selection_is_no_toolchain() -> None:
    def missing(_p: str) -> str:
        raise FileNotFoundError

    assert seatbelt.toolchain_dir(missing) is None


# -- the probe ----------------------------------------------------------------------------------


class Calls:
    """A stand-in for ``gateway.run`` that records the calls and answers from a script."""

    def __init__(self, *answers: int | Exception, canary_leak: bool = False) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.canary_leak = canary_leak

    def __call__(self, argv: list[str], **kw: Any) -> gateway.CompletedRun:
        self.calls.append((list(argv), kw))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        out = "canary\n" if self.canary_leak and len(self.calls) == 2 else ""
        return gateway.CompletedRun(argv=tuple(argv), returncode=answer, stdout=out, stderr="")


def exists(path: str) -> bool:
    return path == SBX


def test_a_working_sandbox_exec_that_denies_the_canary_is_ok() -> None:
    run = Calls(0, 1)
    assert seatbelt.probe(run, exists) == ("ok", SBX)
    first, second = (c[0] for c in run.calls)
    assert first[0] == SBX and first[-1] == "/usr/bin/true"
    assert second[-2] == "/bin/cat" and os.path.basename(second[-1]) == "canary"
    assert first[: first.index("-p")] == second[: second.index("-p")]
    for _argv, kw in run.calls:
        assert kw["env"] == {"PATH": seatbelt.SANDBOX_PATH, "LANG": "C"}


def test_no_sandbox_exec_is_unsupported_and_nothing_is_run() -> None:
    run = Calls()
    assert seatbelt.probe(run, lambda _p: False) == ("unsupported", None)
    assert run.calls == []


@pytest.mark.parametrize(
    "answers",
    [
        (71,),
        (0, 0),
        (gateway.GatewayError("x"),),
        (0, gateway.GatewayError("x")),
        (0, ValueError()),
    ],
)
def test_a_failed_trial_or_an_unenforced_profile_is_unavailable(answers: tuple[Any, ...]) -> None:
    assert seatbelt.probe(Calls(*answers), exists) == ("unavailable", SBX)


def test_a_canary_that_shows_up_in_the_output_is_unavailable_even_when_the_exit_is_non_zero() -> (
    None
):
    assert seatbelt.probe(Calls(0, 1, canary_leak=True), exists) == ("unavailable", SBX)


def test_the_probe_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    seatbelt.probe(Calls(0, 1), exists)
    assert list(scratch.iterdir()) == []


def test_probe_on_darwin_goes_to_seatbelt_and_elsewhere_to_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seatbelt, "probe", lambda **_kw: ("ok", SBX))
    assert sandbox.probe("darwin") == Probe("ok", SBX, mechanism="seatbelt")
    monkeypatch.setattr(seatbelt, "probe", lambda **_kw: ("unsupported", None))
    assert sandbox.probe("darwin") == Probe("unsupported", None, mechanism="seatbelt")
    assert sandbox.probe("win32") == Probe("unsupported")


# -- the decision -------------------------------------------------------------------------------

OK = Probe("ok", SBX, mechanism="seatbelt")


def test_preferred_runs_under_seatbelt_when_the_probe_is_ok() -> None:
    decision = sandbox.decide("preferred", lambda: OK)
    assert (decision.sandboxed, decision.mechanism, decision.bwrap) == (True, "seatbelt", SBX)
    assert (decision.lowered, decision.audit_sandbox) == (False, "required")


def test_required_never_runs_under_seatbelt_even_when_the_probe_is_ok() -> None:
    with pytest.raises(SandboxSkip) as skip:
        sandbox.decide("required", lambda: OK)
    assert skip.value.reason == "sandbox_unsupported" and not skip.value.filter_missing
    assert sandbox.would_skip("required", OK) == "sandbox_unsupported"
    assert sandbox.would_skip("preferred", OK) is None


def test_required_on_macos_skips_without_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "darwin"}))
    probed: list[str] = []

    def probe() -> Probe:
        probed.append("probe")
        return OK

    with pytest.raises(SandboxSkip) as skip:
        sandbox.decide("required", probe)
    assert skip.value.reason == "sandbox_unsupported" and probed == []
    assert sandbox.decide("preferred", probe).mechanism == "seatbelt" and probed == ["probe"]
    assert sandbox.decide("off", probe).sandboxed is False


@pytest.mark.parametrize("state", ["unsupported", "unavailable"])
def test_required_skips_when_the_probe_fails_and_preferred_lowers(state: str) -> None:
    found = Probe(state, SBX if state == "unavailable" else None, mechanism="seatbelt")
    with pytest.raises(SandboxSkip) as skip:
        sandbox.decide("required", lambda: found)
    assert skip.value.reason == "sandbox_unsupported" and not skip.value.filter_missing
    assert sandbox.would_skip("required", found) == "sandbox_unsupported"
    assert sandbox.would_skip("preferred", found) is None
    lowered = sandbox.decide("preferred", lambda: found)
    assert (lowered.sandboxed, lowered.lowered) == (False, True)
    assert sandbox.decide("off").sandboxed is False


def test_the_linux_decision_is_still_bwrap() -> None:
    assert (
        sandbox.decide("required", lambda: Probe("ok", "/usr/bin/bwrap", "0.10.0")).mechanism
        == "bwrap"
    )


def test_the_host_tool_names_the_mechanism(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sandbox.host_tool() == ("sandbox-exec" if sys.platform == "darwin" else "bwrap")
    monkeypatch.setattr(sandbox, "sys", type("S", (), {"platform": "darwin"}))
    assert sandbox.host_tool() == "sandbox-exec"


# -- ro_binds -----------------------------------------------------------------------------------


def test_ro_binds_resolve_through_the_descriptor_path(tmp_path: Path) -> None:
    tool = tmp_path / "tools"
    tool.mkdir()
    seen: list[int] = []

    def getpath(fd: int) -> str:
        seen.append(fd)
        return "/opt/tools"

    out = sandbox.resolve_ro_binds_darwin([str(tool), str(tool)], {}, None, getpath=getpath)
    assert out == ["/opt/tools"] and len(seen) == 2
    with pytest.raises(OSError):
        os.fstat(seen[0])  # closed again


@pytest.mark.parametrize("entry", ["relative", "/x\ny", "/nonexistent-dir-for-test"])
def test_ro_binds_that_are_not_directories_are_refused(entry: str) -> None:
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin([entry], {}, None, getpath=lambda _fd: "/x")


def test_a_symlink_as_the_final_component_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin(
            [str(tmp_path / "link")], {}, None, getpath=lambda _fd: "/x"
        )


@pytest.mark.parametrize("real", ['/a"b', "/a\\b", "/a\nb", "relative", "/a/../b"])
def test_a_resolved_path_that_is_not_plain_is_refused(tmp_path: Path, real: str) -> None:
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin([str(tmp_path)], {}, None, getpath=lambda _fd: real)


def test_a_resolved_path_in_the_throwaway_or_a_credential_location_is_refused(
    tmp_path: Path,
) -> None:
    work = tmp_path / "wt"
    work.mkdir()
    (work / "inner").mkdir()
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin(
            [str(work / "inner")], {}, str(work), getpath=lambda _fd: str(work / "inner")
        )
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin(
            [str(home / ".ssh")], {"HOME": str(home)}, None, getpath=lambda _fd: str(home / ".ssh")
        )


def test_too_many_ro_binds_are_refused() -> None:
    with pytest.raises(RoBindRefused):
        sandbox.resolve_ro_binds_darwin(["/x"] * 65)


# -- the plan -----------------------------------------------------------------------------------


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = (tmp_path / "wt-aaaaaaaa").resolve()
    path.mkdir()
    return path


def mac_config(command: list[str], **extra: Any) -> dict[str, Any]:
    return {"command": command, "sandbox": "preferred", **extra}


def test_prepare_builds_a_seatbelt_plan(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seatbelt, "toolchain_dir", lambda: None)
    host = {"PATH": "/usr/bin", "SECRET": "s3cr3t-value", "KEEP": "kept-value"}
    with sandbox.prepare(
        mac_config(["make", "test"], env_allow=["KEEP"]),
        str(work),
        probe_fn=lambda: OK,
        host_env=host,
    ) as plan:
        assert plan.decision.mechanism == "seatbelt" and plan.pass_fds == ()
        assert plan.argv is not None and plan.argv[0] == SBX and plan.argv[-2:] == ["make", "test"]
        assert f"WORKDIR={work}" in plan.argv
        private = plan.env["HOME"].rsplit("/", 1)[0]
        assert os.path.dirname(private) == str(work) and os.path.basename(private).startswith(
            ".rr-sandbox-"
        )
        assert plan.env == {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "HOME": f"{private}/home",
            "TMPDIR": f"{private}/tmp",
            "GH_CONFIG_DIR": f"{private}/gh-empty",
            "GLAB_CONFIG_DIR": f"{private}/glab-empty",
            "KEEP": "kept-value",
        }
        for name in ("home", "tmp", "gh-empty", "glab-empty"):
            assert os.path.isdir(f"{private}/{name}")
        assert oct(os.stat(private).st_mode & 0o777) == "0o700"
        assert "s3cr3t-value" not in " ".join(plan.argv)


def test_the_private_directory_name_is_random_and_cannot_be_a_planted_link(work: Path) -> None:
    (work / ".rr-sandbox-evil").symlink_to("/Users")
    dirs = []
    for _ in range(2):
        with sandbox.prepare(
            mac_config(["x"]), str(work), probe_fn=lambda: OK, host_env={}
        ) as plan:
            dirs.append(plan.env["HOME"])
    assert dirs[0] != dirs[1] and all("evil" not in d for d in dirs)


def test_env_allow_cannot_move_the_private_directories(work: Path) -> None:
    host = {"HOME": "/Users/dev", "TMPDIR": "/tmp/x", "PATH": "/opt/homebrew/bin:/usr/bin"}
    with sandbox.prepare(
        mac_config(["x"], env_allow=["HOME", "TMPDIR", "PATH"]),
        str(work),
        probe_fn=lambda: OK,
        host_env=host,
    ) as plan:
        assert plan.env["HOME"].startswith(str(work)) and plan.env["TMPDIR"].startswith(str(work))
        assert plan.env["PATH"] == "/opt/homebrew/bin:/usr/bin"  # only PATH and LANG are replaced


def test_prepare_refuses_a_reserved_throwaway_as_throwaway_failed() -> None:
    with pytest.raises(SandboxSkip) as skip:
        with sandbox.prepare(mac_config(["x"]), "/Users", probe_fn=lambda: OK, host_env={}):
            pass
    assert skip.value.reason == "throwaway_failed"


def test_prepare_refuses_a_bad_ro_bind_before_making_anything(work: Path) -> None:
    with pytest.raises(SandboxSkip) as skip:
        with sandbox.prepare(
            mac_config(["x"], ro_binds=["/nonexistent-dir-for-test"]),
            str(work),
            probe_fn=lambda: OK,
            host_env={},
        ):
            pass
    assert skip.value.reason == "ro_bind_refused" and list(work.iterdir()) == []


def test_required_skips_and_a_failed_probe_lowers_preferred_with_no_argv(work: Path) -> None:
    bad = Probe("unavailable", SBX, mechanism="seatbelt")
    for probe in (OK, bad):  # Seatbelt is never what `required` means, whatever the probe says
        with pytest.raises(SandboxSkip) as skip:
            with sandbox.prepare(
                {**mac_config(["x"]), "sandbox": "required"},
                str(work),
                probe_fn=lambda probe=probe: probe,
                host_env={},
            ):
                pass
        assert skip.value.reason == "sandbox_unsupported" and list(work.iterdir()) == []
    with sandbox.prepare(mac_config(["x"]), str(work), probe_fn=lambda: bad, host_env={}) as plan:
        assert plan.argv is None and plan.decision.lowered and list(work.iterdir()) == []


# -- the runner ---------------------------------------------------------------------------------


def stand_in(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "standin.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


def seatbelt_ctx(
    tmp_path: Path, argv: list[str], logged: list[str] | None = None
) -> tuple[RunContext, list[int]]:
    work = tmp_path / "wt"
    work.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    decision = sandbox.Decision("preferred", sandboxed=True, bwrap=SBX, mechanism="seatbelt")
    plan = sandbox.SandboxPlan(decision, str(work), ("true",), argv, {"PATH": "/usr/bin:/bin"})
    started: list[int] = []
    ctx = RunContext(
        None,  # pyright: ignore[reportArgumentType]
        {},
        run_dir,
        "run-1",
        plan,
        {},
        lambda: started.append(1),
        (lambda c, _m: logged.append(c)) if logged is not None else (lambda _c, _m: None),
    )
    return ctx, started


def test_the_runner_starts_the_seatbelt_argv_supervised_without_a_status_pipe_or_prlimit(
    tmp_path: Path,
) -> None:
    ctx, started = seatbelt_ctx(tmp_path, stand_in(tmp_path, 'print("hello from the sandbox")'))
    result = codeexec.run_in_throwaway(ctx)
    assert result.kind == "ran" and "hello from the sandbox" in (result.output or "")
    assert result.exit_code == 0 and started == [1]


def test_a_profile_that_could_not_be_applied_is_sandbox_failed(tmp_path: Path) -> None:
    body = 'import sys; sys.stderr.write("sandbox-exec: sandbox_apply: Operation not permitted\\n"); sys.exit(71)'
    ctx, _ = seatbelt_ctx(tmp_path, stand_in(tmp_path, body))
    assert codeexec.run_in_throwaway(ctx) == CodeRunInput.skipped("sandbox_failed")


@pytest.mark.parametrize(
    "body",
    [
        "import sys; sys.exit(71)",  # the command's own 71
        'import sys; print("sandbox-exec: not first"); sys.exit(3)',
        'import sys; print("other: sandbox-exec:"); sys.exit(71)',
    ],
)
def test_a_command_that_exits_71_on_its_own_is_a_result(tmp_path: Path, body: str) -> None:
    ctx, _ = seatbelt_ctx(tmp_path, stand_in(tmp_path, body))
    assert codeexec.run_in_throwaway(ctx).kind == "ran"


def test_a_forged_71_with_a_leaked_descendant_keeps_the_incomplete_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = 'import sys; sys.stderr.write("sandbox-exec: forged\\n"); sys.exit(71)'
    real = codeexec.monitor

    def leaking(*args: Any, **kwargs: Any) -> codeexec.Outcome:
        outcome = real(*args, **kwargs)
        assert outcome.exit is not None and outcome.exit.code == 71
        outcome.exit = gateway.CommandExit(code=71, incomplete="leaked")
        return outcome

    monkeypatch.setattr(codeexec, "monitor", leaking)
    logged: list[str] = []
    ctx, _ = seatbelt_ctx(tmp_path, stand_in(tmp_path, body), logged)
    result = codeexec.run_in_throwaway(ctx)
    assert result != CodeRunInput.skipped("sandbox_failed")
    assert result.kind == "ran" and result.incomplete == "leaked"
    assert logged == ["leaked"]


@pytest.mark.parametrize("name", ["TMPDIR", "tmpdir", "HOME", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR"])
def test_env_allow_never_overwrites_the_private_directories(name: str) -> None:
    env = sandbox.build_env({name: "/host/value"}, [name], private="/private/x")
    assert env["TMPDIR"] == "/private/x/tmp" and env["HOME"] == "/private/x/home"
    assert env["GH_CONFIG_DIR"] == "/private/x/gh-empty"
    assert env["GLAB_CONFIG_DIR"] == "/private/x/glab-empty"
    assert "/host/value" not in env.values()


def test_the_audit_word_for_a_seatbelt_run_is_required_though_the_mode_is_preferred() -> None:
    """Pinned limitation (D-52): the audit does not record the mechanism; `required` there means
    "ran sandboxed by the mechanism in use", which on macOS is the weaker Seatbelt."""
    decision = sandbox.decide("preferred", lambda: OK)
    assert decision.mode == "preferred" and decision.mechanism == "seatbelt"
    assert decision.audit_sandbox == "required"


def _recorded_start(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    real = gateway.start_command

    def spy(argv: Any, **kw: Any) -> Any:
        calls.append(kw)
        return real(argv, **kw)

    monkeypatch.setattr(gateway, "start_command", spy)
    return calls


def test_the_seatbelt_command_starts_in_a_session_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recorded_start(monkeypatch)
    ctx, _ = seatbelt_ctx(tmp_path, stand_in(tmp_path, 'print("x")'))
    assert codeexec.run_in_throwaway(ctx).kind == "ran"
    assert [c.get("own_session") for c in calls] == [True]


def test_an_unsandboxed_command_does_not_start_in_a_session_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recorded_start(monkeypatch)
    ctx, _ = seatbelt_ctx(tmp_path, stand_in(tmp_path, 'print("x")'))
    assert ctx.sandbox is not None
    decision = sandbox.Decision("off", sandboxed=False)
    command = tuple(stand_in(tmp_path, 'print("y")'))
    plan = sandbox.SandboxPlan(
        decision, ctx.sandbox.workdir, command, None, sandbox.build_env({}, [])
    )
    ctx = dataclasses.replace(ctx, sandbox=plan)
    assert codeexec.run_in_throwaway(ctx).kind == "ran"
    assert [c.get("own_session", False) for c in calls] == [False]
