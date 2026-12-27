"""Search places: a ZIP code or a metro area name as a short list of nearby places (issue 287).

Offline. The data is bundled under ``kestrel/resources/places`` (public US Census Bureau files,
see its SOURCES.md) and read with importlib.resources; nothing here opens a connection, so
nothing leaves the machine. Expansion changes only the search text a board is asked, never the
stored location or whether a role is remote (D-SRC-652).

``expand_search_places`` is a pure function. It never raises for an input it does not know: the
answer is an empty list and a reason code, and the caller keeps the text exactly as the operator
typed it. A reason is a code for a log or a test, not text a person reads.
"""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

import structlog

log = structlog.get_logger()

# At most this many place strings per search, the first being the place the ZIP or the metro's
# largest city is in. Each place is one more request to every board that takes a bare place, and
# the boards rate-limit (a 429 is a partial run), so the cap is small on purpose. Five covers a
# home city and its four largest neighbours; the radius still reaches the rest on boards that
# use it.
MAX_PLACES = 5
DEFAULT_RADIUS_MILES = 50  # JobSpy's own default (D-SRC-651); used when none is stored
MIN_NEIGHBOUR_POPULATION = 10_000  # a neighbour must be a town people search jobs in
HOME_SEARCH_MILES = 10  # the home place is the largest town this close to the ZIP point
MAX_HOME_DISTANCE_MILES = 25  # else the nearest town within this; farther has no home place
_EARTH_RADIUS_MILES = 3958.8

_ZIP = re.compile(r"(\d{5})(?:-\d{4})?", re.ASCII)
# _normalize_metro joins the words with single spaces first, so a literal space is enough here and
# no pattern repeats whitespace (CodeQL py/polynomial-redos).
_METRO_SUFFIX = re.compile(
    r" (?:metropolitan statistical area|metropolitan area|metro area|metro|msa|area)$"
)
_STATE = re.compile(r"^(.*?)(?:, ?| )([A-Za-z]{2}(?:-[A-Za-z]{2})*)$")

# Text that names a place outside the United States, from a closed set (issue 287, W2): a Canadian
# or UK postal code, a Canadian province or territory code after a comma, or a country name. None of
# the province codes is a US state or DC code, so a US search is never read as foreign.
_CA_POSTAL = re.compile(r"[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d", re.ASCII)
_UK_POSTCODE = re.compile(r"[A-Za-z]{1,2}\d[A-Za-z\d]? ?\d[A-Za-z]{2}", re.ASCII)
# A place text a message may quote: ASCII letters, digits, space and . , ' - only, so a pasted
# markup, control character, look-alike digit or accented letter gets no sentence at all.
_QUOTABLE = re.compile(r"[A-Za-z0-9 .,'-]{1,200}")
_CA_PROVINCES = frozenset({"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC",
                           "SK", "YT"})
_COUNTRIES = frozenset({
    "canada", "united kingdom", "uk", "england", "scotland", "wales", "ireland", "mexico",
    "australia", "new zealand", "india", "germany", "france", "spain", "italy", "netherlands",
    "japan", "china", "brazil", "singapore", "south africa", "philippines", "israel",
})
MAX_NOTE_TEXT = 200  # the sheet already cuts a place at this many characters


@dataclass(frozen=True)
class Place:
    name: str
    state: str
    lat: float
    lon: float
    population: int

    @property
    def text(self) -> str:
        return f"{self.name}, {self.state}"


@dataclass(frozen=True)
class Metro:
    title: str  # "Dallas-Fort Worth-Arlington, TX"
    kind: str  # "metro" or "micro"
    cities: tuple[str, ...]  # its hyphen-separated city names, lower case
    states: tuple[str, ...]  # upper case
    principal: tuple[str, ...]  # "City, ST" keys of its principal cities


@dataclass(frozen=True)
class Expansion:
    """``places`` empty means: use the text as typed. ``kind`` is "zip", "metro" or "none"."""

    kind: str
    places: tuple[str, ...]
    reason: str = ""


NONE = Expansion("none", (), "not_a_zip_or_metro")


@dataclass(frozen=True)
class _Data:
    places: tuple[Place, ...]
    by_key: dict[str, Place]
    zips: dict[str, tuple[float, float]]
    metros: tuple[Metro, ...]


def _rows(name: str):
    text = files("kestrel.resources").joinpath("places").joinpath(name).read_text(encoding="utf-8")
    yield from csv.DictReader(io.StringIO(text))


@lru_cache(maxsize=1)
def _load() -> _Data:
    """The bundled tables, read once. A missing or damaged file gives empty tables and a log
    line, so a search without places is the search as it was, never a crash."""
    try:
        places = tuple(
            Place(r["name"], r["state"], float(r["lat"]), float(r["lon"]), int(r["pop"]))
            for r in _rows("places.csv")
        )
        by_key = {p.text.lower(): p for p in places}
        zips = {r["zip"]: (float(r["lat"]), float(r["lon"])) for r in _rows("zips.csv")}
        metros = []
        for r in _rows("metros.csv"):
            city_part, _, state_part = r["title"].rpartition(", ")
            metros.append(Metro(
                title=r["title"],
                kind=r["kind"],
                cities=tuple(c.strip().lower() for c in city_part.split("-")),
                states=tuple(s.strip().upper() for s in state_part.split("-")),
                principal=tuple(k for k in r["principal"].split("|") if k),
            ))
        return _Data(places, by_key, zips, tuple(metros))
    except (OSError, KeyError, ValueError) as exc:
        log.warning("places_data_unreadable", error_type=type(exc).__name__, error=str(exc))
        return _Data((), {}, {}, ())


def is_known_place(city: str, state: str) -> bool:
    """Whether the bundled table holds this US city in this state (towns of 1,000 or more)."""
    return f"{city.strip()}, {state.strip()}".lower() in _load().by_key


def miles_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in miles between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * _EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(h)))


def _near(data: _Data, point: tuple[float, float], miles: float) -> list[tuple[float, Place]]:
    band = miles / 69.0  # one degree of latitude is about 69 miles: a cheap first filter
    found = []
    for place in data.places:
        if abs(place.lat - point[0]) > band:
            continue
        d = miles_between(point, (place.lat, place.lon))
        if d <= miles:
            found.append((d, place))
    return found


def _neighbours(data: _Data, point: tuple[float, float], radius: float,
                taken: list[str], limit: int) -> list[str]:
    """The largest towns within ``radius`` miles of ``point`` not already in ``taken``."""
    candidates = [
        p for _, p in _near(data, point, radius) if p.population >= MIN_NEIGHBOUR_POPULATION
    ]
    candidates.sort(key=lambda p: (-p.population, p.text))
    seen = {t.lower() for t in taken}
    out: list[str] = []
    for place in candidates:
        if len(out) >= limit:
            break
        if place.text.lower() not in seen:
            seen.add(place.text.lower())
            out.append(place.text)
    return out


def _radius(radius_miles: object) -> float:
    try:
        value = float(radius_miles)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(DEFAULT_RADIUS_MILES)
    return value if 0 < value <= 500 else float(DEFAULT_RADIUS_MILES)


def _expand_zip(data: _Data, zip_code: str, radius: float, cap: int) -> Expansion:
    point = data.zips.get(zip_code)
    if point is None:
        return Expansion("none", (), "unknown_zip")
    nearby = _near(data, point, max(radius, MAX_HOME_DISTANCE_MILES))
    # The home place is the largest town within a few miles of the ZIP's interior point, which can
    # sit in a small town beside the city its mail goes to, or far from a big city's own point.
    close = [p for d, p in nearby if d <= HOME_SEARCH_MILES]
    if close:
        home = max(close, key=lambda p: (p.population, p.text))
    else:
        homes = [(d, p) for d, p in nearby if d <= MAX_HOME_DISTANCE_MILES]
        if not homes:
            return Expansion("none", (), "no_place_near_zip")
        home = min(homes, key=lambda dp: (dp[0], dp[1].text))[1]
    places = [home.text]
    places += _neighbours(data, point, radius, places, cap - 1)
    return Expansion("zip", tuple(places[:cap]))


def _normalize_metro(text: str) -> tuple[list[str], str | None, bool]:
    """(hyphen parts, state letters or None, whether the text said it is a metro area)."""
    t = " ".join(text.lower().split())
    state = None
    m = _STATE.match(t)
    if m and "," in t:  # a state is read only after a comma: "portland metro area, me"
        t, state = m.group(1).strip(" ,"), m.group(2).upper()
    explicit = bool(_METRO_SUFFIX.search(t))
    t = _METRO_SUFFIX.sub("", t).strip(" ,")
    if state is None:
        m = _STATE.match(t)
        if m and (explicit or "-" in m.group(1)):
            t, state = m.group(1).strip(" ,"), m.group(2).upper()
    return [p.strip() for p in t.split("-") if p.strip()], state, explicit


def _find_metro(data: _Data, text: str) -> Metro | str:
    """The one metro the text names, or a reason code. A bare city name is a place, not a metro:
    a metro is named with a hyphen ("Dallas-Fort Worth") or says "metro" or "area"."""
    parts, state, explicit = _normalize_metro(text)
    if not parts or not (len(parts) >= 2 or explicit):
        return "not_a_zip_or_metro"
    hits = [
        m for m in data.metros
        if list(m.cities[: len(parts)]) == parts and (state is None or state in m.states)
    ]
    hits = [m for m in hits if m.kind == "metro"] or hits  # a metro, not a small-town area
    exact = [m for m in hits if len(m.cities) == len(parts)]
    hits = exact or hits
    if not hits:
        return "unknown_metro"
    return hits[0] if len(hits) == 1 else "ambiguous_metro"


def _expand_metro(data: _Data, metro: Metro, radius: float, cap: int) -> Expansion:
    principal = sorted(
        (data.by_key[k.lower()] for k in metro.principal if k.lower() in data.by_key),
        key=lambda p: (-p.population, p.text),
    )
    if not principal:
        return Expansion("none", (), "no_place_in_metro")
    places = [p.text for p in principal[:cap]]
    if len(places) < cap:
        anchor = (principal[0].lat, principal[0].lon)
        places += _neighbours(data, anchor, radius, places, cap - len(places))
    return Expansion("metro", tuple(places))


def expand_search_places(location: object, radius_miles: object = None,
                         *, cap: int = MAX_PLACES) -> Expansion:
    """A ZIP code or a metro area name as an ordered list of "City, ST" strings.

    The first string is the ZIP's home place or the metro's largest principal city. Each string
    appears once, ignoring case. Neighbours are the largest towns within the radius (miles; the
    default is JobSpy's 50 when none is stored). Any other text, a ZIP the table does not hold, a
    metro it cannot pin to one area, and a non-US value all give no places and a reason."""
    if not isinstance(location, str) or not location.strip():
        return Expansion("none", (), "no_location")
    text = location.strip()
    cap = max(1, min(int(cap), MAX_PLACES))
    radius = _radius(radius_miles)
    data = _load()
    zip_match = _ZIP.fullmatch(text)
    if zip_match:
        return _expand_zip(data, zip_match.group(1), radius, cap)
    if text.lower() in {"remote", "anywhere", "worldwide"}:
        return Expansion("none", (), "remote")
    if _is_not_us(text, data):
        return Expansion("none", (), "not_us")
    found = _find_metro(data, text)
    if isinstance(found, str):
        return Expansion("none", (), found)
    return _expand_metro(data, found, radius, cap)


@lru_cache(maxsize=1)
def _town_names() -> frozenset[str]:
    return frozenset(p.name.lower() for p in _load().places)


def _is_not_us(text: str, data: _Data) -> bool:
    if _CA_POSTAL.fullmatch(text) or _UK_POSTCODE.fullmatch(text):
        return True
    tail = text.rsplit(",", 1)[-1].strip()
    if "," in text:
        return tail.upper() in _CA_PROVINCES or tail.lower() in _COUNTRIES
    # A bare country name is a place, not a country, when a US town has the name (Mexico, MO).
    lowered = text.lower()
    return lowered in _COUNTRIES and lowered not in _town_names()


# The three messages the owner approved word for word (item 99, W2). A bare city, a place the
# tables know and every other reason show nothing, so the typed text stands without comment.
_NOTES = {
    "unknown_zip": "Kestrel does not know the ZIP code {t}. It searches {t} as you typed it.",
    "ambiguous_metro": ("More than one metro area matches {t}. Add the state, such as Portland, "
                        "OR. It searches {t} as you typed it."),
    "not_us": ("Kestrel's place list covers the United States only, so it searches {t} as you "
               "typed it."),
}


def place_note(location: object) -> str | None:
    """The sentence under a search's place field, or None. Pure: the same text always gives the
    same answer and nothing is logged. The text is cut at MAX_NOTE_TEXT characters first, the way a
    save cuts it, so the sentence explains the value that is stored; text outside _QUOTABLE gets
    no sentence. Whitespace is collapsed; the page escapes it."""
    if not isinstance(location, str):
        return None
    text = location.strip()[:MAX_NOTE_TEXT]  # the value a save stores (sources_ui._text)
    if not _QUOTABLE.fullmatch(text):
        return None
    sentence = _NOTES.get(expand_search_places(text).reason)
    return None if sentence is None else sentence.format(t=" ".join(text.split()))
