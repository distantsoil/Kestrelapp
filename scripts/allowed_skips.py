"""The tests each system may skip (#328, D-GATE-37701).

    python scripts/allowed_skips.py REPORT.xml ...          print the difference, change nothing
    python scripts/allowed_skips.py --write REPORT.xml ...  update tests/allowed_skips.txt

REPORT.xml is a pytest junit report; the full gate leaves its own in .gate/. The list holds one
line per system, test and reason, so a new skip, or a skip for another reason, stops the full gate
(scripts/check.py). A listed test that ran is fine: machines differ, and running is the point.
shortcut: parameters are cut off, so one more skipped parameter of a listed test, for the listed
reason, is not seen; list the whole test id if that ever hides something.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

LIST = Path(__file__).resolve().parents[1] / "tests" / "allowed_skips.txt"
Skip = tuple[str, str]  # (test id without parameters, reason)


def _test_id(classname: str, name: str) -> str:
    """tests.test_a.TestB + test_c[x] -> tests/test_a.py::TestB::test_c. A file skipped as a whole
    has no classname, and its name is the module."""
    parts = (classname or name).split(".")
    at = next((i for i, part in enumerate(parts) if part.startswith("test_")), len(parts) - 1)
    path = "/".join(parts[:at + 1]) + ".py"
    return "::".join([path, *parts[at + 1:], name.split("[", 1)[0]]) if classname else path


def read_report(path: Path) -> tuple[set[Skip], set[str]]:
    """(the skipped tests, every test in the report). Left out of both: a
    *_browser.py test skipped only because no browser was asked for, which the gate's browser
    stage runs."""
    skipped: set[Skip] = set()
    seen: set[str] = set()
    for case in ET.fromstring(path.read_text(encoding="utf-8")).iter("testcase"):
        test = _test_id(case.get("classname", ""), case.get("name", ""))
        skip = case.find("skipped")
        reason = "" if skip is None else " ".join(
            (skip.get("message") or "").split()) or "no reason given"
        if "KESTREL_LIVE_BROWSER" in reason and "_browser.py" in test:
            continue
        seen.add(test)
        if reason:
            skipped.add((test, reason))
    return skipped, seen


def read_list() -> set[tuple[str, str, str]]:
    """Every (system, test, reason) of the list; a malformed line raises ValueError."""
    entries = set()
    for line in LIST.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            system, test, reason = line.split(" | ", 2)
            entries.add((system, test, reason))
    return entries


def difference(reports: list[Path], system: str = sys.platform) -> tuple[set[Skip], set[Skip]]:
    """(skips the list does not have, listed skips of tests that are in the reports and did not
    skip for that reason)."""
    skipped: set[Skip] = set()
    seen: set[str] = set()
    for report in reports:
        some, tests = read_report(report)
        skipped |= some
        seen |= tests
    listed = {(test, reason) for name, test, reason in read_list() if name == system}
    return skipped - listed, {s for s in listed - skipped if s[0] in seen}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reports", nargs="+", type=Path, metavar="REPORT.xml")
    parser.add_argument("--write", action="store_true", help="update the list")
    parser.add_argument("--os", default=sys.platform, dest="system",
                        help="the system the reports come from: darwin, win32 or linux")
    args = parser.parse_args(argv)
    new, old = difference(args.reports, args.system)
    replaced = {s for s in old if s[0] in {test for test, _reason in new}}
    for sign, skips in (("+", new), ("-", replaced)):
        for test, reason in sorted(skips):
            print(f"{sign} {test} | {reason}")
    for test, reason in sorted(old - replaced):
        print(f"  ran here, so its line stays only if another machine skips it: {test} | {reason}")
    if not new:
        print(f"Every skip is listed for {args.system}.")
        return 0
    if not args.write:
        print("Nothing written; add --write to update tests/allowed_skips.txt.")
        return 1
    entries = read_list() - {(args.system, *s) for s in replaced}
    entries |= {(args.system, *s) for s in new}
    head = [ln for ln in LIST.read_text(encoding="utf-8").splitlines() if ln.startswith("#")]
    LIST.write_text("\n".join([*head, *sorted(" | ".join(e) for e in entries)]) + "\n",
                    encoding="utf-8", newline="\n")
    print(f"Wrote {LIST}. Commit it with a message line that names tests/allowed_skips.txt and a "
          "decision ID.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
