"""The list of dialogs the crawl and the Tab check cover is complete (issues 309 and 311,
D-TEST-37902): every modal dialog in the templates, with the ids the routes give it, has a case in
tests/_dialog_cases.py. A new dialog without one fails here."""

from __future__ import annotations

from collections import Counter

import pytest

from tests._dialog_cases import CASES, NOT_MODAL, ROOT, template_dialogs

TEMPLATES = ROOT / "kestrel" / "web" / "templates"
PAGES = ROOT / "kestrel" / "web" / "pages"


def test_every_dialog_in_the_templates_has_a_case():
    found, loose = template_dialogs(TEMPLATES, PAGES)
    covered = Counter(c.source for c in CASES.values())
    missing = {d: n - covered[d] for d, n in found.items() if covered[d] < n}
    assert not missing, f"no case in tests/_dialog_cases.py opens these dialogs: {missing}"
    gone = set(covered) - set(found)
    assert not gone, f"cases for dialogs that are gone: {gone}"
    assert loose == NOT_MODAL, "a role=dialog without aria-modal=true: is it really not modal?"


def test_the_dialogs_the_issues_name_are_covered():
    named = {"run-now", "score-again", "run-now-consent", "score-again-consent",
             "import-consent", "assess-consent", "suggest-consent", "restore", "clear-everything"}
    assert named <= set(CASES)


@pytest.mark.parametrize("html, expected", [
    ('<dialog class="x" data-testid="new-one">', '[data-testid="new-one"]'),
    ('<div class="k-modal" id="new-two" role="dialog" aria-modal="true">', '[id="new-two"]'),
    ("{% call ui.modal('new-three', 'Title') %}{% endcall %}", '[id="new-three"]'),
    ("{% call modal('new-' ~ row.id, 'Title') %}{% endcall %}", '[id^="new-"]'),
    ("{% call ui.slide_over('new-five', 'Title') %}{% endcall %}", '[id="new-five"]'),
    ("{% call ui.modal(dialog_id, 'Title') %}{% endcall %}", '[id="from-a-route"]'),
])
def test_a_new_dialog_in_any_form_is_found(tmp_path, html, expected):
    (tmp_path / "page.html").write_text(html, encoding="utf-8")
    (tmp_path / "route.py").write_text('ctx = {"dialog_id": "from-a-route"}\n', encoding="utf-8")
    found, _loose = template_dialogs(tmp_path, tmp_path)
    assert found == Counter({("page.html", expected): 1})


def test_a_dialog_in_a_comment_or_one_that_is_not_modal_needs_no_case(tmp_path):
    (tmp_path / "page.html").write_text(
        '{# <dialog id="gone"> #}<div id="panel" role="dialog" aria-modal="false">',
        encoding="utf-8")
    found, loose = template_dialogs(tmp_path, tmp_path)
    assert not found and loose == {("page.html", '[id="panel"]')}
