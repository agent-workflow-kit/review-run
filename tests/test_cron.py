"""``cron install`` and ``cron uninstall`` (issue #38) against a fake ``crontab`` program."""

from __future__ import annotations

import json
import os
import stat
import types
from pathlib import Path

import pytest

from review_run import cron
from review_run.errors import ReviewRunError
from tests.conftest import validate_against
from tests.fake_crontab import FakeCrontab, install_fake
from tests.golden_harness import check_golden
from tests.helpers import run_cli


@pytest.fixture
def fc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path) -> FakeCrontab:
    fake = install_fake(tmp_path)
    local = private_home / ".local" / "bin"
    local.mkdir(parents=True)
    monkeypatch.setenv("PATH", str(fake.bin))
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("XDG_STATE_HOME")
    # only ~/.local/bin of the default directories exists: the block is the same on every host
    monkeypatch.setattr(cron, "_isdir", lambda p: p == str(local))
    return fake


def block_for(fc: FakeCrontab, home: Path, xdg: str = "") -> list[str]:
    path = f"{fc.bin}:{home}/.local/bin"
    return [
        "# review-run managed",
        f"PATH={path}",
        f"*/15 * * * * {xdg}review-run reconcile --quiet",
        f"17 3 * * * {xdg}review-run prune --quiet",
        "# review-run managed end",
    ]


def text(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode()


def test_install_into_empty_crontab(fc: FakeCrontab, private_home: Path) -> None:
    res = cron.run_cron("install", dry_run=False)
    assert res.changed and res.block == block_for(fc, private_home)
    assert fc.table() == text(block_for(fc, private_home))


def test_reinstall_is_idempotent_and_does_not_write(fc: FakeCrontab, private_home: Path) -> None:
    cron.run_cron("install", dry_run=False)
    writes = [c for c in fc.calls() if c == "-"]
    res = cron.run_cron("install", dry_run=False)
    assert not res.changed
    assert [c for c in fc.calls() if c == "-"] == writes


def test_other_lines_preserved_byte_for_byte(fc: FakeCrontab, private_home: Path) -> None:
    before = b"MAILTO=a@b\r\n0 1 * * * \xff\xfe job\r\n# note   \n\n"
    fc.set(before)
    cron.run_cron("install", dry_run=False)
    table = fc.table()
    assert table is not None and table.startswith(before)
    cron.run_cron("uninstall", dry_run=False)
    assert fc.table() == before


def test_missing_final_newline_gets_one(fc: FakeCrontab, private_home: Path) -> None:
    fc.set(b"0 1 * * * x")
    cron.run_cron("install", dry_run=False)
    assert (fc.table() or b"").startswith(b"0 1 * * * x\n# review-run managed\n")


def test_block_replaced_in_place(fc: FakeCrontab, private_home: Path) -> None:
    old = ["# review-run managed  ", "PATH=/old", "x", "# review-run managed end\r"]
    fc.set(b"before\n" + text(old) + b"after\n")
    res = cron.run_cron("install", dry_run=False)
    assert res.changed
    assert fc.table() == b"before\n" + text(block_for(fc, private_home)) + b"after\n"


def test_uninstall_removes_block_and_crontab_when_empty(
    fc: FakeCrontab, private_home: Path
) -> None:
    cron.run_cron("install", dry_run=False)
    res = cron.run_cron("uninstall", dry_run=False)
    assert res.changed and res.block == []
    assert fc.table() is None
    assert "-r" in fc.calls()


def test_uninstall_without_block_or_crontab_changes_nothing(fc: FakeCrontab) -> None:
    assert not cron.run_cron("uninstall", dry_run=False).changed
    fc.set(b"0 1 * * * x\n")
    assert not cron.run_cron("uninstall", dry_run=False).changed
    assert fc.table() == b"0 1 * * * x\n"


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_dry_run_changes_nothing_and_reports(
    fc: FakeCrontab, private_home: Path, action: str
) -> None:
    fc.set(b"keep\n" + text(block_for(fc, private_home)))
    before = fc.table()
    res = cron.run_cron(action, dry_run=True)
    assert res.dry_run and res.changed == (action == "uninstall")
    assert fc.table() == before
    assert not [c for c in fc.calls() if c in ("-", "-r")]


def test_dry_run_install_into_empty_would_change(fc: FakeCrontab, private_home: Path) -> None:
    res = cron.run_cron("install", dry_run=True)
    assert res.changed and res.block == block_for(fc, private_home)
    assert fc.table() is None


@pytest.mark.parametrize(
    "table",
    [
        b"# review-run managed\nx\n",
        b"x\n# review-run managed end\n",
        b"# review-run managed end\n# review-run managed\n",
        b"# review-run managed\n# review-run managed end\n" * 2,
        b"#review-run managed\n# review-run managed end\n",
        b"# review-run managed v2\n# review-run managed end\n",
    ],
)
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_malformed_block_is_refused_untouched(fc: FakeCrontab, table: bytes, action: str) -> None:
    fc.set(table)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron(action, dry_run=False)
    assert exc.value.code == "usage" and exc.value.details == {"kind": "malformed_crontab"}
    assert fc.table() == table


def test_nul_byte_not_touched(fc: FakeCrontab) -> None:
    fc.set(b"a\0b\n")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert (exc.value.code, exc.value.reason) == ("failed", None)
    assert fc.table() == b"a\0b\n"


def test_oversize_table_not_touched(fc: FakeCrontab) -> None:
    big = b"# x\n" * (cron.MAX_TABLE_BYTES // 4 + 10)
    fc.set(big)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert (exc.value.code, exc.value.reason) == ("failed", None)
    assert fc.table() == big


@pytest.mark.parametrize("dry_run", [False, True])
def test_result_over_1_mib_is_refused_before_any_write(fc: FakeCrontab, dry_run: bool) -> None:
    big = b"#" * 1_048_431 + b"\n"
    fc.set(big)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=dry_run)
    assert (exc.value.code, exc.value.reason) == ("failed", None)
    assert exc.value.exit_code == 12 and "1 MiB" in exc.value.message
    assert fc.table() == big
    assert not [c for c in fc.calls() if c in ("-", "-r")]


def test_missing_crontab_program(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("uninstall", dry_run=False)
    assert (exc.value.code, exc.value.reason) == ("failed", "tool_missing")
    assert exc.value.exit_code == 12


def test_read_failure_never_echoes_stderr(fc: FakeCrontab) -> None:
    fc.flag("fail_read")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.code == "failed" and "SECRET" not in str(exc.value.envelope())


def test_write_failure_never_echoes_stderr(fc: FakeCrontab) -> None:
    fc.set(b"keep\n")
    fc.flag("fail_write")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert "SECRET" not in str(exc.value.envelope())
    assert fc.table() == b"keep\n"


def test_concurrent_edit_starts_over_and_keeps_it(fc: FakeCrontab, private_home: Path) -> None:
    fc.set(b"a\n")
    fc.flag("edit_once", b"b\n")
    cron.run_cron("install", dry_run=False)
    assert fc.table() == b"a\nb\n" + text(block_for(fc, private_home))


def test_xdg_values_become_an_inline_prefix(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "/s/state")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/c/conf")
    block = cron.run_cron("install", dry_run=True).block
    assert block[2].startswith("*/15 * * * * XDG_CONFIG_HOME='/c/conf' XDG_STATE_HOME='/s/state' ")
    assert block[3].endswith(" review-run prune --quiet")


@pytest.mark.parametrize("value", ["/a b", "/a'b", "/a;b", "/a%b", "/a$b", "/a\nb"])
def test_unsafe_xdg_value_refused(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", value)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}
    assert value not in exc.value.message
    assert "XDG_STATE_HOME" in exc.value.message
    assert fc.table() is None


@pytest.mark.parametrize("value", ["rel/path", ".", "~/state"])
def test_relative_xdg_value_is_treated_as_unset(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, private_home: Path, value: str
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", value)
    monkeypatch.setenv("XDG_CONFIG_HOME", value)
    assert cron.run_cron("install", dry_run=True).block == block_for(fc, private_home)


def test_world_writable_directory_refused(fc: FakeCrontab) -> None:
    fc.bin.chmod(fc.bin.stat().st_mode | stat.S_IWOTH)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}


def test_directory_with_space_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    spaced = tmp_path / "a b"
    spaced.mkdir()
    fake = install_fake(spaced)
    monkeypatch.setenv("PATH", str(fake.bin))
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}
    assert fake.table() is None


def test_path_includes_siblings_found_once(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    other = tmp_path / "sib"
    other.mkdir()
    for name in ("forgectl", "wtctl"):
        p = other / name
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fc.bin}:{other}:{fc.bin}")
    path_line = cron.run_cron("install", dry_run=True).block[1]
    assert path_line == f"PATH={fc.bin}:{other}:{private_home}/.local/bin"


def test_review_run_not_found(fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch) -> None:
    os.remove(fc.bin / "review-run")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert (exc.value.code, exc.value.reason) == ("failed", "tool_missing")


def test_argv0_script_path_is_used(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    exe = other / "review-run"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    block = cron.run_cron("install", dry_run=True, argv0=str(exe)).block
    assert block[1].startswith(f"PATH={other}:")


def test_no_home_means_no_local_bin(fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOME")
    assert cron.run_cron("install", dry_run=True).block[1] == f"PATH={fc.bin}"


def test_read_back_mismatch_says_written_but_not_verified(
    fc: FakeCrontab, private_home: Path
) -> None:
    fc.set(b"keep\n")
    fc.flag("alter_write")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert (exc.value.code, exc.value.exit_code) == ("failed", 12)
    assert "was written" in exc.value.message and "verif" in exc.value.message
    assert (fc.table() or b"").startswith(b"# header\n")


def test_three_attempts_exhausted_writes_nothing(fc: FakeCrontab) -> None:
    fc.set(b"a\n")
    fc.flag("edit_always", b"b\n")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert (exc.value.code, exc.value.exit_code) == ("failed", 12)
    assert "keeps changing" in exc.value.message and "nothing was written" in exc.value.message
    assert "-" not in fc.calls()


def test_local_bin_is_in_path_even_when_missing(
    fc: FakeCrontab, private_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cron, "_isdir", lambda p: False)
    assert cron.run_cron("install", dry_run=True).block == block_for(fc, private_home)


def test_non_absolute_path_components_are_skipped(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    tool = cwd / "forgectl"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", f":.:rel:{fc.bin}:")
    assert cron.run_cron("install", dry_run=True).block == block_for(fc, private_home)


def make_tool(directory: Path, name: str = "forgectl") -> Path:
    directory.mkdir(exist_ok=True)
    tool = directory / name
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    return directory


def test_world_writable_sibling_directory_refused(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sib = make_tool(tmp_path / "sib")
    sib.chmod(0o777)
    monkeypatch.setenv("PATH", f"{fc.bin}:{sib}")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"} and "forgectl" in exc.value.message
    assert fc.table() is None


def test_directory_under_world_writable_parent_without_sticky_refused(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    sib = make_tool(parent / "sib")
    parent.chmod(0o777)
    monkeypatch.setenv("PATH", f"{fc.bin}:{sib}")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}


def test_symlinked_directory_under_world_writable_real_parent_refused(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_parent = tmp_path / "real_parent"
    real_parent.mkdir()
    target = make_tool(real_parent / "tools")
    real_parent.chmod(0o777)
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.setenv("PATH", f"{fc.bin}:{link}")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}


def test_symlinked_directory_to_safe_directory_is_allowed(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    target = make_tool(tmp_path / "real_tools")
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.setenv("PATH", f"{fc.bin}:{link}")
    assert f":{link}:" in cron.run_cron("install", dry_run=True).block[1]


def test_sticky_world_writable_parent_is_allowed(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    sib = make_tool(parent / "sib")
    parent.chmod(0o1777)
    monkeypatch.setenv("PATH", f"{fc.bin}:{sib}")
    assert f":{sib}:" in cron.run_cron("install", dry_run=True).block[1]


def test_directory_owned_by_someone_else_refused(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.stat

    def fake_stat(path: str, *args: object, **kwargs: object) -> object:
        st = real(path, *args, **kwargs)  # type: ignore[call-overload]
        if str(path) == str(fc.bin):
            return types.SimpleNamespace(st_mode=st.st_mode, st_uid=os.geteuid() + 4242)
        return st

    monkeypatch.setattr(cron, "_stat", fake_stat)
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}


def test_directory_owned_by_root_is_allowed_for_another_user(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, private_home: Path
) -> None:
    real = os.stat

    def fake_stat(path: str, *args: object, **kwargs: object) -> object:
        st = real(path, *args, **kwargs)  # type: ignore[call-overload]
        if str(path) == str(fc.bin):
            return types.SimpleNamespace(st_mode=st.st_mode, st_uid=0)
        return st

    monkeypatch.setattr(cron, "_stat", fake_stat)
    assert cron.run_cron("install", dry_run=True).block == block_for(fc, private_home)


def test_percent_in_sibling_directory_refused(
    fc: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sib = make_tool(tmp_path / "s%b")
    monkeypatch.setenv("PATH", f"{fc.bin}:{sib}")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}
    assert "%" not in exc.value.message


def test_colon_in_a_path_directory_refused() -> None:
    with pytest.raises(cron._Unsafe):
        cron.build_block(["/a:b"], {})


def test_home_with_a_space_names_the_setting(
    fc: FakeCrontab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "John Smith"))
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("install", dry_run=False)
    assert exc.value.details == {"kind": "unsafe_value"}
    assert ".local/bin" in exc.value.message and "John" not in exc.value.message


def test_uninstall_leaving_only_blank_lines_removes_the_crontab(
    fc: FakeCrontab, private_home: Path
) -> None:
    fc.set(b"\n  \n" + text(block_for(fc, private_home)) + b"\t\n")
    assert cron.run_cron("uninstall", dry_run=False).changed
    assert fc.table() is None and "-r" in fc.calls()


def test_uninstall_mid_table_with_crlf_markers_restores_the_original(
    fc: FakeCrontab, private_home: Path
) -> None:
    original = b"MAILTO=x\r\n0 1 * * * a\r\n\r\n# tail\r\n"
    block = b"# review-run managed\r\nPATH=/x\r\nj\r\n# review-run managed end\r\n"
    fc.set(b"MAILTO=x\r\n0 1 * * * a\r\n" + block + b"\r\n# tail\r\n")
    cron.run_cron("uninstall", dry_run=False)
    assert fc.table() == original


@pytest.mark.parametrize(
    "table",
    [
        b"  # review-run managed\n# review-run managed end\n",
        b"# review-run managed\n# review-run managed end x\n",
        b"# review-run\tmanaged\n# review-run managed end\n",
        b"# review-run managed \r\nPATH=/x\r\n",
        b"PATH=/x\r\n# review-run managed end \t\r\n",
        b"# review-run managed end\n",
    ],
)
def test_more_malformed_look_alikes_refused(fc: FakeCrontab, table: bytes) -> None:
    fc.set(table)
    for action in ("install", "uninstall"):
        with pytest.raises(ReviewRunError) as exc:
            cron.run_cron(action, dry_run=False)
        assert exc.value.details == {"kind": "malformed_crontab"}
    assert fc.table() == table


def test_remove_failure_is_lower_failed_without_stderr(fc: FakeCrontab, private_home: Path) -> None:
    cron.run_cron("install", dry_run=False)
    fc.flag("fail_write")
    with pytest.raises(ReviewRunError) as exc:
        cron.run_cron("uninstall", dry_run=False)
    assert (exc.value.code, exc.value.reason, exc.value.exit_code) == (
        "failed",
        "lower_failed",
        12,
    )
    assert "SECRET" not in str(exc.value.envelope())
    assert fc.table() == text(block_for(fc, private_home))


# -- CLI ---------------------------------------------------------------------------------------


def test_cli_install_json_golden(
    fc: FakeCrontab, capsys: pytest.CaptureFixture[str], private_home: Path
) -> None:
    res = run_cli(capsys, "--json", "cron", "install")
    assert res.code == 0
    doc = res.envelope()
    validate_against("cli/cron.json", doc)
    assert doc["changed"] is True and doc["block"] == block_for(fc, private_home)
    golden = json.loads(
        json.dumps(doc).replace(str(fc.bin), "<BIN>").replace(str(private_home), "<HOME>")
    )
    check_golden("cron_install.json", "cli/cron.json", golden)


def test_cli_reinstall_and_uninstall_json(
    fc: FakeCrontab, capsys: pytest.CaptureFixture[str], private_home: Path
) -> None:
    run_cli(capsys, "--json", "cron", "install")
    again = run_cli(capsys, "--json", "cron", "install").envelope()
    validate_against("cli/cron.json", again)
    assert again["changed"] is False and len(again["block"]) == 5
    gone = run_cli(capsys, "--json", "cron", "uninstall").envelope()
    validate_against("cli/cron.json", gone)
    assert gone == {
        "schema_version": 1,
        "action": "uninstall",
        "dry_run": False,
        "changed": True,
        "block": [],
    }


def test_cli_dry_run_json(
    fc: FakeCrontab, capsys: pytest.CaptureFixture[str], private_home: Path
) -> None:
    doc = run_cli(capsys, "--json", "cron", "install", "--dry-run").envelope()
    validate_against("cli/cron.json", doc)
    assert doc["dry_run"] is True and doc["changed"] is True and fc.table() is None


def test_cli_human_and_quiet(fc: FakeCrontab, capsys: pytest.CaptureFixture[str]) -> None:
    res = run_cli(capsys, "cron", "install")
    assert res.code == 0 and res.out.startswith("installed: the review-run cron block\n")
    assert run_cli(capsys, "--quiet", "cron", "uninstall").out == ""


def test_cli_error_is_an_envelope_with_exit_12(
    fc: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    fc.flag("fail_read")
    res = run_cli(capsys, "--json", "cron", "install")
    assert res.code == 12
    validate_against("cli/error.json", res.envelope())


def test_fake_crontab_is_the_only_one_reachable() -> None:
    import subprocess

    from tests.proc_guard import RealProgramRefused

    with pytest.raises(RealProgramRefused):
        subprocess.Popen(["/usr/bin/crontab", "-l"])
