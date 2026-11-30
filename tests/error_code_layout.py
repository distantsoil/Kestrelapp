"""Browser helpers for #174 batch D: an error's code line sits under its sentence, unclipped.

Used by the page browser files that show a DAT or IMP code. `KESTREL_SHOT_DIR`, when set, saves a
screenshot of the page so the light, dark, narrow and wide deliverables come from the same run.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# The sentence box and the code box inside it, and whether anything in the box is cut off: the
# code's top is at or below the first line of the sentence, it is inside the box, the box does not
# scroll sideways, and the code's text is on one line.
_GEOMETRY_JS = """([boxSel, codeSel]) => {
  const box = document.querySelector(boxSel);
  if (!box) return null;
  const code = box.querySelector(codeSel);
  if (!code) return {code: null};
  const b = box.getBoundingClientRect(), c = code.getBoundingClientRect();
  const range = document.createRange();
  const first = Array.from(box.childNodes).find(n => n.nodeType === 3 && n.textContent.trim())
    || box.firstElementChild;
  range.selectNodeContents(first);
  const rects = Array.from(range.getClientRects());
  const sentenceTop = rects.length ? Math.min(...rects.map(r => r.top)) : b.top;
  const sentenceBottom = rects.length ? Math.max(...rects.map(r => r.bottom)) : b.top;
  return {code: code.textContent.trim(), codeTop: c.top, codeLeft: c.left, codeRight: c.right,
          codeBottom: c.bottom, codeLines: code.getClientRects().length,
          sentenceTop, sentenceBottom, boxLeft: b.left, boxRight: b.right,
          sideScroll: box.scrollWidth - box.clientWidth,
          pageScroll: document.documentElement.scrollWidth - document.documentElement.clientWidth};
}"""


def assert_code_under(page: Any, box_sel: str, code: str, code_sel: str = '[data-testid$="code"]'
                      ) -> None:
    """The box shows `Code <code>` below the first line of its sentence, with nothing clipped."""
    g = page.evaluate(_GEOMETRY_JS, [box_sel, code_sel])
    assert g is not None, f"no {box_sel} on the page"
    assert g["code"] == f"Code {code}", g
    assert g["codeTop"] >= g["sentenceBottom"] - 1, g  # its own line, under the whole sentence
    assert g["codeLeft"] >= g["boxLeft"] - 1 and g["codeRight"] <= g["boxRight"] + 1, g
    assert g["sideScroll"] <= 1 and g["pageScroll"] <= 1, g
    assert g["codeLines"] == 1, g


def shot(page: Any, name: str) -> None:
    """Save a full-page screenshot as <KESTREL_SHOT_DIR>/<name>.png when that is set."""
    folder = os.environ.get("KESTREL_SHOT_DIR")
    if not folder:
        return
    Path(folder).mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)
