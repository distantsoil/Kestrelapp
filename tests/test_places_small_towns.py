"""Small towns for a ZIP's home place (issue 287 slice 2b, D-SRC-663).

Two halves, both on invented data (tests are public; no Census file is read or fetched):

* the build script adds Census designated places (CDPs) of 1,000 people or more, counted by the
  2020 Census, from an optional folder of state files; with no folder it adds none;
* the search uses a small town only as a ZIP's home place, never as a neighbor.
"""

from __future__ import annotations

import csv
import importlib.util
import zipfile
from pathlib import Path

import pytest

from kestrel.ingest import places
from kestrel.ingest.places import MIN_NEIGHBOUR_POPULATION, Place, expand_search_places

_SPEC = importlib.util.spec_from_file_location(
    "build_places", Path(__file__).resolve().parents[1] / "scripts" / "build_places.py")
build_places = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_places)

_GAZ_HEAD = ("USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\t"
             "AWATER_SQMI\tINTPTLAT\tINTPTLONG\n")
_POP_HEAD = ("SUMLEV,STATE,COUNTY,PLACE,COUSUB,CONCIT,PRIMGEO_FLAG,FUNCSTAT,NAME,STNAME,"
             "ESTIMATESBASE2020,POPESTIMATE2020,POPESTIMATE2021,POPESTIMATE2022,"
             "POPESTIMATE2023\n")
_ZCTA = ("GEOID\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG\n"
         "99001\t1\t1\t1\t1\t40.1\t-90.1\n")
_CDPS = (("9900300", "Sample CDP", "41.0", "-91.0"),
         ("9900400", "Floorton CDP", "42.0", "-92.0"),
         ("9900500", "Underfloor CDP", "43.0", "-93.0"),
         ("9900600", "Bigger CDP", "44.0", "-94.0"))


def _zip(path: Path, name: str, text: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, text)


def _xlsx(path: Path) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    heads = ["CBSA Code", "CBSA Title", "Metropolitan/Micropolitan Statistical Area",
             "Principal City Name", "FIPS State Code", "FIPS Place Code"]
    sst = "".join(f"<si><t>{h}</t></si>" for h in heads)
    cells = "".join(f'<c r="{"ABCDEF"[i]}1" t="s"><v>{i}</v></c>' for i in range(6))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{ns}">{sst}</sst>')
        archive.writestr("xl/worksheets/sheet1.xml",
                         f'<worksheet xmlns="{ns}"><sheetData><row r="1">{cells}</row>'
                         "</sheetData></worksheet>")


def _geo_line(logrecno: str, geocode: str, sumlev: str = "160") -> str:
    """One pipe-delimited geo row in the Census layout: SUMLEV is field 3, LOGRECNO field 8 and
    GEOCODE (state plus place code) field 10."""
    fields = ["PLST", "ZZ", sumlev, "00", "00", "000", "00", logrecno,
              f"1600000US{geocode}", geocode] + [""] * 20
    return "|".join(fields) + "\n"


def _write_state_file(folder: Path, counts: dict[str, int], *, with_geo: bool = True) -> None:
    """A state file as the Census Bureau ships it: a geo member and a first table member whose
    LOGRECNO matches. ``counts`` maps a GEOCODE to its 2020 count."""
    folder.mkdir(parents=True, exist_ok=True)
    geo = "".join(_geo_line(f"{i:07d}", code) for i, code in enumerate(counts, start=1))
    geo += _geo_line("0009999", "9900100", sumlev="155")  # a place part, not a place: ignored
    table = "".join(f"PLST|ZZ|000|01|{i:07d}|{n}|0\n" for i, n in enumerate(counts.values(), 1))
    table += "PLST|ZZ|000|01|0009999|123456|0\n"
    with zipfile.ZipFile(folder / "zz2020.pl.zip", "w") as archive:
        if with_geo:
            archive.writestr("zzgeo2020.pl", geo)
        archive.writestr("zz000012020.pl", table)


def _inputs(root: Path) -> Path:
    src = root / "in"
    src.mkdir()
    gaz = _GAZ_HEAD + "ZZ\t9900100\t0\tExampleville city\t25\tA\t1\t1\t1\t1\t40.12346\t-90.12346\n"
    gaz += "".join(f"ZZ\t{g}\t0\t{n}\t57\tS\t1\t1\t1\t1\t{la}\t{lo}\n" for g, n, la, lo in _CDPS)
    _zip(src / "2024_Gaz_place_national.zip", "g.txt", gaz)
    _zip(src / "2024_Gaz_zcta_national.zip", "z.txt", _ZCTA)
    (src / "sub-est2023.csv").write_text(
        _POP_HEAD + "162,99,000,00100,00000,00000,0,A,Exampleville city,Zedland,1,1,1,1,5000\n",
        encoding="utf-8")
    _xlsx(src / "list2_2023.xlsx")
    return src


def _built(tmp_path: Path, src: Path) -> list[dict[str, str]]:
    out = tmp_path / "out"
    build_places.build(src, out)
    with (out / "places.csv").open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# ---- the build: CDPs from the 2020 count, behind one seam ---------------------------------

def test_a_cdp_of_1000_or_more_is_built_with_its_2020_count(tmp_path):
    src = _inputs(tmp_path)
    _write_state_file(src / build_places.CDP_FOLDER, {
        "9900300": 2400, "9900400": 1000, "9900500": 999, "9900600": 15000})
    rows = {r["name"]: r for r in _built(tmp_path, src)}
    assert sorted(rows) == ["Bigger", "Exampleville", "Floorton", "Sample"]
    assert [rows[n]["pop"] for n in ("Sample", "Floorton", "Bigger")] == ["2400", "1000", "15000"]
    assert (rows["Sample"]["lat"], rows["Sample"]["lon"]) == ("41.0000", "-91.0000")
    assert "Underfloor" not in rows  # 999 is under the floor


def test_with_no_cdp_folder_no_cdp_is_built(tmp_path):
    src = _inputs(tmp_path)
    assert [r["name"] for r in _built(tmp_path, src)] == ["Exampleville"]


def test_the_seam_returns_nothing_for_a_missing_folder_and_counts_for_a_real_one(tmp_path):
    src = _inputs(tmp_path)
    assert build_places.cdp_population(src) == {}
    _write_state_file(src / build_places.CDP_FOLDER, {"9900300": 2400})
    assert build_places.cdp_population(src) == {"9900300": 2400}


def test_a_cdp_count_never_replaces_an_incorporated_estimate(tmp_path):
    src = _inputs(tmp_path)
    _write_state_file(src / build_places.CDP_FOLDER, {"9900100": 77, "9900300": 2400})
    rows = {r["name"]: r for r in _built(tmp_path, src)}
    assert rows["Exampleville"]["pop"] == "5000"


def test_a_state_file_with_no_geo_member_stops_the_build(tmp_path):
    src = _inputs(tmp_path)
    _write_state_file(src / build_places.CDP_FOLDER, {"9900300": 2400}, with_geo=False)
    with pytest.raises(SystemExit) as stopped:
        build_places.build(src, tmp_path / "out")
    assert "zz2020.pl.zip" in str(stopped.value)


def test_the_same_cdp_inputs_give_the_same_bytes(tmp_path):
    src = _inputs(tmp_path)
    _write_state_file(src / build_places.CDP_FOLDER, {"9900300": 2400, "9900600": 15000})
    build_places.build(src, tmp_path / "a")
    build_places.build(src, tmp_path / "b")
    first = (tmp_path / "a" / "places.csv").read_bytes()
    assert first == (tmp_path / "b" / "places.csv").read_bytes()


def test_the_sources_note_names_the_cdp_file_its_address_and_licence():
    text = (Path(__file__).resolve().parents[1] / "kestrel" / "resources" / "places"
            / "SOURCES.md").read_text(encoding="utf-8")
    assert "PL 94-171" in text and "designated places" in text.lower()
    assert "2020 Census" in text and "public domain" in text
    assert build_places.CDP_URL_PATTERN in text
    assert "—" not in text


# ---- the search: a small town is a home place, never a neighbor ---------------------------

def _data(*towns: Place) -> places._Data:
    return places._Data(
        places=tuple(towns),
        by_key={t.text.lower(): t for t in towns},
        zips={"99001": (40.0, -90.0)},
        metros=(),
    )


def _use(monkeypatch, data: places._Data) -> None:
    monkeypatch.setattr(places, "_load", lambda: data)


def test_a_small_town_is_the_home_place_of_its_zip(monkeypatch):
    _use(monkeypatch, _data(Place("Hamlet", "ZZ", 40.0, -90.0, 1000),
                            Place("Cityton", "ZZ", 40.3, -90.0, 80000)))
    result = expand_search_places("99001", 50)
    assert result.places == ("Hamlet, ZZ", "Cityton, ZZ")


def test_a_town_under_ten_thousand_is_never_a_neighbor(monkeypatch):
    assert MIN_NEIGHBOUR_POPULATION == 10_000
    _use(monkeypatch, _data(Place("Homeburg", "ZZ", 40.0, -90.0, 30000),
                            Place("Smalltown", "ZZ", 40.1, -90.0, 9999),
                            Place("Hamlet", "ZZ", 40.05, -90.0, 1000),
                            Place("Edgetown", "ZZ", 40.2, -90.0, 10000)))
    assert expand_search_places("99001", 50).places == ("Homeburg, ZZ", "Edgetown, ZZ")


def test_a_small_town_far_from_a_big_one_is_still_the_home_place(monkeypatch):
    _use(monkeypatch, _data(Place("Hamlet", "ZZ", 40.0, -90.0, 1500),
                            Place("Cityton", "ZZ", 40.6, -90.0, 90000)))  # about 41 miles
    assert expand_search_places("99001", 50).places == ("Hamlet, ZZ", "Cityton, ZZ")
    assert expand_search_places("99001", 20).places == ("Hamlet, ZZ",)


def test_with_only_small_towns_close_the_largest_of_them_is_the_home_place(monkeypatch):
    _use(monkeypatch, _data(Place("Hamlet", "ZZ", 40.116, -90.0, 1000),    # about 8 miles
                            Place("Townlet", "ZZ", 40.13, -90.0, 5000),    # about 9 miles
                            Place("Cityton", "ZZ", 40.3, -90.0, 80000)))   # about 21 miles
    assert expand_search_places("99001", 50).places == ("Townlet, ZZ", "Cityton, ZZ")


# ---- a designated place adds; it never replaces an incorporated town (item 117 round 1) ---------
# The bundle is looked up by name plus state, so a CDP and a town that share a short name cannot
# both be a row. The rule: the incorporated town keeps the name, whatever the sizes, the CDP is
# dropped, and the build says how many it dropped.

def _name_clash_inputs(root: Path, town_geoid: str, cdp_geoid: str) -> Path:
    src = root / "in"
    src.mkdir()
    gaz = (_GAZ_HEAD
           + f"ZZ\t{town_geoid}\t0\tSharedname town\t43\tA\t1\t1\t1\t1\t40.0\t-90.0\n"
           + f"ZZ\t{cdp_geoid}\t0\tSharedname CDP\t57\tS\t1\t1\t1\t1\t45.0\t-95.0\n")
    _zip(src / "2024_Gaz_place_national.zip", "g.txt", gaz)
    _zip(src / "2024_Gaz_zcta_national.zip", "z.txt", _ZCTA)
    (src / "sub-est2023.csv").write_text(
        _POP_HEAD + f"162,99,000,{town_geoid[2:]},00000,00000,0,A,Sharedname town,Zedland,"
        "1,1,1,1,1500\n", encoding="utf-8")
    _xlsx(src / "list2_2023.xlsx")
    _write_state_file(src / build_places.CDP_FOLDER, {cdp_geoid: 30000})
    return src


@pytest.mark.parametrize("town_geoid,cdp_geoid", [("9900100", "9900300"), ("9900300", "9900100")])
def test_a_larger_cdp_never_replaces_a_smaller_town_of_the_same_name(
        tmp_path, town_geoid, cdp_geoid):
    src = _name_clash_inputs(tmp_path, town_geoid, cdp_geoid)
    rows = _built(tmp_path, src)
    assert [(r["name"], r["state"], r["lat"], r["lon"], r["pop"]) for r in rows] == [
        ("Sharedname", "ZZ", "40.0000", "-90.0000", "1500")]


def test_the_build_counts_the_designated_places_it_dropped_and_says_so(tmp_path, capsys):
    src = _name_clash_inputs(tmp_path, "9900100", "9900300")
    counts = build_places.build(src, tmp_path / "out")
    assert counts["cdp_dropped"] == 1
    assert build_places.main([str(src), "--out", str(tmp_path / "out2")]) == 0
    assert "1 designated place dropped" in capsys.readouterr().out


def test_with_no_name_clash_no_designated_place_is_dropped(tmp_path):
    src = _inputs(tmp_path)
    _write_state_file(src / build_places.CDP_FOLDER, {"9900300": 2400})
    assert build_places.build(src, tmp_path / "out")["cdp_dropped"] == 0


# The nine real towns a larger CDP of the same short name used to replace. Public Census rows
# (2024 Gazetteer point, Vintage 2023 estimate), compared whole.
_TOWNS_A_CDP_ONCE_REPLACED = (
    "Chevy Chase,MD,38.9819,-77.0832,2866",
    "Elgin,SC,34.1702,-80.7931,1645",
    "Georgetown,GA,31.8629,-85.0048,2280",
    "Halls,TN,35.8811,-89.4087,2049",
    "Lake Butler,FL,30.0177,-82.3434,2015",
    "Live Oak,CA,39.2788,-121.6624,9443",
    "Midway,FL,30.5027,-84.4606,3478",
    "Pinehurst,TX,30.1074,-93.7723,2226",
    "Salem,AR,36.3704,-91.8217,1609",
)


@pytest.mark.parametrize("row", _TOWNS_A_CDP_ONCE_REPLACED)
def test_the_bundled_places_keep_the_incorporated_town_a_cdp_once_replaced(row):
    path = Path(__file__).resolve().parents[1] / "kestrel" / "resources" / "places" / "places.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines.count(row) == 1
    name_state = ",".join(row.split(",")[:2]) + ","
    assert [ln for ln in lines if ln.startswith(name_state)] == [row]
