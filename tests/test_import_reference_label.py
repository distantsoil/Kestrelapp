"""D-IMPORT-16: the review says in words that bullets were split. (The error label is typed, not
matched on words: see the reference tests in test_import_by_reference.py.)"""

from __future__ import annotations


def test_the_review_says_in_words_that_bullets_were_split():
    import asyncio
    import json

    from kestrel.docs.imports import SPLIT_BULLETS_NOTE, propose_import
    from tests.test_import_by_reference import RESUME, ROLE1, ROLE2, _Fake

    bad = json.loads(json.dumps(ROLE1))
    bad["bullets"] = [{"key": "both", "lines": [11, 12], "optional": False, "tags": []}]
    prop = asyncio.run(propose_import(_Fake(roles=(bad, ROLE2)), RESUME, source_format="md"))
    assert prop.flags.split_bullets_note == SPLIT_BULLETS_NOTE
    assert SPLIT_BULLETS_NOTE == ("Some bullets were split because they were not next to each "
                                  "other. Check them below.")
