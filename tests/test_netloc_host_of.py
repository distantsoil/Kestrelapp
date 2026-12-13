"""host_of, the host shown to a person (D-DIAG-713).

INVARIANT: host_of never returns any part of a URL's path, query, fragment or user info, for any
input; where it cannot find a host with confidence it returns None, the "no host" its callers
already handle. Invented values only; nothing reaches the network.
"""

from __future__ import annotations

import itertools

import pytest

from kestrel import netloc

SECRET = "invented-tok-91c2"


def _assert_only_a_host(value: object, out: object) -> None:
    assert out is None or isinstance(out, str), (value, out)
    if out is None:
        return
    assert out, (value, out)
    for ch in "/?#@\\":
        assert ch not in out, (value, out)
    assert SECRET not in out.lower(), (value, out)


def test_host_of_schemeless_many_colons_returns_only_the_host():
    """The reproduction: a schemeless URL whose query holds colons came back whole."""
    url = f"feeds.example.invalid/private/rss?token={SECRET}&since=10:00:00"
    out = netloc.host_of(url)
    _assert_only_a_host(url, out)
    assert out == "feeds.example.invalid"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (f"feeds.example.invalid/private/rss?token={SECRET}&since=10:00:00",
         "feeds.example.invalid"),
        (f"user:pa:{SECRET}@host.example/path?t=1", "host.example"),
        (f"host.example:8080:{SECRET}/p", None),
        (f"https://host.example;tok={SECRET}/p", None),
        (f"https://host.example%2F{SECRET}/p", None),
        (f"https://h.example\t{SECRET}/p", None),
        (f"https://[fe80::1%25{SECRET}]/p", "fe80::1"),
        (f"host.example/p?next=https://evil.example/{SECRET}", "host.example"),
        (f"a:b:c:{SECRET}", None),
        pytest.param("https://" + "a" * 5000 + f".example/{SECRET}", None, id="long-host"),
        (None, None),
        ("", None),
        ("   ", None),
    ],
)
def test_host_of_hostile_shapes(value, expected):
    out = netloc.host_of(value)
    _assert_only_a_host(value, out)
    assert out == expected


_HOSTS = [
    "host.example.invalid", "HOST.Example.invalid.", "127.0.0.1", "[::1]", "[fe80::1%25eth0]",
    "fe80::1", "bücher.example", "xn--bcher-kva.example", "a" * 300 + ".example", "",
]
_PREFIXES = ["https://", "http://", "HTTPS://", "feed://", "//", ""]
_USERINFO = ["", f"user:{SECRET}@", f"{SECRET}@", f"u:{SECRET}:x:y@", f"u%40x:{SECRET}@"]
_PORTS = ["", ":8443", ":"]
_TAILS = [
    "", f"/{SECRET}", f"/p?t={SECRET}", f"?t={SECRET}&since=10:00:00", f"#{SECRET}",
    f"/a:b:c/{SECRET}", f"\\{SECRET}", f";{SECRET}", f"%2F{SECRET}", f"\t{SECRET}",
    f" {SECRET}", f"/@{SECRET}:1:2", f"?u=a@{SECRET}#x:y", f"#frag:{SECRET}:1",
]


def test_host_of_never_returns_path_query_fragment_or_userinfo():
    """Every combination of host, scheme, user info, port and tail: the result is None or a
    host with no '/', '?', '#', '@' or backslash and no part of the invented token."""
    seen = 0
    for host, prefix, user, port, tail in itertools.product(
            _HOSTS, _PREFIXES, _USERINFO, _PORTS, _TAILS):
        if not (prefix or user or host or port):
            continue  # a tail alone, such as "\t" plus the token, is a bare host name itself
        value = f"{prefix}{user}{host}{port}{tail}"
        _assert_only_a_host(value, netloc.host_of(value))
        seen += 1
    assert seen == (len(_HOSTS) * len(_PREFIXES) * len(_USERINFO) * len(_PORTS) - 1) * len(_TAILS)


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("http://127.0.0.1.:11434", "127.0.0.1"),
        ("http://Box.Example.:8000/v1", "box.example"),
        ("http://192.168.2.25:8000/v1", "192.168.2.25"),
        ("http://localhost:11434/v1", "localhost"),
        ("http://LOCALHOST.:11434", "localhost"),
        ("http://[::1]:11434/v1", "::1"),
        ("http://[fd00::1]:8000/v1", "fd00::1"),
        ("http://[::ffff:127.0.0.1]:11434", "::ffff:127.0.0.1"),
        ("fe80::1%eth0", "fe80::1"),
        ("FD00::AB", "fd00::ab"),
        ("192.168.1.5:11434", "192.168.1.5"),
        ("box.example", "box.example"),
        ("http://user@box.example:8000/v1", "box.example"),
    ],
)
def test_host_of_keeps_the_host_it_showed_before(url, host):
    assert netloc.host_of(url) == host
