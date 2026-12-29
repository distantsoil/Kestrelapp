# Bundled places data (issue 287, D-SRC-654)

Three small tables derived from public US Census Bureau files. They are US Government works and
are in the public domain (17 U.S.C. 105); no licence applies and no attribution is required, and
we credit the Bureau anyway. Kestrel reads them from the package and never fetches them, so
nothing is sent anywhere when a search uses them.

| Derived file | Rows | Size | Built from |
|---|---|---|---|
| `places.csv` | 15,316 incorporated and Census designated places of 1,000 people or more | 552 KB | 2024 Gazetteer places file (name, state, interior point) joined to the Vintage 2023 incorporated-place population estimates and the 2020 Census count |
| `zips.csv` | 33,791 ZIP Code Tabulation Areas | 784 KB | 2024 Gazetteer ZCTA file (interior point) |
| `metros.csv` | 935 metropolitan and micropolitan areas | 48 KB | OMB 2023 CBSA delineation, principal cities (list 2), joined to `places.csv` by place code |

Total 1,384,051 bytes (about 1.4 MB) on disk, about 553 KB compressed (measured 2026-12-24).
A ZIP Code Tabulation Area approximates a ZIP code; it is not the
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
the app never visits them, so the only web addresses here are the build-time ones for the 2020 count, below.

## Rebuild

Download the four files into one folder (names as above), check the checksums, then:

    python scripts/build_places.py <that folder>

The script reads local files only, sorts its output and fixes every number format, so the same
inputs give the same bytes (the SHA-256 of the three outputs is in the working log).

## What is not here

Places under 1,000 people (designated places included; see Designated places below), county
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

## Designated places (issue 287 slice 2b, D-SRC-663)

2026-12-04: `places.csv` now also holds Census designated places (CDPs: named communities with no
town government, such as many suburbs and unincorporated towns) of 1,000 people or more, 15,316
rows in all (552 KB; 5,105 of them CDPs), `metros.csv` is rebuilt (a CDP that is a principal city
now resolves, so for example the Baltimore metro area also lists Columbia and Towson), and
`zips.csv` is unchanged. The Gazetteer lists a CDP with a point but no population, and the
incorporated-place estimates leave it out, so its count comes from the 2020 Census redistricting
summary files (PL 94-171), one zip per state. Only the count of each place is read; nothing else
in them is used. They are US Government works in the public domain (17 U.S.C. 105), like the rest.
A CDP's count is the April 2020 Census count; an incorporated place keeps its Vintage 2023
estimate, and a count never replaces an estimate. The files are build-time only: Kestrel never
fetches them and nothing here is sent anywhere.

Where they are published (build time only), one file per state and the District of Columbia, for
example Wyoming:

    https://www2.census.gov/programs-surveys/decennial/2020/data/01-Redistricting_File--PL_94-171/<State name>/<two-letter code>2020.pl.zip

Save all 51 into a folder named `pl94171` inside the inputs folder (names as below, lower case
two-letter code plus `2020.pl.zip`); without that folder the build adds no CDPs and gives the
same bytes as before. Puerto Rico is not used (the bundle holds no Puerto Rico places).
SHA-256 of the three outputs after this build:
`places.csv` `de017b29653be7f23e83342f8d00e46efa8c4d13de2b6efafddd745779fcebdb`,
`metros.csv` `641fcb783b24473cecdd96ed3b43972ccf5bbd4771f63c2650fbec13e5e24285`,
`zips.csv` `05214b19bde3b4db9edba302cc6f55986bda3f03b4ffb5509b28aea7df7b8e9d`.

2026-12-04 (item 117, round 1): a designated place adds a row; it never replaces an incorporated
town. The tables are looked up by name and state, so when a CDP and an incorporated place shorten
to one name the incorporated place keeps it, whatever the sizes, and the build counts and reports
each designated place it drops (53 in this build; two designated places with one name keep the
larger, as before). Nine towns that a larger CDP of the same name had replaced are back: Chevy
Chase MD, Elgin SC, Georgetown GA, Halls TN, Lake Butler FL, Live Oak CA, Midway FL, Pinehurst TX
and Salem AR. Row count is unchanged (15,316). One metro row changed: Hilo-Kailua HI no longer
lists a Kailua, because its principal city is the smaller of two Kailua designated places and
the larger one keeps the name. The two hashes above are the rebuilt ones.

| State file | SHA-256 |
|---|---|
| `ak2020.pl.zip` | `c90837c12ab2f5fe99132c558705e8d0b5174afdf2a0d28b71927f535fe63487` |
| `al2020.pl.zip` | `bd3fbbf22615b166869f9119aa12017b9a7b82baf0f22a9170e92a88a397cd77` |
| `ar2020.pl.zip` | `940ad2916676e443dfdab98c3e145fcf62ef9dcd9f10c763ccdb195f4d5f132e` |
| `az2020.pl.zip` | `56997e8b1b5175148fd3e1157ab57eee7c1722221cafebfd5d12fe2e687b2aff` |
| `ca2020.pl.zip` | `e02c83c85a9a5d69ded4bf0d4c8ebe3f4bcd2d8e5911db765e9e42915ad1f753` |
| `co2020.pl.zip` | `fce76008aedd10681bf0e57fa366ca788d280264edfe91e7d80a9b33ae86ab2c` |
| `ct2020.pl.zip` | `c4a2d42a79c52de10ea9397cca43db59c2df38e6d6e66b4396a0de8bd3f66780` |
| `dc2020.pl.zip` | `21b5189f45ce260c4607c9579f4ad52d11920133af827b14b183121b48d40ce4` |
| `de2020.pl.zip` | `2d7743cc442574dc785c728e9637c5d4648bef518beef41b5f03756eb56ea78a` |
| `fl2020.pl.zip` | `fdcc98180f634b69c40ed1d71a63fe00fdda4cda3e35fbaa6382336501f4b0cf` |
| `ga2020.pl.zip` | `26434588ceab435fa33a138ff999e4187c923a74732fcc488c3a0597b4adebcb` |
| `hi2020.pl.zip` | `b7e1ba6350c5d75267b688504052af001ad227763995f6bb26ccdd92fc45261f` |
| `ia2020.pl.zip` | `c55e8276080b684431b8629269d4225c31080ea17257a737f9d99e3cf2ac6822` |
| `id2020.pl.zip` | `89345b6d5d12ccdec8af4039b0a6f1f5ba4cd7ca86c8f73ad6250b5713e3df47` |
| `il2020.pl.zip` | `e73f82d6aea0b9b372e9f8572c6edbedfa72ae9fc2039da84faf0cdf0c478a32` |
| `in2020.pl.zip` | `5f4999237a9bf3b3337865494d0d62c0a1dc620cad7e48caebaa83811f95901a` |
| `ks2020.pl.zip` | `ac6b4ae5e2af4c8d639b46748d55927ee7821756f6073cc4f8238c1fb00498ee` |
| `ky2020.pl.zip` | `252a04b760e4da69665d5654108be2b63d55d294c1c0c608bfc7e7fcf2360ac4` |
| `la2020.pl.zip` | `d8d9ea96195f2b848be70ef33dcb224d433d8d58025e11aaa0432c5211e5345c` |
| `ma2020.pl.zip` | `9857362fbc1162d3943685134a77a91542a70eb667f3477559d07fd0a81e4889` |
| `md2020.pl.zip` | `9af1e1f0185b6219a9432132ef78e47c2d74c474948d2ed6004c7061412393f3` |
| `me2020.pl.zip` | `f9bb6fe4cf13bb28b44e4d6a8d5d3e5209f9249ebc402db7ea5c24f8a673ac07` |
| `mi2020.pl.zip` | `971bd53abeb1d905bb9b09bfe4dc1afe8514a916f24d285b289e0f66ec5cfb62` |
| `mn2020.pl.zip` | `7d30974597e73893d25ffef0975c8e673afcc1166f9919d5ff2a466a2e0e188f` |
| `mo2020.pl.zip` | `900d8a3bcc59e2cc3c174730e2a8704bd653af1fc043c9fbd73196e1c0d7fba5` |
| `ms2020.pl.zip` | `cb64e3465cee9623dc574605f4dfcada33eaea6833062d31f769811fd20a5f26` |
| `mt2020.pl.zip` | `e01288ce3ae37ae732eb61d40268c6ac3ec8f9772c8609c6e9ca538bdd0bc130` |
| `nc2020.pl.zip` | `04f2f250dad877d237d94f553f9cb2209594c2a021d15f9fdeedd4404db538db` |
| `nd2020.pl.zip` | `a37d18e05a73b311a8fd7ade36dd5b17cac16ff125318c9ec6d2edd7f6968b71` |
| `ne2020.pl.zip` | `29298d68a5905cf9cb14cd64e35750d14727a330c5940ccf5238a8ae6e110300` |
| `nh2020.pl.zip` | `31852c0cfa871ea81f933bb1df904f0d45997097e38ade83db87ba58255d4468` |
| `nj2020.pl.zip` | `caf0da4a9e9d46ced3f8020a7a2bf5240cd8805ed0679716f0cb2b8fcc65e811` |
| `nm2020.pl.zip` | `77133ba4bb2fb2c28d39993bb4cff5f1c42823c9d13b75e51e8ecf986354c259` |
| `nv2020.pl.zip` | `ac7e792e0a1d6248ff1700159f4ec6a3a7b3330ebe10899bb4f47ab97c19952d` |
| `ny2020.pl.zip` | `9d046014bee6b61afa808c5dfe841a6d036c77bff70197472fbdd291a40b8ce2` |
| `oh2020.pl.zip` | `ceef338247ad2dccc267885f2879e167ab6730c7a332d3ceb5aef9d6e2338aa0` |
| `ok2020.pl.zip` | `e95c99e6385f4ed3a5ea67962444a53ad7a731f26d1dd88df2efde504f101dff` |
| `or2020.pl.zip` | `f8e7fa8c331446850b1bf545e6c4aa63733373f582b11edd6b3cf31016bc4509` |
| `pa2020.pl.zip` | `2d33a7dab29c8dd5692bbde203d253e06eebbc44fcbaa96b1caa958d454026ae` |
| `ri2020.pl.zip` | `a2a6de20d0bac0dfe91aef66d3c2dde0eb768863884fbc45d4f3df5c49f5dcd0` |
| `sc2020.pl.zip` | `e8996f6873405d6c048c42e8878231fc7f152564295498ff586a041648a46bb5` |
| `sd2020.pl.zip` | `30d4edc3ccc86ad76a2a388c763ecdaebe23f43a5dcb92658587c04ca5cfa1a5` |
| `tn2020.pl.zip` | `89f843dbc717409169fef44df2682548c308c06c0d825451bf2e78340234daf2` |
| `tx2020.pl.zip` | `6fee8ca5759eb4942db25a59b8cbd3439ad4188279fccff87dac70a89ceca6ff` |
| `ut2020.pl.zip` | `4e6de13cd7b5307bfdd327446dd7107e2fdb790903f59186bb8285881531d0f0` |
| `va2020.pl.zip` | `e33c7c1ac0aa84b5fe5ba20188d2e562c5c96b1c02f59e766e18d037b23df9e8` |
| `vt2020.pl.zip` | `6a18a3364dff5e0432b25f4b4972eaf22ac0699ea0273430509a9b6a763638e9` |
| `wa2020.pl.zip` | `dde77f2db632a4af274a968c39a7ab58fac6cfd90718e4a72ec239b84980db5b` |
| `wi2020.pl.zip` | `e70f80ef4a803cdeb1e1767fc42e13f7d01ce9f98566c82ca4c2379aa9809f7f` |
| `wv2020.pl.zip` | `8356c49f300e9c18658de56c06e551f5e8cb591c395fc3d1748077d46322889b` |
| `wy2020.pl.zip` | `98dd7d035942fea2758e0fcabe71efa0588a7ec7c9c33110bcde493fe8e8b942` |
