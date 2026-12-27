"""The places build script and the bundled tables (issue 287, D-SRC-654). The script runs here on
tiny invented Census-shaped inputs; the real Census files are never read or fetched."""

from __future__ import annotations

import importlib.util
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "build_places", Path(__file__).resolve().parents[1] / "scripts" / "build_places.py")
build_places = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_places)

_PLACE = ("USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI"
          "\tINTPTLAT\tINTPTLONG\n"
          "ZZ\t9900100\t0\tExampleville city\t25\tA\t1\t1\t1\t1\t40.12346\t-90.12346\n"
          "ZZ\t9900200\t0\tTinytown town\t43\tA\t1\t1\t1\t1\t40.5\t-90.5\n"
          "ZZ\t9900300\t0\tSample CDP\t57\tS\t1\t1\t1\t1\t41.0\t-91.0\n")
_ZCTA = ("GEOID\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG\n"
         "99001\t1\t1\t1\t1\t40.1\t-90.1\n"
         "9900\t1\t1\t1\t1\t40.1\t-90.1\n")
_POP = ("SUMLEV,STATE,COUNTY,PLACE,COUSUB,CONCIT,PRIMGEO_FLAG,FUNCSTAT,NAME,STNAME,"
        "ESTIMATESBASE2020,POPESTIMATE2020,POPESTIMATE2021,POPESTIMATE2022,POPESTIMATE2023\n"
        "162,99,000,00100,00000,00000,0,A,Exampleville city,Zedland,1,1,1,1,5000\n"
        "162,99,000,00200,00000,00000,0,A,Tinytown town,Zedland,1,1,1,1,300\n")


def _zip(path: Path, name: str, text: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, text)


def _xlsx(path: Path, rows: list[list[str]]) -> None:
    strings = sorted({c for r in rows for c in r})
    sst = "".join(f"<si><t>{s}</t></si>" for s in strings)
    body = ""
    for i, row in enumerate(rows, start=1):
        cells = "".join(
            f'<c r="{"ABCDEFGH"[j]}{i}" t="s"><v>{strings.index(c)}</v></c>'
            for j, c in enumerate(row) if c)
        body += f'<row r="{i}">{cells}</row>'
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{ns}">{sst}</sst>')
        archive.writestr("xl/worksheets/sheet1.xml",
                         f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>')


@pytest.fixture
def inputs(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    _zip(src / "2024_Gaz_place_national.zip", "g.txt", _PLACE)
    _zip(src / "2024_Gaz_zcta_national.zip", "z.txt", _ZCTA)
    (src / "sub-est2023.csv").write_text(_POP, encoding="utf-8")
    _xlsx(src / "list2_2023.xlsx", [
        ["Table with a title"],
        ["CBSA Code", "CBSA Title", "Metropolitan/Micropolitan Statistical Area",
         "Principal City Name", "FIPS State Code", "FIPS Place Code"],
        ["12345", "Exampleville, ZZ", "Metropolitan Statistical Area", "Exampleville",
         "99", "00100"],
        ["12345", "Exampleville, ZZ", "Metropolitan Statistical Area", "Elsewhere",
         "99", "00999"],
    ])
    return src


def test_the_build_keeps_big_places_and_real_zips_and_reads_the_metro(inputs, tmp_path):
    out = tmp_path / "out"
    counts = build_places.build(inputs, out)
    assert counts == {"places": 1, "zips": 1, "metros": 1, "cdp_dropped": 0}
    assert (out / "places.csv").read_text().splitlines() == [
        "name,state,lat,lon,pop", "Exampleville,ZZ,40.1235,-90.1235,5000"]
    assert (out / "zips.csv").read_text().splitlines() == ["zip,lat,lon", "99001,40.1000,-90.1000"]
    assert (out / "metros.csv").read_text().splitlines() == [
        "cbsa,title,kind,principal", '12345,"Exampleville, ZZ",metro,"Exampleville, ZZ"']


def test_the_same_inputs_give_the_same_bytes(inputs, tmp_path):
    build_places.build(inputs, tmp_path / "a")
    build_places.build(inputs, tmp_path / "b")
    for name in ("places.csv", "zips.csv", "metros.csv"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


@pytest.mark.parametrize("raw, short", [
    ("Exampleville city", "Exampleville"),
    ("Sample City city", "Sample City"),
    ("Exampleville/Sample County metro government", "Exampleville"),
    ("Sample (balance)", "Sample"),
    ("Hyphen-Name town", "Hyphen-Name"),
    ("City", "City"),
])
def test_short_name(raw, short):
    assert build_places.short_name(raw) == short


def test_the_bundled_tables_are_small_and_documented():
    folder = files("kestrel.resources").joinpath("places")
    sizes = {n: len(folder.joinpath(n).read_bytes())
             for n in ("places.csv", "zips.csv", "metros.csv")}
    assert sum(sizes.values()) < 2_000_000, sizes  # a few MB at most (issue 287)
    notes = folder.joinpath("SOURCES.md").read_text(encoding="utf-8")
    for name in sizes:
        assert name in notes
    assert "public domain" in notes
    assert "—" not in notes  # no em dashes


def test_the_size_note_states_the_sizes_and_rows_that_ship():
    """D-TEST-37901: the note said 1.2 MB after the designated places had made it 1.4 MB."""
    folder = files("kestrel.resources").joinpath("places")
    notes = folder.joinpath("SOURCES.md").read_text(encoding="utf-8")
    total = 0
    for name in ("places.csv", "zips.csv", "metros.csv"):
        data = folder.joinpath(name).read_bytes().replace(b"\r\n", b"\n")
        total += len(data)
        row = next(line for line in notes.splitlines() if line.startswith(f"| `{name}` |"))
        assert f"| {data.count(b'\n') - 1:,} " in row, row
        assert f"| {len(data) / 1000:.0f} KB |" in row, row
    assert f"Total {total:,} bytes (about {total / 1e6:.1f} MB) on disk" in notes


# ---- round 1 review: points, names (D-SRC-657) ---------------------------------------------

def _rows(name):
    import csv

    text = files("kestrel.resources").joinpath("places").joinpath(name).read_text(encoding="utf-8")
    return list(csv.DictReader(text.splitlines()))


@pytest.mark.parametrize("raw, short", [
    ("Urban Exampleville CDP", "Exampleville"),
    ("Sampleton CDP", "Sampleton"),
    ("Urbana city", "Urbana"),  # 'Urban' is a prefix only with a space after it
    ("Exampleville-Sample County unified government (balance)", "Exampleville"),
    ("Exampleville-Sample County consolidated government (balance)", "Exampleville"),
    ("Exampleville-Sample urban county", "Exampleville"),
    ("Exampleville-Sample County", "Exampleville"),
    ("Exampleville/Sample County metropolitan government (balance)", "Exampleville"),
    ("Exampleville, Sample County metropolitan government (balance)", "Exampleville"),
    ("Exampleville, Village of Islands village", "Exampleville"),
    ("Winston-Exampleton city", "Winston-Exampleton"),  # an ordinary hyphen stays
    ("Exampleville town", "Exampleville"),
    ("Exampleville (balance)", "Exampleville"),
    ("Exampleville city (balance)", "Exampleville"),
])
def test_short_name_gives_the_name_a_job_board_takes(raw, short):
    assert build_places.short_name(raw) == short


def test_no_bundled_name_carries_a_status_word_a_board_would_not_take():
    import re

    for row in _rows("places.csv"):
        name = row["name"]
        assert not re.search(r"\bCDP\b|^Urban |\(balance\)|,|/", name), name
    names = {r["name"] for r in _rows("places.csv") if r["state"] == "HI"}
    assert "Honolulu" in names and "Urban Honolulu CDP" not in names


def test_no_two_rows_share_a_name_and_state():
    keys = [(r["name"], r["state"]) for r in _rows("places.csv")]
    assert len(keys) == len(set(keys))


def test_every_large_place_has_a_zip_area_close_to_its_point():
    """The defect class of round 1: a point on water or in empty land. A place of 100,000 or more
    farther than 15 miles from every ZIP area point is flagged; on the bundled data, none is.
    The two nearest to the line on 2024 data are Yuma (9.8) and Goodyear (8.6), wide desert
    cities whose points are inside the city."""
    flagged = build_places.far_from_any_zip(
        [(r["name"], r["state"], r["lat"], r["lon"], r["pop"]) for r in _rows("places.csv")],
        [(r["zip"], r["lat"], r["lon"]) for r in _rows("zips.csv")])
    assert flagged == [], flagged


def test_the_check_flags_a_big_place_in_the_water():
    flagged = build_places.far_from_any_zip(
        [("Exampleville", "ZZ", "37.7272", "-123.0322", "808988"),
         ("Smallville", "ZZ", "37.7272", "-123.0322", "5000")],
        [("99001", "37.7793", "-122.4193")])
    assert [n for _, n in flagged] == ["Exampleville, ZZ"]  # the small one is not checked
    assert flagged[0][0] > 30


def test_san_francisco_is_in_the_city_not_in_the_ocean():
    """The shipped row, pinned to the build script's override table (both change together)."""
    row = next(r for r in _rows("places.csv") if (r["name"], r["state"]) == ("San Francisco", "CA"))
    lat, lon, why = build_places.POINT_OVERRIDES[("San Francisco", "CA")]
    assert (float(row["lat"]), float(row["lon"])) == (lat, lon)
    assert 37.70 < lat < 37.83 and -122.52 < lon < -122.35 and why
    assert row["lon"] != "-123.0322"  # the Census point, on the Farallon Islands


def test_the_build_applies_an_override_and_refuses_an_unfixed_large_place(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    place = ("USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI"
             "\tINTPTLAT\tINTPTLONG\n"
             "ZZ\t9900100\t0\tExampleville city\t25\tA\t1\t1\t1\t1\t37.7272\t-123.0322\n")
    pop = _POP.splitlines()[0] + "\n" + \
        "162,99,000,00100,00000,00000,0,A,Exampleville city,Zedland,1,1,1,1,808988\n"
    _zip(src / "2024_Gaz_place_national.zip", "g.txt", place)
    _zip(src / "2024_Gaz_zcta_national.zip", "z.txt",
         "GEOID\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG\n"
         "99001\t1\t1\t1\t1\t37.7793\t-122.4193\n")
    (src / "sub-est2023.csv").write_text(pop, encoding="utf-8")
    _xlsx(src / "list2_2023.xlsx", [
        ["CBSA Code", "CBSA Title", "Metropolitan/Micropolitan Statistical Area",
         "Principal City Name", "FIPS State Code", "FIPS Place Code"]])
    with pytest.raises(SystemExit, match="Exampleville, ZZ"):
        build_places.build(src, tmp_path / "bad")
    monkeypatch.setitem(build_places.POINT_OVERRIDES, ("Exampleville", "ZZ"),
                        (37.7793, -122.4193, "test"))
    build_places.build(src, tmp_path / "good")
    assert (tmp_path / "good" / "places.csv").read_text().splitlines()[1] == (
        "Exampleville,ZZ,37.7793,-122.4193,808988")


def test_two_places_with_one_short_name_keep_the_larger(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    head = ("USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI"
            "\tINTPTLAT\tINTPTLONG\n")
    _zip(src / "2024_Gaz_place_national.zip", "g.txt", head
         + "ZZ\t9900100\t0\tExampleville town\t43\tA\t1\t1\t1\t1\t40.0\t-90.0\n"
         + "ZZ\t9900200\t0\tExampleville city\t25\tA\t1\t1\t1\t1\t40.5\t-90.5\n")
    _zip(src / "2024_Gaz_zcta_national.zip", "z.txt", _ZCTA)
    (src / "sub-est2023.csv").write_text(
        _POP.splitlines()[0] + "\n"
        "162,99,000,00100,00000,00000,0,A,Exampleville town,Zedland,1,1,1,1,2000\n"
        "162,99,000,00200,00000,00000,0,A,Exampleville city,Zedland,1,1,1,1,9000\n",
        encoding="utf-8")
    _xlsx(src / "list2_2023.xlsx", [
        ["CBSA Code", "CBSA Title", "Metropolitan/Micropolitan Statistical Area",
         "Principal City Name", "FIPS State Code", "FIPS Place Code"]])
    build_places.build(src, tmp_path / "o")
    assert (tmp_path / "o" / "places.csv").read_text().splitlines()[1:] == [
        "Exampleville,ZZ,40.5000,-90.5000,9000"]
