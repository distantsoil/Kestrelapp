"""Issue #72 / D-UI-229: on Profile > Documents the "Import a resume or capability statement" panel
sits inline in the LEFT column (.pf-dmain), directly under Optional sections, at every width
(including the stacked layout), not at the bottom of the page and not in a sheet."""

from __future__ import annotations

from html.parser import HTMLParser

from fastapi.testclient import TestClient

from tests import profile_seed

_VOID = {"meta", "link", "input", "br", "hr", "img", "source", "path", "circle", "rect", "line",
         "polyline", "use", "col", "area", "base", "wbr"}


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, dict]] = []
        self.parents: dict[str, list[tuple[str, str]]] = {}
        self.order: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        ident = a.get("id") or ""
        cls = a.get("class") or ""
        keys = [f"#{ident}"] if ident else []
        keys += [f".{c}" for c in cls.split()]
        for k in keys:
            self.parents[k] = [(t, (d.get("id") or "") and f"#{d['id']}" or d.get("class") or "")
                               for t, d in self.stack]
            self.order.append(k)
        if tag not in _VOID:
            self.stack.append((tag, a))

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        while self.stack:
            t, _ = self.stack.pop()
            if t == tag:
                break


def _documents_html() -> str:
    from kestrel.web.app import build_app

    profile_seed.seed()
    with TestClient(build_app(worker=False)) as c:
        return c.get("/documents").text


def test_import_panel_is_inline_in_the_left_column_right_after_optional_sections():
    html = _documents_html()
    tree = _Tree()
    tree.feed(html)
    chain = lambda key: [c for _t, c in tree.parents[key]]  # noqa: E731
    imp, opt = chain("#pf-import"), chain("#optional-sections")
    # Same parent as Optional sections: the left column (.pf-dmain) inside the grid.
    assert imp == opt and imp[-1] == "pf-dmain" and "pf-dgrid" in imp
    assert "pf-dprev" not in imp
    assert tree.order.index("#optional-sections") < tree.order.index("#pf-import")
    assert "#import-form" in tree.order and "#import-proposal" in tree.order
    # Nothing but the optional-sections block sits between them.
    assert html.index('id="optional-sections"') < html.index('id="pf-import"')
    assert html.index('id="pf-import"') < html.index('class="pf-dprev"')
