# Investigation (0.7.8): wider job discovery (#219)

Status: proposal for the owner to read and decide. Nothing is built and no source is added.
Written 2026-12-02 on `18cb7f35`. Basis tags: READ (file:line@18cb7f35), DOC (URL, read
2026-12-02), INFERRED. NOT CONFIRMED means I could not read a rule that allows the use, so it is
treated as not allowed.

## What exists now

- 14 ATS adapters plus a careers-page reader; aggregators USAJobs and Adzuna (own free key),
  Arbeitnow, Himalayas, We Work Remotely, 4 Day Week, Hacker News hiring, Jobicy, Remotive,
  RemoteRocketship, and JobSpy (READ `kestrel/ingest/catalog.py:79-566`).
- Region is US only and roles from other countries are dropped at ingest (READ the private decision log D-UI-109
  at line 6496, D-SRC-13 at line 8829). So a non-US board adds nothing today.
- LinkedIn is refused (READ the private decision log:3898, D-SRC-5). Nothing below touches it.
- Hard rule 7: public data, robots.txt, rate limits, no login (READ CLAUDE.md).

## 1. Which boards to add

| Board | Terms evidence | Adds | Risk | Effort | Call |
|---|---|---|---|---|---|
| Remote OK | DOC https://remoteok.com/api, legal notice in the JSON: "Please link back (with follow, and without nofollow!) to the URL on Remote OK and mention Remote OK as a source ... If you do not we'll have to suspend API access." No key, no rate limit stated. | Remote roles, with pay range and apply link | Low to medium. The only rule is credit and a link back. Each role would link to its Remote OK page and name it, as Remotive is credited (READ `catalog.py:519-539`). No logo (the notice bans it). | S: one adapter shaped like Remotive, about 1 day with fixtures | **Do**, if the owner accepts the credit line |
| Reed (UK) | DOC https://www.reed.co.uk/developers/Jobseeker: free key by sign-up, basic auth, up to 100 results per call. I found no terms page and no rate limit. | UK roles only | Terms NOT CONFIRMED | S | **Later**: UK roles are dropped while Region is US only |
| The Muse | DOC https://www.themuse.com/developers/api/v2 returned HTTP 403 to my reader, so I read nothing. | Unknown | NOT CONFIRMED | S | **Later**: owner reads the terms in a browser first. It was deferred before as "thin or gated" (READ the private decision log:8957-8958) |
| Jooble | DOC https://jooble.org/api/about: key by form; the API "allows webmasters of an internet portal or search engine to extend the functionality of their website." Site terms (https://jooble.org/info/terms, the clause "m) You may not use any web spiders") bar "any web spiders, bots ... or any other automatic process" on the Site. | Wide US coverage | High: a desktop job-seeker app is not a webmaster use; NOT CONFIRMED | S | **No**, unless Jooble says yes in writing |
| Careerjet | DOC https://www.careerjet.com/partners/api/terms-and-conditions: bars "Train, fine-tune, or evaluate artificial intelligence or machine learning models using Careerjet data." It also needs a declared fixed IP ("Dynamic IP addresses ... are not supported") and a publisher key tied to a website. | Wide | Conflicts with scoring by models, and with a home connection | n/a | **No** |

Each board that is added needs a "what is sent" line like USAJobs and Adzuna (READ
`catalog.py:348-405`): for Remote OK it is the Kestrel User-Agent and one GET, with no profile or
resume data. Every role also passes the area and title drop (D-SRC-13). I did not research other
boards; the owner's survey file is not in the repo (READ the private decision log:8944).

## 2. Company discovery from Kestrel's own data

Today a company is followed in two ways: a found board from a posting's link, up to 40 (READ
`kestrel/ingest/board_discovery.py:30`), or the person types a name and Kestrel probes the ATS hosts
(READ `kestrel/ingest/board_lookup.py:158-166`, `catalog.py:741`).

Proposal: a "Companies to follow" list on Sources, built only from the local database (INFERRED from
`Opportunity.org_id` and `Evaluation.verdict`, READ `kestrel/db/models.py:114,203`):
employers with at least 5 roles marked a fit, or 3 or more roles seen, that have no source yet.
Each row has a **Follow** button. It runs the board lookup, shows what it found, and the person
confirms before a source is saved. Nothing is followed silently. Counts show their sample size (hard
rule 6). The lookup sends the company name to the ATS hosts, so the button says so before it runs.

SEC EDGAR is a consulting-track signal source (READ `docs/SOURCES.md:55`), not an employment one, so
it is not a fit here. **Do** the local list. Effort M (about 3 days, a UI page, tests). Risk low: it
reads our data and uses a lookup that exists. SEC signals: **no** for the employment track.

## 3. Platforms with no public feed

- The careers-page reader already covers iCIMS, Taleo, Paycor, UKG and custom sites where the page
  carries schema.org JobPosting data (READ `kestrel/ingest/adapters/careers_page.py:3-6`; the private decision log:521).
- A page that builds its list with JavaScript is reported as one Kestrel "cannot read yet", never as
  zero (READ `careers_page.py:19-20`).
- SuccessFactors has no mention in the repo (INFERRED from a search of `kestrel/`, the private decision log and docs).
- What share of target employers each platform covers: NOT CONFIRMED. No measurement exists in the repo.

Proposal: measure first. Read-only, local: take the employers behind the person's own roles, run the
reader once per employer's careers page under its normal limits (1 per second, robots.txt), and
count readable, JavaScript-only, robots-blocked and no page. Report with the sample size. Login-only
listings stay out (hard rule 7). **Later** for any new adapter. The measurement is S, about 1 day,
risk low.

## 4. Board health

Already built: health pills (Healthy, Slowed down, Needs you, Paused) (READ
`kestrel/web/source_view.py:77-80`, `231-264`); three failures turn a source off with a notice (READ
`kestrel/ingest/runner.py:270-275`); the share of new roles with no description, with a floor of 5
roles (READ `kestrel/ingest/empty_bodies.py:1-22`, #182); a live shape probe of enabled ATS sources
in the doctor (READ `kestrel/doctor.py:1003`, `1066-1080`).

The gap: a board that answers fine with 0 roles run after run reads "Healthy"; the only zero check is
for a multi-site search (READ `source_view.py:262-264`). Proposal: from the last 5 completed runs in
`scrape_run.counts` (READ `models.py:75-84`), mark a source "Quiet" when it once returned roles and
now has 5 clean runs with none. It shows the count of runs. Known always-zero sites (ZipRecruiter,
Google Jobs in JobSpy) are excluded by name. The doctor gets one line per quiet board. No extra
requests: it reads runs that already happened, which is the polite way. **Do**: S to M, about 2 days,
no schema change (INFERRED), risk low.

## Order I would suggest

Board health, then local company suggestions, then the careers-page measurement, then Remote OK.

## Questions for the owner

1. Is a visible "Remote OK" credit and link on each of its roles acceptable?
2. Will you read The Muse terms in a browser (my reader got a 403) and send me the sentence on automated use?
3. Is "Quiet after 5 clean empty runs" the right line, or should it be a time span in days?
4. Is "Follow" enough, or should a suggested company also offer to watch its SEC filings for consulting?
5. When Region adds the UK, should Reed come back as a first board?
