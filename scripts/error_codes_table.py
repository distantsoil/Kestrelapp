"""Write the error code help table and its JSON export from the registry (D-ERR-1, D-ERR-2).

    uv run python scripts/error_codes_table.py            # docs/guide/error-codes.md and .json
    uv run python scripts/error_codes_table.py OUT.md     # OUT.md and OUT.json instead

The JSON is what the website reads (#174 batch D5): the area names, then each code's public fields
only (code, area, title, what happened, what to do), never a class name, a path or a decision.
`tests/test_error_codes.py` fails when either committed file differs from the registry.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "docs" / "guide" / "error-codes.md"


def _row(entry) -> dict[str, str]:
    return {"code": entry.code, "area": entry.area, "title": entry.title,
            "what_happened": entry.meaning, "what_to_do": entry.fix}


def render_json() -> str:
    """The export: every live code in `AREAS` order, then the retired codes with the date each
    was retired."""
    from kestrel.error_codes import AREAS, CODES, RETIRED

    order = list(AREAS)
    live = sorted(CODES.values(), key=lambda e: (order.index(e.area), e.code))
    retired = [{**_row(RETIRED[c].entry), "retired": RETIRED[c].retired} for c in sorted(RETIRED)]
    data = {"areas": AREAS, "codes": [_row(e) for e in live], "retired": retired}
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    from kestrel.error_codes import render_table

    args = sys.argv[1:] if argv is None else argv
    target = Path(args[0]) if args else TABLE
    export = target.with_suffix(".json")
    target.write_text(render_table(), encoding="utf-8", newline="\n")
    export.write_text(render_json(), encoding="utf-8", newline="\n")
    print(f"wrote {target} and {export}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
