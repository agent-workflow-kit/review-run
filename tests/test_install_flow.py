"""The install phase inside the code run's lifecycle (design D-55): order, skips, the audit record,
the prompt line and the throwaway's removal, with injected runners (the real phase against the
real bwrap is ``tests/live/test_install.py``)."""

# ruff: noqa: E501, F811

from __future__ import annotations

import dataclasses
import hashlib
import json
import signal
from pathlib import Path
from typing import Any

import pytest

from review_run import coderun, installrun, signals
from review_run.coderun import RunContext
from review_run.installrun import InstallOutcome
from review_run.prompt import CodeRunInput, code_run_descriptor
from tests.run_helpers import REPO, World
from tests.test_coderun import (  # noqa: F401 (fixtures and helpers)
    audit_records,
    code_world,
    ran_with_files,
    records,
    run_dir_file,
)
from tests.test_reconcile import cli, kinds, rec  # noqa: F401 (fixtures)

INSTALL = (
    f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [make, test]\n"
    "      install_command: [pip, install, -r, requirements.txt]\n"
    "      install_allow_hosts: [pypi.org, files.pythonhosted.org]\n"
)


def with_install(world: World) -> World:
    world.config_text = INSTALL
    return world


def test_the_install_runs_before_the_command_and_both_see_the_same_throwaway(
    code_world: World,
) -> None:
    world = with_install(code_world)
    order: list[str] = []
    paths: list[str] = []

    def install(ctx: RunContext) -> InstallOutcome:
        order.append("install")
        paths.append(str(ctx.throwaway.path))
        assert ctx.config["install_command"] == ["pip", "install", "-r", "requirements.txt"]
        return InstallOutcome("ran", None, True, "proxy", ("pypi.org",))

    def command(ctx: RunContext) -> CodeRunInput:
        order.append("command")
        paths.append(str(ctx.throwaway.path))
        return ran_with_files(ctx, "tests passed\n")

    run = world.run(code_runner=command, install_runner=install)
    assert order == ["install", "command"]
    assert len(set(paths)) == 1
    assert run_dir_file(world, run.run_id, "code-run.json")["status"] == "ok"
    (record,) = records(world).values()
    assert record["state"] == "removed"


def test_a_repo_without_an_install_command_never_calls_the_install_runner(
    code_world: World,
) -> None:
    world = code_world
    called: list[int] = []
    world.run(
        code_runner=lambda ctx: ran_with_files(ctx, "ok\n"),
        install_runner=lambda ctx: called.append(1) or InstallOutcome("ran", None, True),  # type: ignore[arg-type,return-value]
    )
    assert called == []
    assert [r for r in audit_records(world) if r["action"] == "install_run"] == []


def test_an_install_audit_record_has_hashes_and_closed_words_only(code_world: World) -> None:
    world = with_install(code_world)
    world.run(
        code_runner=lambda ctx: ran_with_files(ctx, "ok\n"),
        install_runner=lambda ctx: InstallOutcome("ran", None, True, "proxy", ("pypi.org",)),
    )
    (record,) = [r for r in audit_records(world) if r["action"] == "install_run"]
    assert (
        record["inputs"]["argv_sha256"]
        == hashlib.sha256(b'["pip","install","-r","requirements.txt"]').hexdigest()
    )
    assert record["inputs"]["network"] == "proxy"
    assert (
        record["inputs"]["hosts_sha256"]
        == hashlib.sha256(b"files.pythonhosted.org\npypi.org").hexdigest()
    )
    assert record["result"] == {"status": "ok", "reason": None}
    assert "pypi" not in json.dumps(record["inputs"])  # hosts are only hashed


@pytest.mark.parametrize(
    "reason", ["sandbox_unavailable", "sandbox_unsupported", "sandbox_failed", "throwaway_failed"]
)
def test_an_install_that_cannot_start_skips_the_whole_code_run(
    code_world: World, reason: str
) -> None:
    world = with_install(code_world)
    ran: list[int] = []
    run = world.run(
        code_runner=lambda ctx: ran.append(1) or ran_with_files(ctx, "x"),  # type: ignore[func-returns-value]
        install_runner=lambda ctx: installrun.skipped(reason),
    )
    assert ran == []  # the command never runs without the install it needs
    assert run_dir_file(world, run.run_id, "code-run.json")["reason"] == reason
    (record,) = [r for r in audit_records(world) if r["action"] == "install_run"]
    assert record["result"] == {"status": "skipped", "reason": reason}
    (rec_,) = records(world).values()
    assert rec_["state"] == "removed"


def test_a_failed_install_lets_the_command_run_and_the_prompt_says_so(code_world: World) -> None:
    world = with_install(code_world)
    seen: dict[str, str] = {}

    def probe(argv: Any) -> None:
        if argv[1:2] == ["launch"]:
            base = Path(argv[argv.index("--prompt-file") + 1]).parent
            seen["prompt"] = (base / "prompt.md").read_text()

    world.router.on_run = probe
    run = world.run(
        code_runner=lambda ctx: ran_with_files(ctx, "ImportError\n", 1),
        install_runner=lambda ctx: InstallOutcome("ran", None, False, "proxy", ("pypi.org",)),
    )
    assert run_dir_file(world, run.run_id, "code-run.json")["status"] == "failed"
    assert "install: failed" in seen["prompt"]
    (record,) = [r for r in audit_records(world) if r["action"] == "install_run"]
    assert record["result"] == {"status": "failed", "reason": None}


def test_a_clean_install_leaves_the_prompt_unchanged() -> None:
    plain = CodeRunInput.ran(output="x", exit_code=0, duration_ms=1)
    assert "install" not in code_run_descriptor(plain)
    flagged = dataclasses.replace(plain, install_failed=True)
    assert "install: failed" in code_run_descriptor(flagged)
    with pytest.raises(ValueError):  # only a code run that ran can carry it
        CodeRunInput("skipped", reason="sandbox_failed", install_failed=True)


def test_a_signal_during_the_install_removes_the_throwaway_and_audits_it(
    code_world: World, linux_probe: None
) -> None:
    world = with_install(code_world)

    def install(ctx: RunContext) -> InstallOutcome:
        raise signals.SignalExit(143, signal.SIGTERM)

    run = world.run(code_runner=lambda ctx: ran_with_files(ctx, "x"), install_runner=install)
    assert run.state == "failed" and run.reason == "canceled"
    (rec_,) = records(world).values()
    assert rec_["state"] == "removed"
    (record,) = [r for r in audit_records(world) if r["action"] == "install_run"]
    assert record["result"] == {"status": "failed", "reason": "canceled"}


def test_an_install_runner_that_raises_is_internal_and_the_throwaway_is_removed(
    code_world: World,
) -> None:
    world = with_install(code_world)

    def install(ctx: RunContext) -> InstallOutcome:
        raise RuntimeError("boom")

    run = world.run(code_runner=lambda ctx: ran_with_files(ctx, "x"), install_runner=install)
    assert run.state == "failed"
    (rec_,) = records(world).values()
    assert rec_["state"] == "removed"
    (record,) = [r for r in audit_records(world) if r["action"] == "install_run"]
    assert record["result"] == {"status": "failed", "reason": "internal"}


def test_the_default_install_runner_is_the_real_one_and_takes_no_proxy_factory() -> None:
    assert coderun._default_install_runner() is installrun.run_install  # pyright: ignore[reportPrivateUsage]
