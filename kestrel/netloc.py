"""Where a model server address points: this computer, the local network, or the internet.

One classifier for every surface (consent, Hosted mode, labels, doctor). The address decides, never
a flag a settings file or a restored backup could carry (D-LLM-15). It uses NO DNS and no network:
only a LITERAL address decides.

- this computer: the name `localhost`, 127.0.0.0/8, ::1 (and IPv4-mapped 127.x).
- local network: literal RFC 1918 (10/8, 172.16/12, 192.168/16), IPv6 unique-local fc00::/7 and
  IPv6 link-local fe80::/10 addresses.
- internet: everything else, including EVERY other host name and every `*.local` name. A name can
  point anywhere and can change between a check and the connection, so a name is online.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from urllib.parse import urlsplit

THIS_COMPUTER = "this_computer"
LOCAL_NETWORK = "local_network"
INTERNET = "internet"
_RANK = {THIS_COMPUTER: 0, LOCAL_NETWORK: 1, INTERNET: 2}


def _host(url: str) -> str | None:
    """The lowercase host of URL exactly as a connection would use it: no character removed
    (a trailing dot or a '%' after an IPv4 literal makes it a name a resolver looks up)."""
    text = (url or "").strip()
    if not text:
        return None
    if "://" not in text and "[" not in text and text.count(":") > 1:
        return text.lower()  # an unbracketed IPv6 literal, its zone kept for ip_address
    if "://" not in text:
        text = "//" + text
    try:
        host = urlsplit(text).hostname
    except ValueError:
        return None
    return host.lower() if host else None


_SHOWN_MAX = 253
_SHOWN_EXTRA = frozenset(".-_")
_SHOWN_IPV6 = frozenset("0123456789abcdef:.")
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")


def _shown_ipv6(text: str) -> str | None:
    """TEXT, its zone dropped, when ipaddress accepts it as a strict IPv6 literal and every
    character is a hex digit, ':' or '.'; otherwise None."""
    addr = text.split("%", 1)[0].lower()
    try:
        ipaddress.IPv6Address(addr)
    except ValueError:
        return None
    return addr if addr and set(addr) <= _SHOWN_IPV6 else None


def host_of(url: str) -> str | None:
    """The lowercase host of URL for SHOWING a person (a bare host or an unbracketed IPv6
    literal is accepted; a trailing dot and an IPv6 zone are dropped). Never classify by it:
    classify_url reads the host as the connection would.

    The input is hostile (D-DIAG-713): the authority ends at the first '/', '?', '#' or
    backslash, the user info before the last '@' and the port are dropped, and the host is
    returned only when every character is an allowed host character (letters, digits, '.', '-',
    '_') or it is a strict IPv6 literal. Anything else is None, never the input with parts
    filtered out."""
    if not isinstance(url, str):
        return None
    text = url.strip()
    head, sep, rest = text.partition("://")
    if sep and head[:1].isascii() and head[:1].isalpha() and set(head) <= _SCHEME_CHARS:
        text = rest
    elif text.startswith("//"):
        text = text[2:]
    end = next((i for i, ch in enumerate(text) if ch in "/?#\\"), len(text))
    host = text[:end].rpartition("@")[2]
    if host.startswith("["):
        inner, closed, after = host[1:].partition("]")
        if not closed or (after and not after.startswith(":")):
            return None
        return _shown_ipv6(inner)
    if host.count(":") > 1:
        return _shown_ipv6(host)
    host = host.partition(":")[0].lower().rstrip(".")
    if not host or len(host) > _SHOWN_MAX or host.startswith("."):
        return None
    if not all(ch.isalnum() or ch in _SHOWN_EXTRA for ch in host):
        return None
    return host


_LOG_UNKNOWN = "unknown"
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
_AUTHORITY_END = re.compile(r"[/?#\\]")
_MAX_HOST = 253


def _log_ipv6(text: str) -> str:
    """TEXT as a strict IPv6 literal (its zone dropped), rebuilt by ipaddress, or the label."""
    try:
        return ipaddress.IPv6Address(text.split("%", 1)[0]).compressed
    except ValueError:
        return _LOG_UNKNOWN


def log_host(url: object) -> str:
    """What a log line may keep of an outbound address (D-DIAG-710, D-DIAG-712): the host name
    only, never the path, query, fragment, user info or port, any of which can carry a token or a
    private feed address. The input is hostile: the authority ends at the first '/', '?', '#' or
    backslash, the user info before the last '@' is dropped, and the host is returned only when
    every character is an allowed host character (letters, digits, '.', '-', '_') or it is a
    strict IPv6 literal rebuilt by ipaddress. Anything else, a non-string included, is the fixed
    label "unknown"; the input is never returned with parts filtered out."""
    if not isinstance(url, str):
        return _LOG_UNKNOWN
    text = url.strip()
    scheme = _SCHEME.match(text)
    if scheme:
        text = text[scheme.end():]
    elif text.startswith("//"):
        text = text[2:]
    authority = _AUTHORITY_END.split(text, 1)[0]
    host = authority.rsplit("@", 1)[-1]
    if host.startswith("["):
        inner, closed, _ = host[1:].partition("]")
        return _log_ipv6(inner) if closed else _LOG_UNKNOWN
    if host.count(":") > 1:
        return _log_ipv6(host)
    host = host.split(":", 1)[0].lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or len(host) > _MAX_HOST or host.startswith("."):
        return _LOG_UNKNOWN
    if not all(ch in ".-_" or ch.isalnum() for ch in host):
        return _LOG_UNKNOWN
    return host


def classify_ip(ip_text: str) -> str:
    """Where a STRICT IP literal points. Only an IPv6 literal may carry a %zone (ip_address takes
    it); any other text, an IPv4 literal with a '%' included, is a name: the internet."""
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return INTERNET
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return THIS_COMPUTER
    if isinstance(ip, ipaddress.IPv4Address):
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"):
            if ip in ipaddress.ip_network(net):
                return LOCAL_NETWORK
        return INTERNET
    if ip in ipaddress.ip_network("fc00::/7") or ip in ipaddress.ip_network("fe80::/10"):
        return LOCAL_NETWORK
    return INTERNET


def classify_host(host: str | None) -> str:
    if not host:
        return INTERNET
    host = host.lower()
    if host in ("localhost", "localhost."):  # the exact name, at most one trailing dot
        return THIS_COMPUTER
    try:
        ipaddress.ip_address(host)  # strict: a trailing dot or an IPv4 '%' is a name
    except ValueError:
        return INTERNET  # a host name: never looked up, so never trusted
    return classify_ip(host)


def _not_as_sent(text: str) -> bool:
    """Whether TEXT is not the address a request would be built from: whitespace around it, or
    any whitespace, control or format character inside it (httpx sends ' ' as %20 in the host,
    a name the resolver looks up). Settings drop the surrounding whitespace at their boundary
    (config.one_address); a value that still carries one was written past it."""
    if text != text.strip():
        return True
    return any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp")
               for ch in text)


def is_ip_literal(url: str) -> bool:
    """Whether URL's host, read as classify_url reads it, is a strict IP literal (an IPv6 one
    may carry its zone). A name, or a host with a trailing dot or a '%' after an IPv4 address,
    is not."""
    host = _host(url) if not _not_as_sent(url or "") else None
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def classify_url(url: str) -> str:
    """Where a call to URL goes. An empty URL (the in-process engine) stays on this computer.
    An address that is not exactly the text a request is built from is the internet (fail
    closed, D-VRAM-3 round 3), so the consent decision never judges another string."""
    text = url or ""
    if not text.strip():
        return THIS_COMPUTER
    if _not_as_sent(text):
        return INTERNET
    return classify_host(_host(text))


# Endings of names that never leave this computer or its network.
_LOCAL_NAMES = {"localhost", "localdomain", "local", "lan", "home", "internal", "arpa"}


def surely_online(url: str) -> bool:
    """Whether URL is plainly on the internet, for deciding what uses this computer's memory.
    classify_url calls everything it cannot place the internet, which is the careful answer for
    consent and the careless one here (D-LLM-39404): an address with no public meaning, a name
    with no dot or a local ending, and another spelling of an IP address ("127.1") are not."""
    if classify_url(url) != INTERNET or _not_as_sent(url):
        return False
    host = (_host(url) or "").rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        _, dot, ending = host.rpartition(".")
        return bool(dot) and not ending[:1].isdigit() and ending not in _LOCAL_NAMES


def label_for(location: str, host: str = "") -> str:
    """The plain words for where a model runs."""
    if location == THIS_COMPUTER:
        return "on this computer"
    if location == LOCAL_NETWORK:
        return f"on another computer on your network ({host})" if host else (
            "on another computer on your network")
    return "online"
