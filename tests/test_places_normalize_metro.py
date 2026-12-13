"""_normalize_metro keeps its exact behavior across a regex rewrite (CodeQL py/polynomial-redos)."""

from __future__ import annotations

import pytest

from kestrel.ingest.places import _normalize_metro

CASES = [
    ("Portland metro area, ME", (["portland"], "ME", True)),
    ("portland-lewiston-auburn, me", (["portland", "lewiston", "auburn"], "ME", False)),
    ("Boston MSA", (["boston"], None, True)),
    (
        "new york-newark-jersey city, ny-nj-pa",
        (["new york", "newark", "jersey city"], "NY-NJ-PA", False),
    ),
    ("Austin TX", (["austin tx"], None, False)),
    ("austin  tx", (["austin tx"], None, False)),
    ("  Denver ,  CO ", (["denver"], "CO", False)),
    ("Seattle metropolitan statistical area", (["seattle"], None, True)),
    ("springfield area", (["springfield"], None, True)),
    ("metro", (["metro"], None, False)),
    ("Chicago, IL metropolitan area", (["chicago"], "IL", True)),
    (
        "tampa-st. petersburg-clearwater metro, fl",
        (["tampa", "st. petersburg", "clearwater"], "FL", True),
    ),
    ("bend", (["bend"], None, False)),
    ("ab", (["ab"], None, False)),
    ("portland me", (["portland me"], None, False)),
    ("Portland, me metro", (["portland"], "ME", True)),
    ("xxxxx ab-ab-", (["xxxxx ab", "ab"], None, False)),
]


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_normalize_metro_behavior_is_unchanged(text, expected):
    assert _normalize_metro(text) == expected
