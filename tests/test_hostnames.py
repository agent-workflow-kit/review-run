"""Host names, authorities and addresses of the install proxy (design D-55)."""

from __future__ import annotations

import pytest

from review_run import hostnames
from review_run.hostnames import Refused


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("pypi.org", "pypi.org"),
        ("PyPI.ORG", "pypi.org"),
        ("files.pythonhosted.org", "files.pythonhosted.org"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("a-b.c0.io", "a-b.c0.io"),
    ],
)
def test_a_plain_name_is_normalized(text: str, want: str) -> None:
    assert hostnames.normalize_host(text) == want


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", "bad_host"),
        ("localhost", "bad_host"),
        ("a.localhost", "bad_host"),
        ("printer.local", "bad_host"),
        ("svc.internal", "bad_host"),
        ("intranet", "bad_host"),
        ("*.pypi.org", "bad_host"),
        (".pypi.org", "bad_host"),
        ("pypi.org.", "bad_host"),
        ("pypi..org", "bad_host"),
        ("-a.org", "bad_host"),
        ("a-.org", "bad_host"),
        ("a_b.org", "bad_host"),
        ("pypi.org/x", "bad_host"),
        ("pypi.org?x", "bad_host"),
        ("pypi%2eorg", "bad_host"),
        ("pypi.org\r\nHost: evil", "ip_literal"),
        ("pypi.org\x00.evil.com", "bad_host"),
        ("pypi.org evil.com", "bad_host"),
        ("pypi.org\t", "bad_host"),
        ("bücher.example", "bad_host"),  # non-ASCII: written in punycode instead
        ("ｐｙｐｉ.org", "bad_host"),  # full-width letters
        ("pypi。org", "bad_host"),  # ideographic full stop
        ("xn--.example", "bad_host"),
        ("xn--zz!.example", "bad_host"),
        ("xn--abc.example", "bad_host"),  # decodes but does not round-trip to non-ASCII
        ("ab--cd.example", "bad_host"),  # reserved hyphen pair without xn
        ("a" * 64 + ".org", "bad_host"),
        (("a" * 63 + ".") * 4 + "org", "bad_host"),
        ("user@pypi.org", "userinfo"),
        ("pypi.org@evil.com", "userinfo"),
        ("pypi.org:443", "ip_literal"),
        ("[::1]", "ip_literal"),
        ("::1", "ip_literal"),
        ("127.0.0.1", "ip_literal"),
        ("127.1", "ip_literal"),
        ("2130706433", "bad_host"),  # one label: not a name
        ("a.2130706433", "ip_literal"),
        ("0177.0.0.1", "ip_literal"),
        ("0x7f.0.0.1", "ip_literal"),
        ("0x7f.0x0.0x0.0x1", "ip_literal"),
        ("169.254.169.254", "ip_literal"),
        ("10.0.0.1", "ip_literal"),
        ("0x.0x", "ip_literal"),
    ],
)
def test_a_hostile_or_malformed_host_is_refused_with_its_code(text: str, code: str) -> None:
    with pytest.raises(Refused) as caught:
        hostnames.normalize_host(text)
    assert caught.value.code == code


def test_a_non_string_host_is_refused() -> None:
    for bad in (None, 5, b"pypi.org", ["pypi.org"]):
        with pytest.raises(Refused):
            hostnames.normalize_host(bad)


def test_a_valid_punycode_label_is_accepted_and_a_made_up_one_is_not() -> None:
    assert hostnames.normalize_host("xn--mnchen-3ya.example") == "xn--mnchen-3ya.example"
    with pytest.raises(Refused):
        hostnames.normalize_host("xn--mnchen-3ya-.example")


@pytest.mark.parametrize(
    ("text", "want"),
    [("pypi.org:443", ("pypi.org", 443)), ("PyPI.org:443", ("pypi.org", 443))],
)
def test_an_authority_is_a_name_and_the_allowed_port(text: str, want: tuple[str, int]) -> None:
    assert hostnames.parse_authority(text) == want


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("pypi.org", "bad_port"),
        ("pypi.org:", "bad_port"),
        ("pypi.org:80", "bad_port"),
        ("pypi.org:0443", "bad_port"),
        ("pypi.org:+443", "bad_port"),
        ("pypi.org:443 ", "bad_port"),
        ("pypi.org:4430", "bad_port"),
        ("pypi.org:65536", "bad_port"),
        ("pypi.org:999999999999999999999", "bad_port"),
        ("pypi.org:443:443", "ip_literal"),
        ("user:pass@pypi.org:443", "userinfo"),
        ("pypi.org:443@evil.com:443", "userinfo"),
        ("[::1]:443", "ip_literal"),
        ("[2001:db8::1]:443", "ip_literal"),
        ("127.0.0.1:443", "ip_literal"),
        ("localhost:443", "bad_host"),
        ("pypi.org\r\n:443", "bad_host"),
        ("bücher.example:443", "malformed"),
        ("", "malformed"),
        ("x" * 400 + ":443", "malformed"),
    ],
)
def test_a_hostile_authority_is_refused_with_its_code(text: str, code: str) -> None:
    with pytest.raises(Refused) as caught:
        hostnames.parse_authority(text)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "address",
    [
        "93.184.216.34",
        "8.8.8.8",
        "1.1.1.1",
        "2606:4700:4700::1111",
        "2a00:1450:4001:81b::200e",
        "::ffff:8.8.8.8",  # IPv4-mapped: judged as the IPv4 address inside
        "::ffff:808:808",
    ],
)
def test_a_public_address_is_public(address: str) -> None:
    assert hostnames.address_is_public(address)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.1.2.3",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.0.1",
        "100.64.0.1",
        "0.0.0.0",
        "0.1.2.3",
        "192.0.0.1",
        "192.0.2.1",
        "198.18.0.1",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:7f00:1",
        "::a00:1",  # IPv4-compatible ::/96, whatever the embedded address
        "::8.8.8.8",
        "::808:808",
        "::2",
        "::1:0:0",
        "::ffff:0:a00:1",  # SIIT ::ffff:0:0:0/96
        "::ffff:0:808:808",
        "::ffff:0:0:1",
        "64:ff9b::7f00:1",
        "100::1",
        "2001:db8::1",
        "2001::1",
        "2002:7f00:1::",
        "fc00::1",
        "fd00::1",
        "fe80::1",
        "fe80::1%eth0",
        "ff02::1",
        "not an address",
        "",
        "1.2.3",
        "127.1",
        "0x7f.0.0.1",
        "2130706433",
        "01.1.1.1",
    ],
)
def test_a_private_special_or_odd_address_is_not_public(address: str) -> None:
    assert not hostnames.address_is_public(address)


def test_the_refusal_codes_are_a_closed_list() -> None:
    assert len(set(hostnames.REASONS)) == len(hostnames.REASONS)
    with pytest.raises(AssertionError):
        Refused("anything else")
