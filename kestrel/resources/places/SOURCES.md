# Bundled places data (issue 287, D-SRC-654)

Three small tables derived from public US Census Bureau files. They are US Government works and
are in the public domain (17 U.S.C. 105); no licence applies and no attribution is required, and
we credit the Bureau anyway. Kestrel reads them from the package and never fetches them, so
nothing is sent anywhere when a search uses them.

| Derived file | Rows | Size | Built from |
|---|---|---|---|
| `places.csv` | 10,215 incorporated places of 1,000 people or more | 361 KB | 2024 Gazetteer places file (name, state, interior point) joined to the Vintage 2023 incorporated-place population estimates |
| `zips.csv` | 33,791 ZIP Code Tabulation Areas | 784 KB | 2024 Gazetteer ZCTA file (interior point) |
| `metros.csv` | 935 metropolitan and micropolitan areas | 47 KB | OMB 2023 CBSA delineation, principal cities (list 2), joined to `places.csv` by place code |

Total about 1.2 MB on disk. A ZIP Code Tabulation Area approximates a ZIP code; it is not the
Postal Service's own table, and a few ZIP codes (PO boxes, single buildings) have no area.

## Inputs (checksums of the files the tables were built from)

| File | SHA-256 |
|---|---|
| `2024_Gaz_place_national.zip` | `cf262fc92b2326f7a8c62a89d156a60eb17d64d6d35f7a62310c43bb08972c06` |
| `2024_Gaz_zcta_national.zip` | `7b85c04a131672f58b38a950eb82855d5fd4054f0bd9bc3f69aa28897a714e3d` |
| `sub-est2023.csv` | `493161c5f342e587b10fcbfbfca6768f8b828c80ff9ac2283ef16225ccd653e9` |
| `list2_2023.xlsx` | `1e1091de28d1ad1423cebf18e7cdb6db4fbf2204fd357bc68c24e8261dcce161` |

The Census Bureau publishes them under Geography (Gazetteer Files), Population Estimates (cities
and towns, Vintage 2023) and Metro and Micro Areas (2023 delineation files, list 2). The exact
download addresses are in the docstring of `scripts/build_places.py`; they are build-time only and
the app never visits them, so this folder names no web address.

## Rebuild

Download the four files into one folder (names as above), check the checksums, then:

    python scripts/build_places.py <that folder>

The script reads local files only, sorts its output and fixes every number format, so the same
inputs give the same bytes (the SHA-256 of the three outputs is in the working log).

## What is not here

Census designated places (no population in the files above), places under 1,000 people, county
members of a metro area, and any country but the United States and Puerto Rico.

## Corrections (appended)

2026-12-02: the section above says Puerto Rico is included. It is not: the bundle holds 0 Puerto
Rico places (the population file used for ranking lists none), only the 50 states and DC. The
ZIP table does hold Puerto Rico ZIP areas, but a ZIP there finds no home place and no search
text changes. Also on this date: San Francisco's point was moved (its Census point is on the
Farallon Islands; see `POINT_OVERRIDES` in `scripts/build_places.py`), names are cut to the form a
job board takes (no "CDP", no leading "Urban", city-county names such as Athens-Clarke County
become Athens), and two places that shortened to one name keep the larger. Rows are now 10,211
places (362 KB); the other files are unchanged. SHA-256 of the three outputs:
`places.csv` `b16a91e8ac12502165351c9a80f6620cf9b32c290b86406145eca838f5187f2c`,
`metros.csv` `9aa695f44c20379ea385e04ce148cf0e58dca0e149a9856dedebae0b3269f134`,
`zips.csv` `05214b19bde3b4db9edba302cc6f55986bda3f03b4ffb5509b28aea7df7b8e9d`.
