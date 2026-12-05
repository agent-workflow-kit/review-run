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


def test_duplicate_hosts_after_normalization_are_stored_once_in_first_order() -> None:
    values = resolved(
        "      install_command: [pip, install]\n"
        "      install_allow_hosts:\n"
        "        [PyPI.org, files.pythonhosted.org, pypi.ORG, A.example, a.example]\n"
    )
    assert values["install_allow_hosts"] == ["pypi.org", "files.pythonhosted.org", "a.example"]


def test_a_refused_host_names_its_closed_code_and_a_hint_but_never_the_entry() -> None:
    err = failing(
        "      install_command: [pip, install]\n"
        "      install_allow_hosts: ['*.secret-entry.example']\n"
    )
    assert "bad_host" in err.message and "wildcard" in err.message
    assert "secret-entry" not in err.message
    err = failing(
        "      install_command: [pip, install]\n      install_allow_hosts: ['10.1.2.3']\n"
    )
    assert "ip_literal" in err.message and "10.1.2.3" not in err.message


@pytest.mark.parametrize(
    "key",
    [
        "install_timeout: 30s",
        "install_max_output_bytes: 4096",
        "install_max_download_bytes: 65536",
        "install_max_upload_bytes: 4096",
    ],
)
def test_an_install_limit_without_an_install_command_is_refused(key: str) -> None:
    err = failing(f"      {key}\n")
    assert err.details == {"key": f"repos.{REPO}.run_pr_code.{key.split(':')[0]}"}


MIB = 1024 * 1024


@pytest.mark.parametrize(
    ("line", "ok"),
    [
        ("install_timeout: 1s", True),
        ("install_timeout: 1h", True),
        ("install_timeout: 3600s", True),
        ("install_timeout: 999ms", False),
        ("install_timeout: 3601s", False),
        ("install_timeout: 2h", False),
        ("install_max_output_bytes: 1024", True),
        ("install_max_output_bytes: 1023", False),
        (f"install_max_output_bytes: {4 * MIB}", True),
        (f"install_max_output_bytes: {4 * MIB + 1}", False),
        ("install_max_upload_bytes: 1024", True),
        ("install_max_upload_bytes: 1023", False),
        (f"install_max_upload_bytes: {64 * MIB}", True),
        (f"install_max_upload_bytes: {64 * MIB + 1}", False),
        ("install_max_download_bytes: 4096", True),
        ("install_max_download_bytes: 4095", False),
        (f"install_max_download_bytes: {4096 * MIB}", True),
        (f"install_max_download_bytes: {4096 * MIB + 1}", False),
    ],
)
def test_the_install_limits_are_refused_outside_their_range_never_clamped(
    line: str, ok: bool
) -> None:
    extra = f"      install_command: [pip]\n      {line}\n"
    if ok:
        assert str(resolved(extra)[line.split(":")[0]]) == line.split(": ")[1]
        return
    err = failing(extra)
    assert err.details == {"key": f"repos.{REPO}.run_pr_code.{line.split(':')[0]}"}
