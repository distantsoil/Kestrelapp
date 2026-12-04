"""#305: when a file and pasted text arrive together, the server reads the one the page names in
`source` and ignores the other; with both and no field it refuses in plain words, never guessing.
The page sets the field from what it shows (kestrel/web/static/js/import-source.js)."""

from __future__ import annotations

from tests.test_onboarding import _app

_FILE_TEXT = "Pat File\n## Experience\n- From the file.\n"
_PASTED = "Sam Pasted\n## Experience\n- From the paste.\n"
_FILE = {"file": ("cv.txt", _FILE_TEXT.encode(), "text/plain")}


def _read(**data):
    return _app().post("/api/documents/import/read", data=data, files=_FILE).text


def test_source_paste_reads_the_pasted_text_and_ignores_the_file():
    html = _read(text=_PASTED, source="paste")
    assert "From the paste." in html and "From the file." not in html
    assert "cv.txt" not in html


def test_source_file_reads_the_file_and_ignores_the_pasted_text():
    html = _read(text=_PASTED, source="file")
    assert "From the file." in html and "From the paste." not in html


def test_both_without_a_source_is_refused_in_plain_words():
    html = _read(text=_PASTED)
    assert "You added both a file and pasted text" in html
    assert "From the file." not in html and "From the paste." not in html


def test_a_file_alone_or_text_alone_needs_no_source_field():
    c = _app()
    assert "From the file." in c.post("/api/documents/import/read", files=_FILE).text
    assert "From the paste." in c.post("/api/documents/import/read", data={"text": _PASTED}).text
