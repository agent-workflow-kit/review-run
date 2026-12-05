"""Host names and addresses of the install phase's filtered proxy (design D-55).

Pure functions, no I/O, no ``socket``: the allow list is checked here when the config loads and
again for every request the proxy receives, with the same normalization, so a name that cannot be
in the allow list cannot be requested either. Everything is strict (refuse rather than repair):

* a host is ASCII, letters, digits, hyphens and dots, lower-cased; no wildcard, no trailing dot,
  no userinfo, no port, no brackets, no percent escapes, no non-ASCII character (an
  internationalized
  name is written in its punycode form, ``xn--...``, which must decode and re-encode to itself);
* a name needs two labels or more, and its last label is never all digits or ``0x`` hex digits
  (``127.1``, ``2130706433``, ``0x7f.0.0.1`` and ``0177.0.0.1`` are all read as an IPv4 address by
  ``inet_aton`` and the like, so none of them is a host name here);
* an address is public only when no special-purpose block of IANA contains it, an IPv4-mapped
  IPv6 address (``::ffff:a.b.c.d``) counting as the IPv4 address inside it; the rest of ``::/8``
  (IPv4-compatible ``::/96``, SIIT ``::ffff:0:0:0/96``) is refused whole.

``Refused.code`` is a closed word (``REASONS``); no text of the request ever reaches it.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Final

#: The closed refusal codes of a host, an authority or a request.
REASONS: Final = (
    "malformed",  # not a well-formed request or authority
    "method",  # a method other than CONNECT
    "userinfo",  # ``user@host``
    "ip_literal",  # an address (IPv4, IPv6, decimal, octal, hex forms), not a name
    "bad_host",  # a name that breaks the grammar
    "bad_port",  # a port that is missing, malformed or not the allowed one
    "host_not_allowed",  # a well-formed name that is not in the allow list
    "smuggling",  # a Content-Length or Transfer-Encoding header on a CONNECT
    "header_too_large",  # the head exceeds its cap
    "timeout",  # the head, the connect or the tunnel timed out
    "resolve_failed",  # the name does not resolve
    "address_refused",  # an address of the name is not public
    "connect_failed",  # the pinned address cannot be reached
    "cap_connections",  # the connection budget is spent
    "busy",  # too many tunnels at once
)

MAX_HOST: Final = 253
MAX_LABEL: Final = 63
_LABEL_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_NUMERIC_LAST: Final = re.compile(r"[0-9]+|0x[0-9a-f]*", re.ASCII)
_PORT_RE: Final = re.compile(r"[1-9][0-9]{0,4}", re.ASCII)
#: Names that are local by convention; the resolution check would refuse them too.
_LOCAL_SUFFIXES: Final = (".local", ".localhost", ".internal", ".localdomain", ".home.arpa")


class Refused(ValueError):
    """``code`` is one of ``REASONS``; the message is a fixed phrase, never request text."""

    def __init__(self, code: str) -> None:
        assert code in REASONS
        super().__init__(code)
        self.code = code


def normalize_host(text: object) -> str:
    """The lower-case ASCII form of a host name, or ``Refused``."""
    if not isinstance(text, str) or not text:
        raise Refused("bad_host")
    if not text.isascii():
        raise Refused("bad_host")
    if "@" in text:
        raise Refused("userinfo")
    if ":" in text or "[" in text or "]" in text:
        raise Refused("ip_literal")
    host = text.lower()
    if len(host) > MAX_HOST:
        raise Refused("bad_host")
    labels = host.split(".")
    if len(labels) < 2 or host in ("localhost",) or host.endswith(_LOCAL_SUFFIXES):
        raise Refused("bad_host")
    for label in labels:
        if _LABEL_RE.fullmatch(label) is None:
            raise Refused("bad_host")
        if label.startswith("xn--") or label[2:4] == "--":
            if not _punycode_ok(label):
                raise Refused("bad_host")
    if _NUMERIC_LAST.fullmatch(labels[-1]) is not None:
        raise Refused("ip_literal")
    return host


def _punycode_ok(label: str) -> bool:
    """An ``xn--`` label decodes and re-encodes to itself and decodes to a non-ASCII name."""
    if not label.startswith("xn--") or len(label) == 4:
        return False
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
        again = decoded.encode("punycode").decode("ascii")
    except (UnicodeError, ValueError):
        return False
    letters = all(c.isalnum() or c == "-" for c in decoded)  # no control or format character
    return again == label[4:] and not decoded.isascii() and letters


def normalize_allow_entry(text: object) -> str:
    """One ``install_allow_hosts`` entry: a host name exactly as ``normalize_host``. Refused
    entries name why through ``Refused.code``."""
    return normalize_host(text)


def parse_authority(text: str, allowed_port: int = 443) -> tuple[str, int]:
    """``host:port`` of a ``CONNECT`` request line: the normalized host and the port, which must
    be ``allowed_port`` and written without a leading zero. ``Refused`` otherwise."""
    if not text.isascii() or not text or len(text) > MAX_HOST + 6:
        raise Refused("malformed")
    if "@" in text:
        raise Refused("userinfo")
    if text.startswith("["):
        raise Refused("ip_literal")
    host, sep, port = text.rpartition(":")
    if not sep:
        raise Refused("bad_port")
    if ":" in host:
        raise Refused("ip_literal")  # an unbracketed IPv6 literal
    name = normalize_host(host)
    if _PORT_RE.fullmatch(port) is None or int(port) > 65535 or int(port) != allowed_port:
        raise Refused("bad_port")
    return name, int(port)


def _nets(*blocks: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return tuple(ipaddress.ip_network(b) for b in blocks)


#: The IANA special-purpose blocks (and multicast and reserved space) that are never a public
#: destination. Listed by hand, not left to ``ipaddress.is_global``, whose answers differ between
#: Python releases.
_DENY: Final = _nets(
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "255.255.255.255/32",
    "::/8", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20", "5f00::/16", "fc00::/7",
    "fe80::/10", "fec0::/10", "ff00::/8",
)  # fmt: skip


def address_is_public(text: str) -> bool:
    """Whether ``text`` is an IPv4 or IPv6 address outside every blocked range. Anything that is
    not an address, an IPv6 zone id and an IPv4-mapped form that hides a blocked address are
    refused."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # judge the address inside the mapping
    if any(ip.version == net.version and ip in net for net in _DENY):
        return False
    return ip.is_global and not ip.is_multicast


__all__ = [
    "REASONS",
    "Refused",
    "address_is_public",
    "normalize_allow_entry",
    "normalize_host",
    "parse_authority",
]
