"""Build the bundled search-places data from public US Census Bureau files (issue 287).

Offline and reproducible: this script reads files you downloaded yourself and makes no network
call. The download URLs and the checksum of each input are in
``kestrel/resources/places/SOURCES.md``. Usage::

    python scripts/build_places.py <folder holding the four Census files> [--out <folder>]

Inputs (names as published by the Census Bureau):
  2024_Gaz_place_national.zip   2024 Gazetteer, places (name, state, interior point)
  2024_Gaz_zcta_national.zip    2024 Gazetteer, ZIP Code Tabulation Areas (interior point)
  sub-est2023.csv               Vintage 2023 population estimates for incorporated places
  list2_2023.xlsx               OMB 2023 CBSA delineation, principal cities
  pl94171/<xx>2020.pl.zip       OPTIONAL, one per state: the 2020 Census redistricting files, read
                                only for the count of each designated place (CDP_URL_PATTERN)

Where the Census Bureau publishes them (build time only; the app never visits these):
  https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_place_national.zip
  https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_zcta_national.zip
  https://www2.census.gov/programs-surveys/popest/datasets/2020-2023/cities/totals/sub-est2023.csv
  https://www2.census.gov/programs-surveys/metro-micro/geographies/reference-files/2023/delineation-files/list2_2023.xlsx

Outputs (default ``kestrel/resources/places``): ``places.csv``, ``zips.csv``, ``metros.csv``.
Output is sorted and written with fixed number formats, so the same inputs give the same bytes.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "kestrel" / "resources" / "places"
MIN_POPULATION = 1000  # keeps the file small; the smallest towns are rarely a useful search term

# THE CDP SEAM (D-SRC-663). A Census designated place (CDP) is a named community with no town
# government. The Gazetteer lists it with a point but no population, and the incorporated-place
# estimates leave it out, so its count comes from the 2020 Census redistricting summary files
# (PL 94-171), one zip per state. They sit in this folder inside the inputs folder. No folder
# means no CDPs: the build then gives the same bytes as before (the incorporated places only).
CDP_FOLDER = "pl94171"
CDP_URL_PATTERN = (
    "https://www2.census.gov/programs-surveys/decennial/2020/data/"
    "01-Redistricting_File--PL_94-171/<State name>/<two-letter code>2020.pl.zip")
_PLACE_LEVEL = "160"  # the summary level of a place in the Census geo files
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_SUFFIXES = (" city and borough", " municipality", " urban county", " consolidated government",
             " metropolitan government", " unified government", " city", " town", " village",
             " borough", " township", " plantation", " comunidad", " zona urbana",
             " municipio", " metro government", " cdp")
_CONSOLIDATED = ("consolidated government", "unified government", "metropolitan government",
                 "metro government", "urban county")

# A place's own interior point is the Census Bureau's, and for a city whose boundary takes in a
# lot of water or islands it can sit far from where people live. The reviewed case: San
# Francisco's gazetteer point is on the Farallon Islands, about 35 miles west of the city, so a
# search 25 miles around any 941xx ZIP never found it (round 1 review of issue 287). Each entry
# replaces the point of one place and says why; the check below fails the build if any other
# large place has the same defect, so a new vintage cannot bring it back unseen.
POINT_OVERRIDES: dict[tuple[str, str], tuple[float, float, str]] = {
    ("San Francisco", "CA"): (
        37.7793, -122.4193,
        "city and county boundary includes the Farallon Islands; point moved to the civic center",
    ),
}
LARGE_PLACE = 100_000  # people: a place this big must have a ZIP area close to its point
MAX_MILES_TO_ZIP = 15.0  # the largest gap on 2024 data once overridden is about 10 (Yuma, AZ)
_EARTH_RADIUS_MILES = 3958.8


def miles_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle miles between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * _EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(h)))


def far_from_any_zip(places, zips, limit: float = MAX_MILES_TO_ZIP) -> list[tuple[float, str]]:
    """(miles, 'Name, ST') for each place of LARGE_PLACE people or more whose point is more than
    `limit` miles from the nearest ZIP area point, farthest first. `places` rows are
    (name, state, lat, lon, pop) with lat and lon as numbers or text; `zips` rows are
    (zip, lat, lon)."""
    points = [(float(z[1]), float(z[2])) for z in zips]
    found = []
    for name, state, lat, lon, pop in places:
        if int(pop) < LARGE_PLACE:
            continue
        here = (float(lat), float(lon))
        gap = min(miles_between(here, z) for z in points if abs(z[0] - here[0]) < 3.0)
        if gap > limit:
            found.append((gap, f"{name}, {state}"))
    return sorted(found, reverse=True)


def short_name(full: str) -> str:
    """The name a job board takes, from a gazetteer name.

    'Exampleville city' -> 'Exampleville'. One legal-status suffix comes off ('Sample City city'
    -> 'Sample City'), after a trailing '(balance)', and so do ' CDP' and a leading 'Urban '
    ('Urban Exampleville CDP' -> 'Exampleville'). A combined or consolidated name keeps its first
    part: before a slash or comma ('Exampleville/Sample County metro government', 'Exampleville,
    Sample County') and before a hyphen when the name is a city-county government
    ('Exampleville-Sample County unified government (balance)' -> 'Exampleville'). A hyphen in an
    ordinary name stays ('Winston-Salem city')."""
    name = full.split("/")[0].split(",")[0].strip()
    consolidated = any(c in full.lower() for c in _CONSOLIDATED) or name.lower().endswith(" county")
    if name.lower().endswith(" (balance)"):
        name = name[: -len(" (balance)")].strip()
    for suffix in _SUFFIXES:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)].strip()
            break
    if consolidated and "-" in name:
        name = name.split("-")[0].strip()
    if name.startswith("Urban ") and len(name) > len("Urban "):
        name = name[len("Urban "):].strip()
    return name


def _read_zip_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        member = next(n for n in archive.namelist() if n.lower().endswith(".txt"))
        return archive.read(member).decode("utf-8-sig", errors="replace")


def _tsv(text: str) -> list[dict[str, str]]:
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    header = [h.strip() for h in next(reader)]
    return [dict(zip(header, (c.strip() for c in row), strict=False)) for row in reader if row]


def read_xlsx_rows(path: Path) -> list[list[str]]:
    """The first sheet of an .xlsx as rows of strings (stdlib only; shared strings resolved)."""
    with zipfile.ZipFile(path) as archive:
        shared: list[str] = []
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))  # noqa: S314  a Census file you chose to download
        for item in root.findall("m:si", _NS):
            shared.append("".join(t.text or "" for t in item.iter(f"{{{_NS['m']}}}t")))
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))  # noqa: S314
    rows: list[list[str]] = []
    for row in sheet.iter(f"{{{_NS['m']}}}row"):
        cells: dict[int, str] = {}
        for cell in row.findall("m:c", _NS):
            ref = re.match(r"([A-Z]+)", cell.get("r", ""))
            if not ref:
                continue
            col = 0
            for ch in ref.group(1):
                col = col * 26 + ord(ch) - 64
            value = cell.find("m:v", _NS)
            text = "" if value is None else (value.text or "")
            if cell.get("t") == "s" and text:
                text = shared[int(text)]
            cells[col - 1] = text.strip()
        rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return rows


def cdp_population(inputs: Path) -> dict[str, int]:
    """GEOID (state plus place code) to the 2020 Census count, for every place in the state files
    under ``inputs/CDP_FOLDER``; an empty dict when the folder is absent. The one place the CDP
    source is chosen: a different source changes this function and nothing else."""
    folder = inputs / CDP_FOLDER
    if not folder.is_dir():
        return {}
    counts: dict[str, int] = {}
    for path in sorted(folder.glob("*2020.pl.zip")):
        try:
            counts.update(_state_counts(path))
        except (KeyError, StopIteration, ValueError, IndexError, zipfile.BadZipFile):
            raise SystemExit(
                f"{path.name}: not a usable 2020 Census state file (it needs one geo member and "
                "one first-table member); download it again") from None
    return counts


def _state_counts(path: Path) -> dict[str, int]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        geo = next(n for n in names if n.lower().endswith("geo2020.pl"))
        table = next(n for n in names if n.lower().endswith("000012020.pl"))
        by_record: dict[str, str] = {}
        for line in archive.read(geo).decode("latin-1").splitlines():
            fields = line.split("|")
            if fields[2] == _PLACE_LEVEL:
                by_record[fields[7]] = fields[9]
        found: dict[str, int] = {}
        for line in archive.read(table).decode("latin-1").splitlines():
            fields = line.split("|")
            if fields[4] in by_record:
                found[by_record[fields[4]]] = int(fields[5])
    if not found:
        raise ValueError("no place rows")
    return found


def build(inputs: Path, out: Path) -> dict[str, int]:
    pops: dict[str, int] = {}
    with (inputs / "sub-est2023.csv").open(encoding="latin-1", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["SUMLEV"] == "162":  # incorporated place
                pops[row["STATE"] + row["PLACE"]] = int(row["POPESTIMATE2023"])

    for geoid, count in cdp_population(inputs).items():
        pops.setdefault(geoid, count)  # an incorporated estimate is never replaced

    # One row per (name, state): the lookup is by name and state. An incorporated place always
    # keeps the name over a designated place (a CDP adds, never replaces), whatever their sizes and
    # whichever the file lists first; between two of one kind the larger keeps it. Each CDP that
    # loses is counted and reported, never dropped silently (item 117).
    chosen: dict[tuple[str, str], tuple[tuple[int, int], tuple[str, str, str, str, int], str]] = {}
    geoid_to_key: dict[str, tuple[str, str]] = {}
    dropped_cdps = 0
    for row in _tsv(_read_zip_text(inputs / "2024_Gaz_place_national.zip")):
        pop = pops.get(row["GEOID"])
        if pop is None or pop < MIN_POPULATION:
            continue
        name, state = short_name(row["NAME"]), row["USPS"]
        lat, lon = float(row["INTPTLAT"]), float(row["INTPTLONG"])
        if (name, state) in POINT_OVERRIDES:
            lat, lon, _why = POINT_OVERRIDES[(name, state)]
        rank = (0 if row["NAME"].lower().endswith(" cdp") else 1, pop)
        key = (name, state)
        if key in chosen:
            held = chosen[key]
            dropped_cdps += min(rank, held[0])[0] == 0
            if rank <= held[0]:
                continue
            del geoid_to_key[held[2]]
        chosen[key] = (rank, (name, state, f"{lat:.4f}", f"{lon:.4f}", pop), row["GEOID"])
        geoid_to_key[row["GEOID"]] = key
    places = [entry[1] for entry in chosen.values()]
    places.sort(key=lambda p: (p[1], p[0]))

    zips = sorted(
        (row["GEOID"], f"{float(row['INTPTLAT']):.4f}", f"{float(row['INTPTLONG']):.4f}")
        for row in _tsv(_read_zip_text(inputs / "2024_Gaz_zcta_national.zip"))
        if re.fullmatch(r"\d{5}", row["GEOID"])
    )

    far = far_from_any_zip(places, zips)
    if far:
        raise SystemExit("A place of 100,000 or more is far from every ZIP area (its point may be "
                         "on water): add it to POINT_OVERRIDES. " + "; ".join(
                             f"{n} {m:.1f} miles" for m, n in far))

    rows = read_xlsx_rows(inputs / "list2_2023.xlsx")
    head = next(i for i, r in enumerate(rows) if r and r[0] == "CBSA Code")
    columns = {name: i for i, name in enumerate(rows[head])}
    metros: dict[str, dict] = {}
    for r in rows[head + 1:]:
        if len(r) <= columns["FIPS Place Code"] or not r[0].isdigit():
            continue
        entry = metros.setdefault(r[0], {
            "title": r[columns["CBSA Title"]],
            "kind": "metro" if r[columns["Metropolitan/Micropolitan Statistical Area"]]
            .startswith("Metropolitan") else "micro",
            "principal": [],
        })
        key = geoid_to_key.get(r[columns["FIPS State Code"]] + r[columns["FIPS Place Code"]])
        if key and key not in entry["principal"]:
            entry["principal"].append(key)

    out.mkdir(parents=True, exist_ok=True)
    _write(out / "places.csv", ["name", "state", "lat", "lon", "pop"], places)
    _write(out / "zips.csv", ["zip", "lat", "lon"], zips)
    _write(out / "metros.csv", ["cbsa", "title", "kind", "principal"], [
        (code, m["title"], m["kind"], "|".join(f"{n}, {s}" for n, s in m["principal"]))
        for code, m in sorted(metros.items())
    ])
    return {"places": len(places), "zips": len(zips), "metros": len(metros),
            "cdp_dropped": dropped_cdps}


def _write(path: Path, header: list[str], rows: list) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    counts = build(args.inputs, args.out)
    sys.stdout.write(f"Wrote {counts['places']} places, {counts['zips']} ZIPs and "
                     f"{counts['metros']} metro areas to {args.out}\n")
    dropped = counts["cdp_dropped"]
    sys.stdout.write(f"{dropped} designated place{'' if dropped == 1 else 's'} dropped because "
                     "an incorporated place or a larger designated place has the same name and "
                     "state\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
