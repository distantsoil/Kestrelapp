"""Count how many of the employers behind your own roles have a careers page Kestrel can read
(issue #219, D-SRC-661). Takes a COPY of the data file, opens it read-only and prints counts only,
never an employer name or an address.

    python scripts/careers_page_report.py path/to/copy-of-kestrel.db

It sends at most two requests per employer (robots.txt, then the page), 200 employers at most,
one request a second across all sites (about 400 seconds in all), and nothing about you. See
kestrel/ingest/careers_measure.py for the four outcomes."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from kestrel.config import get_settings
from kestrel.ingest import careers_measure as cm


async def run(addresses: list[str]) -> list[cm.Outcome]:
    s = get_settings().ingest
    async with cm.make_client(s.user_agent, s.request_timeout_s) as client:
        return await cm.measure(addresses, client)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python scripts/careers_page_report.py <copy of the data file>")
        return 2
    path = Path(argv[1])
    if not path.is_file():
        print(f"not a file: {path}")
        return 2
    addresses = cm.addresses_from_file(path)
    if not addresses:
        print("no employer with a stored role address")
        return 0
    for line in cm.summary(asyncio.run(run(addresses))):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
