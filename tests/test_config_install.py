"""The install phase's config keys (design D-55): opt-in, no default hosts, strict host names."""

from __future__ import annotations

import pytest

from review_run.config import load_config
from review_run.errors import ReviewRunError
from tests.config_helpers import base_env, load, write_main

REPO = "github.com/example-org/example-repo"


def code(extra: str) -> str:
    return f"repos:\n  {REPO}:\n    run_pr_code:\n      command: [npm, test]\n{extra}"


def failing(extra: str) -> ReviewRunError:
    with pytest.raises(ReviewRunError) as info:
        load(code(extra))
    assert info.value.code == "config_invalid"
    return info.value


def resolved(extra: str) -> dict[str, object]:
    write_main(code(extra))
    return load_config(None, base_env()).resolve(REPO).values["run_pr_code"]


def test_nothing_is_configured_by_default() -> None:
    values = resolved("")
    assert "install_command" not in values
    assert values["install_allow_hosts"] == []


def test_an_install_command_without_hosts_is_allowed_and_means_no_network() -> None:
    values = resolved("      install_command: [pip, install, -r, req.txt]\n")
    assert values["install_command"] == ["pip", "install", "-r", "req.txt"]
    assert values["install_allow_hosts"] == []


def test_hosts_are_stored_in_lower_case() -> None:
    values = resolved(
        "      install_command: [pip, install]\n"
        "      install_allow_hosts: [PyPI.org, files.pythonhosted.org]\n"
    )
    assert values["install_allow_hosts"] == ["pypi.org", "files.pythonhosted.org"]


@pytest.mark.parametrize(
    "host",
    ["'*.pypi.org'", "localhost", "127.0.0.1", "'[::1]'", "'pypi.org:443'", "'a@pypi.org'",
     "'pypi.org.'", "'169.254.169.254'", "0x7f.1", "intranet", "'bücher.example'", "''"],
)  # fmt: skip
def test_an_unusable_host_entry_is_refused_naming_its_key(host: str) -> None:
    err = failing(f"      install_command: [pip, install]\n      install_allow_hosts: [{host}]\n")
    assert err.details == {"key": f"repos.{REPO}.run_pr_code.install_allow_hosts[0]"}


def test_hosts_without_an_install_command_are_refused() -> None:
    err = failing("      install_allow_hosts: [pypi.org]\n")
    assert err.details == {"key": f"repos.{REPO}.run_pr_code.install_allow_hosts"}


@pytest.mark.parametrize("mode", ["preferred", "off"])
def test_an_install_command_needs_the_required_sandbox(mode: str) -> None:
    err = failing(f"      sandbox: {mode}\n      install_command: [pip, install]\n")
    assert err.details == {"key": f"repos.{REPO}.run_pr_code.install_command"}


def test_the_install_keys_are_validated() -> None:
    assert failing("      install_command: []\n").details
    assert failing("      install_command: [pip, '']\n").details
    assert failing("      install_command: pip install\n").details
    assert failing("      install_command: [pip]\n      install_timeout: 0\n").details == {
        "key": f"repos.{REPO}.run_pr_code.install_timeout"
    }
    assert failing("      install_command: [pip]\n      install_max_download_bytes: 0\n").details
    assert failing('      install_command: [pip, "a\\x01b"]\n').details == {
        "key": f"repos.{REPO}.run_pr_code.install_command[1]"
    }
    too_many = ", ".join(f"h{i}.example" for i in range(33))
    assert failing(
        f"      install_command: [pip]\n      install_allow_hosts: [{too_many}]\n"
    ).details


def test_the_install_keys_are_per_repo_only() -> None:
    with pytest.raises(ReviewRunError):
        load("install_command: [pip]\n")
