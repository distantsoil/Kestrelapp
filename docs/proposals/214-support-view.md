# Investigation: a support view for role, task and run state (#214)

Status: proposal for the owner to read and decide. Nothing is built. Written 2026-12-02 on
`18cb7f35`. Basis tags: READ (file:line@18cb7f35), DOC, INFERRED.

## What the owner reaches for today

The owner's role 332 spot check needed these things: the prompt and reply JSON, evaluation
versions, blocker checks, task rows and attempts, quarantine raw replies, and the settings in
effect (issue #214). All of it is in the database. Today only two things reach it:

- The diagnostics zip. It already holds the last 5 runs, task rows with last error,
  capped quarantine and role rows, and a scrubbed settings file (READ
  `kestrel/services/diagnostics.py:83-128`). It leaves out resume text, profile, posting text,
  contacts and the database (READ `diagnostics.py:130-137`).
- The role's "Show details" fold on the Evaluation tab. It shows the model, prompt version,
  tokens in and the role ID, "for diagnostics" (READ
  `kestrel/web/templates/partials/role_tab_evaluation.html:40-52`).

The gap is a live, per-item view. A run page has no task list (READ `kestrel/web/pages/runs_page.py:710-733`)
and a role page has no task or quarantine rows. `Run` has no key to tasks or evaluations, so a run
can only be matched by time window (READ `kestrel/web/pages/runs_detail.py:13-16`).

## What to show

Ids and states only. Every field below is a number, a date, a fixed word or a model name.

| View | Fields |
|---|---|
| Role | role ID, stage, the rule name that set it aside, content version; per evaluation: tier, model, prompt version, verdict, scores, needs-review flag, forced-by, the IDs of corrections and examples used, tokens, time taken, date (READ `kestrel/db/models.py:203-231`) |
| Task | task ID, type, status, attempts of max, retry time, lease time, worker, and the last error cut and scrubbed (READ `models.py:301-325`) |
| Quarantine | row ID, tier, model, attempts, date, and the error class only (READ `models.py:238-248`) |
| Run | run ID, name, track, mode, status, start and finish, counts, and the count of tasks and quarantine rows by status inside its window, marked "matched by time" |
| Settings in effect | the scoring-relevant values by name, passed through the diagnostics scrubber (READ `diagnostics.py:389-441`) |

Not shown, in this first version: the prompt text, the model reply, posting text, resume or profile
text, contacts, keys, the zip's contents. The prompt and reply quote the posting and sometimes the
person's own text (READ `diagnostics.py:110-113` says the same of the raw reply). See question 1.

## Where it lives and who sees it

- A setting, off by default: "Show details for support", in Settings next to the diagnostics
  help (READ `kestrel/web/settings_view.py:663`). When off, no query runs and nothing renders.
- On a role: a second fold, "Details for support", under the existing "Show details".
- On a run: a section in the existing run drawer. Tasks of a role appear on the role page, where
  `task.opportunity_id` is already indexed (READ `models.py:343`).
- No new top-level page. This keeps the sidebar quiet and the view reachable from the page it
  describes, as the issue asks.
- Only this computer. The routes use `LOCAL_ONLY` (READ `kestrel/web/auth.py:256-274`), and the
  route-table contract test must list them (READ `tests/test_local_only_routes.py:42`). A phone or
  other device sees "Shown on this computer only.", as About this install does (READ
  `kestrel/web/install_id_view.py:24`).
- Confidential mode: the current employer goes through the existing redaction map (READ
  `kestrel/web/redact.py:18-47`) in any name shown.

## How it fits the diagnostics flow

The zip stays the way a person hands over state. The view is for the person at the keyboard: the
owner on their own install, or a user on a call who reads out IDs. It adds a "Copy" button that
puts the same plain text on the clipboard. Nothing is sent. The panel and the zip should share one
row builder, so a task line in the panel and in `summary.json` cannot drift apart. Build it as a
function in `diagnostics.py` that both call (INFERRED).

## Risks

1. Leak through free text. `last_error` and `Run.notes` can carry a posting phrase. Mitigation:
   scrub, then cut (READ `diagnostics.py:437-441`), and an allowlist test per field.
2. A remote device reads it. Mitigation: `LOCAL_ONLY` plus a test that a non-loopback request
   gets the refusal and no rows.
3. Drift: a new column appears and is shown by default. Mitigation: the data layer builds rows from
   an explicit field list (the rule in D-SEC-20), never from `row.__dict__`.
4. A wrong picture. Run to task is a time match, not a join. The panel says so in words.
5. Off by default can hide it from the one person who needs it. The setting needs a one-line
   pointer in About "Something wrong?" (READ `about.html:137-156`).

## Minimal first slice

Role page only: the setting, the "Details for support" fold with evaluation rows, task rows and
quarantine rows (no raw text), and Copy. Run view follows as slice 2 (small, reuses the builder).

Touches (INFERRED): new `kestrel/web/support_view.py` (read-only, allowlisted); new partial
`partials/support_role.html`; one include in `role_tab_evaluation.html`; one route in
`kestrel/web/pages/role.py`; one boolean in `kestrel/config.py` and its Settings toggle; the guard
list in `tests/test_local_only_routes.py`; new tests (allowlist, local-only, off means no query,
confidential mode, copy text); a line in SPEC-INTERFACES and a Help article.
Off limits: scoring prompts, schemas, worker, queue, migrations (no schema change needed).

Size: slice 1 about 2 days of builder time plus review; slice 2 about 1 day. Risk class:
medium. It only reads and sends nothing, but it is a privacy read path. A Sonnet builder with the
allowlist invariant stated in the brief is allowed under the model-by-risk rule; the review should
be Opus and aimed at the allowlist.

## Questions for the owner

1. Should a later slice show the prompt and reply JSON, behind a second "Show model text" step that
   says it contains posting text? The role 332 check needed them.
2. Is a Settings toggle enough, or should the view also need a typed phrase or a restart?
3. Should the view be allowed on a second device in the same home, or this computer only (proposed)?
4. Should the run drawer wait for slice 2, or ship with slice 1?
5. Is a plain-text "Copy" enough, or should it also save a small file like the zip does?
