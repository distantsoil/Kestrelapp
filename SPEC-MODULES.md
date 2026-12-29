# Kestrel — Module Specification

> Functional modules built on the core engine in `SPEC.md`. Read `SPEC.md` §0-§4 first;
> everything here assumes that data model and those principles.

| § | Module |
|---|---|
| 1 | Document engine — parametric resume and capability statement |
| 2 | Research, contacts, and the networking graph |
| 3 | Interview preparation and the story bank |
| 4 | Negotiation and offer analysis |
| 5 | The learning loop |
| 6 | Intelligence — compensation, ghost jobs, liveness |
| 7 | Analytics |

---

## 1. Document engine

One source of truth per track. Every output document is a function of pre-authored content and a
selected configuration. Nothing is generated from scratch.

### 1.1 The parametric model

```
document(config) -> HTML -> PDF

config = {
  "layout": "executive",
  "summary": "transformation",
  "slots": {"r1b1": "cost", "r1b2": "security", "r1b3": "hide", "r2b1": "scale"},
  "skill_groups": {"identity": true, "security": true, "networking": false},
  "emphasis_order": ["r1", "r2", "r3"],
  "redact_orgs": false,
  "font": "Cambria",
  "header_align": "center",
  "accent": "#1F3A5F"
}
```

`font` and `header_align` are optional and presentation only (D-DOC-1): absent, the layout's own
default applies. `font` is one of a fixed list of fonts that ship with Windows and render in Edge
(Georgia, Cambria, Garamond, Calibri, Arial, Segoe UI; `kestrel.docs.styles.FONTS`); any other
value is ignored, never written into the stylesheet. `header_align` is `left` or `center`.
`accent` (D-DOC-4) is the color of headings, rules and markers: exactly `#rrggbb`, anything else
ignored. Precedence: the config's `accent`, else the master's saved `look.accent`, else the
layout's own. The Documents page offers presets (Navy, Slate, Forest, Burgundy, Charcoal, Teal,
Orange) and a custom hex value, and saves the choice on the master.

**Invariant, and the most important correctness property in the system:** the renderer emits
`doc_variant.text` byte-for-byte. No model output ever reaches a PDF. If a variant needs
rewording, the operator edits it in the UI and it becomes canonical for every future render.

### 1.2 Schema

**`doc_master`** — `id`, `track`, `name`, `doc_kind` (`resume` | `capability_statement`),
`header` json (name, contact, links), `summary_variants` json (`[{key, text}]`), `skill_groups`
json (`[{key, label, items[], default_visible}]`), `is_active`, `look` json (`{accent}`,
D-DOC-4), and four optional sections (D-DOC-3), each a json list of the operator's typed entries:
`education` (`institution`, `credential`, `field`, `dates`, `detail`), `certifications`
(`name`, `issuer`, `year`, `credential_id`), `licenses` (`name`, `issuer`, `year`), `projects`
(`name`, `role`, `dates`, `description`, `link`). The first field of each is required. These are
printed exactly as typed, by every layout, only when non-empty, and are never part of the P3
selection schema: present means included. A layout's `section_order` may name them
(`education`, `certifications`, `licenses`, `projects`); any it does not name follow the rest in
that order. `education` also prints legacy `credential` sections under the same heading.

**`doc_layout`** — `id`, `key` unique, `label`, `description` (shown to the model during
selection), `template_file` (stored but never read; unused), `section_order` json, `max_roles_shown`.

Ship eight:

| key | doc_kind | shape |
|---|---|---|
| `executive` | resume | summary, experience, skills, education. Two pages. |
| `condensed` | resume | one page, top two roles, no summary |
| `technical` | resume | skills promoted above experience |
| `classic` | resume | traditional: summary, experience, education and credentials, skills |
| `modern` | resume | summary, experience, projects, skills, education |
| `compact` | resume | dense one-page fit: summary, skills, experience, credentials |
| `capability` | capability_statement | positioning, service lines, proof engagements, differentiators, contact |
| `capability_short` | capability_statement | one page, three service lines, two proofs |

Each layout also has its own look (D-DOC-1, `kestrel.docs.styles.LAYOUT_STYLES`), so they
read as different documents and not one stylesheet with different sections. Every look draws its
headings, rules and markers from the accent (`--accent`); the column below is each layout's
default accent:

| key | look | default font | name and headline | default accent |
|---|---|---|---|---|
| `executive` | small caps headings, generous spacing, thin rules | Cambria | centered | `#222222` |
| `condensed` | smaller type, tight spacing, dates inline, one page bias | Calibri | left | `#111111` |
| `technical` | modern: sans serif, accent headings and rules | Segoe UI | left | `#D4622A` |
| `classic` | traditional: serif, uppercase name over a double rule | Garamond | centered | `#222222` |
| `modern` | clean: sans serif, name in the accent, short accent bars | Calibri | left | `#1F3A5F` |
| `compact` | dense: small type, dates inline, accent band headings | Arial | left | `#333333` |
| `capability` | classic: serif, uppercase headings, simple rules | Georgia | left | `#222222` |
| `capability_short` | condensed | Arial | left | `#111111` |

A layout the operator adds under another key reads classic. Startup seeding inserts missing
shipped layouts and brings an existing shipped row's label, description, section order and role
cap up to date; rows under other keys are never touched. There is no two-column layout: a second
column needs either a layout table or a floated column, and both break ATS reading order.

**`doc_section`** — a role on a resume, or a service line / proof engagement on a capability
statement. `id`, `doc_master_id`, `section_kind` (`role` | `service_line` | `proof_engagement` |
`credential`), `org_label`, `org_label_redacted`, `title`, `start_date`, `end_date`,
`context_line` (one line of scale and scope, always shown), `sort_order`.
`org_label_redacted` and `hide_names` are set by the operator (D-PRIV-1): the role editor's
"This is my current employer" box with its "Show it as" field and its names-to-hide chips, or the
import's opt-in for an open-ended newest role. At most one employer per `doc_master` is current;
confidential mode hides exactly the listed names. Matching runs on the text as a reader sees it
(NFKC compatibility forms, and every Unicode format character, variation selector and the
combining grapheme joiner ignored), so neither styled letters nor invisible characters can hide a
name; only the matched span is replaced, and other visible spellings stay exact (#210).

**`doc_slot`** — `id`, `doc_section_id`, `key` (stable, e.g. `r1b2`), `sort_order`, `optional`,
`default_variant_key`.

**`doc_variant`** — `id`, `doc_slot_id`, `key`, `text` (verbatim, as it will print), `tags` json,
`derived` bool (true if it originated as a model rephrasing during import).

**`doc_render`** — `id`, `opportunity_id` nullable, `doc_master_id`, `config` json, `rationale`
json (per-slot model reason), `template`, `pdf_path`, `filename`, `page_count`,
`defaults_used` bool, `created_at`.

### 1.3 Selection flow

1. Selection runs on demand: `kestrel render <master> --opportunity <id>` or the Tailor page on
   the role, and as the first step of a suggested tailored resume, which every Shortlist and
   Generate tailored resume queue (1.7). A verdict alone, without a Shortlist, queues nothing.
2. The prompt receives the key requirements from evaluation Block B (employment) or the
   engagement thesis from Block B (consulting), plus, for each slot, the available variants as
   `{key, tags, text}`.
3. The model returns `{layout, summary, slots, skill_groups, rationale, coherence_check}`.
4. **The schema is generated dynamically per `doc_master`, and this is not optional.**

   A generic schema using `"slots": {"type": "object", "additionalProperties": {"type": "string"}}`
   is an open-ended map. Constrained decoding gives the model no guidance on the valid key set,
   `{"slots": {}}` is grammar-valid but validation-invalid so it burns a repair on every call,
   and a hallucinated variant key is only caught after the fact. This is the schema protecting
   the single most important invariant in the system, so it must make the failure structurally
   impossible rather than merely detectable.

   Build it at call time from the live catalog:

   ```json
   "slots": {
     "type": "object",
     "required": ["r1b1", "r1b2", "r2b1"],
     "properties": {
       "r1b1": { "type": "string", "enum": ["cost", "scale", "security"] },
       "r1b2": { "type": "string", "enum": ["security", "compliance", "hide"] },
       "r2b1": { "type": "string", "enum": ["migration", "vendor"] }
     }
   }
   ```

   `"hide"` appears in the enum only where `slot.optional` is true. `skill_groups` and
   `rationale` are generated the same way, with explicit `properties` keyed by the real group and
   slot keys. `layout` and `summary` become enums of the real available keys.

5. **Validation remains strict as a second line of defense**, because a backend running
   `json_object` mode rather than `json_schema` has no grammar to enforce anything. Every
   returned slot key must exist; every value must be a known variant key for that slot, or
   `"hide"` where optional. A hallucinated key is a validation failure surfaced in the UI,
   **never a silent fallback**. On repair failure, render with defaults and set `defaults_used`,
   flagged prominently.
6. Render, produce PDF, store the render with its rationale.
7. The operator reviews: chosen variant beside each alternative, with the model's reason, one
   click to swap. **Every swap writes a `selection_override` row** (§5.1).

### 1.4 Rendering

- Jinja2 template producing semantic HTML with a print stylesheet
  (`@page { size: Letter; margin: 0.5in }`).
- Playwright `page.pdf(print_background=True, prefer_css_page_size=True)`, with **explicitly
  empty `header_template` and `footer_template`**.
- **ATS safety rules the template must obey:** single column body, no text inside images, no
  tables used for layout, real Unicode bullets, selectable text, standard section headings
  (`Experience`, `Education`, `Skills`).
- **A PDF that leaves says what the page says now (D-DOC-39781 to D-DOC-39784, D-DOC-39787, D-DOC-39788).** One
  function, `kestrel/docs/stored_pdf.py::current_pdf`, makes and keeps every stored PDF (a resume, a
  capability statement, a letter, a prep pack). The file's name carries a digest of the page it was
  printed from, and that name is the only record of it. A download hands over the stored file when
  its name matches the page as it would print now, else a new print. A print is written under a
  temporary name in the same folder, read back, and moved into place; a finished file is never
  written over. The page is read again under the database's write lock just before the row is
  saved: when it changed, the print is made again, three times at most, and then refused. When no
  PDF can be made the person is told; the older file is never handed over. Each keeps
  its newest file only: the older ones go once the new one is on record, and all of them when it is
  deleted. A file that is open in another program goes at the next save or start.
- **Privacy:** no generator string in the HTML, no organization name in PDF metadata (see
  `SPEC.md` §9). `redact_orgs: true` swaps the marked current employer's `org_label` for its
  `org_label_redacted` everywhere it appears in the document; other employers print as written
  (D-PRIV-1).
- A `?preview` route renders the identical HTML in the browser. Not an approximation.
- **Page-count guard:** count pages after generation; over `settings.docs.max_pages` warns and
  suggests which optional slots to hide. The suggestions are every optional slot that is currently
  shown, in catalog order. They are not ranked by confidence; the selection prompt returns no
  per-slot confidence to rank by.
- Filename: `{LastName}_{Org}_{RoleSlug}.pdf`.

### 1.5 Import

The operator uploads (.docx preferred, .pdf, .md, .txt, .doc) or pastes an existing resume or
capability statement. It is converted to markdown, shown to the operator, then mapped by
`PROMPTS.md` P7 **by line reference** (D-IMPORT-3): an outline call finds the summary, roles and
skills, then one call per role maps its bullets, and the app copies the referenced lines.

- Every imported variant is the operator's own text, copied byte for byte; the model never
  writes resume text. The verbatim check still runs and flags anything non-verbatim in red.
- An invented or out-of-role line reference is an error shown to the operator, never defaulted.
- A bullet line that no slot took is listed in the review ("not placed in any slot").
- Import creates one variant per slot. Alternate wordings (at most two `derived: true` per slot,
  never changing a number, scope, technology, name or timeframe) are suggested per slot on
  demand and added one at a time by the operator.
- Proof points are extracted at the same time and written to the profile; a metric is kept only
  when it appears in the bullet.
- PDF conversion drops repeated page headers, footers and page numbers. It never joins a
  wrapped line to the bullet above (D-SCORE-31): a wrapped bullet arrives as two lines, the
  warning says so, and the operator joins them in review. A soft line break inside one Word list
  item is that item's own line and is joined. The review screen says .docx gives the cleanest
  result.
- The import reports its stages (Uploading, Reading, Processing) and a failed proposal can be
  retried on the text already read.
- **Nothing writes to the database until the operator accepts the proposal.**

**Editing after import (D-UI-29).** The Documents tab adds a role (company, title, dates,
context line, and its first bullet, which is required) at the end of the master, and adds a
bullet at the end of any role. Both store the operator's text as the slot's one `original`
variant, `derived: false`, and generate a slot key from the text's first words, unique across the
master (`r2_led_the_migration_of`). Removing a bullet or a role asks for confirmation and deletes
its variants with it; an empty master is allowed. Slot and variant keys are internal identifiers:
the tree shows "Bullet N" with a readable label and keeps the keys as tooltips and data
attributes.

**Assessment (D-DOC-2, `PROMPTS.md` P13).** "Assess this resume" sends the master and the
operator's own target titles and must-haves to the tier 2 model and shows overall fit, strengths
(citing bullets), gaps a hiring manager for those titles will look for, and bullets to
strengthen with the reason. It is advisory and displayed only: no replacement text exists in its
schema and nothing it returns is stored or rendered. The page names the model that ran it.

### 1.6 Cover letters and engagement outlines

Generated prose is permitted here, under constraint.

**Cover letter** (employment): every factual claim must trace to a proof point or a doc variant;
the prompt supplies only those and forbids asserting anything else. 250-350 words, markdown, in
an editor, operator edits before rendering. A `claims_used` array is returned and every entry
must resolve to a real key; any that does not flags the draft "unverified claims present". A
banned-phrase check runs on the body. A number or name in the body that the person's own text
does not support is marked unverified. A length of time ("three years") is supported only by the
same value and unit in their text, never by a bare number elsewhere ("3 warehouses"), and a
promise about when they can start, relocating, travel, sponsorship or pay is supported only when
their own text makes it (D-LETTER-9). "The person's own text" is everything of theirs the prompt
carried: proof points, resume lines, headline and narrative. The employer's name is not an
unverified claim unless the sentence places the person there in the past. The promise check matches known wordings, so its silence is not a guarantee that
no promise was made (D-LETTER-10).

**Engagement outline** (consulting): situation, proposed scope, phases with durations, named
deliverables, commercial model (day rate × days, or fixed fee, or retainer), assumptions, and
explicit exclusions. Same claim-tracing constraint. **It is an outline for a conversation, not a
priced proposal**, and the UI says so.

**Voice and closing (D-UI-241, prompt `cover/v3`).** The letter is written as the person, in the
first person, to the employer. The model writes "Dear Hiring Team," and the body only; Kestrel adds
"Sincerely," and the person's name from the local profile whenever it renders the preview, the saved
view and the PDF, so the name is never in an online payload. The most significant gap gets one
forward-looking first-person sentence. The user message gives evaluation notes as guidance, not
labeled text to repeat. A reply that speaks of the person in the third person ("the candidate",
"the applicant") gets the one repair attempt with a short reason, then fails clearly (hard rule 3).
A number or name found only in the posting is flagged only when its sentence claims it for the
person (I, my, me, we, our); one found in neither the person's text nor the posting is always
flagged; the posting is never a grounding source. The engagement outline (`engagement_outline/v3`)
is written as the consultant ("I" or "we") to the organization ("you").

**The saved draft (D-UI-239, D-LETTER-1).** A draft is a `letter` row with its PDF render
attached, so it survives a reload and the Documents tab offers "Open draft":

**`letter`** — `id`, `render_id` (fk `doc_render`, unique, deleted with it: the render record the
PDF, its file name and page count are attached to, and the id the role page's links carry),
`opportunity_id`, `pursuit_id` nullable (the application), `kind` (`cover_letter` or
`engagement_outline`), `status` (`current`, `proposed`, `previous` or `older`; at most one
`current` per role and kind, held by a partial unique index), `body_md`, `generated_md`
(the text as drafted), `claims_used` json, `flags` json (the plain-writing marks), `prompt_version`,
`word_count`, `edited`, `extras` json (the document pick it was drafted from; an outline's
assumptions, exclusions and commercial shape), `created_at`, `updated_at`. A letter saved by an
earlier version as a render record (its text in `doc_render.config`) is moved into this table by
migration 0028 and opens as before; the render keeps its PDF. A role with several
such letters gets the one its application points at (else the newest) as `current`; the rest become
`older`, which nothing shows or undoes (0.7.5 showed only the newest). The move is safe to run again
and a value it cannot read is stored empty, never stopping the rest (D-LETTER-5).

The prompt carries only the person's proof points, the resume lines chosen for the role and, for a
cover letter, accepted stories, each with the key a claim must cite.

**Stories as a source (cover letter, D-LETTER-2).** The story bank is a second allowed source.
Only an accepted story (one the person wrote or edited: canonical and `operator_edited`) is ever
supplied; a proposed story is never in the prompt, so a claim naming it does not resolve. A story
has its own claim key (`story-<id>`), its source shows on a click like any other, and the prompt
gets at most the title, the first action sentence and the result of each story, never the whole
story; the ask-first panel names those parts. A claim resolves only to a key the prompt actually
carried (`extras.sent_keys`): the key of a real story or proof point that was not sent is
"unverified claims present" (hard rule 2). While a role's current letter uses a story, the role
holds one `story_usage` row for it (question "Cover letter") and the story's `use_count` counts it
once; when the letter stops using it (a new draft, an edit that removes the sentence that traced to
it, a discard, or the resume it came from being deleted), the row goes.

**Length guards (cover letter, D-LETTER-3).** (1) Input: at most 3 proof points or resume lines in
total and 2 stories per letter, chosen by how many words they share with the posting and the
title; the rest are not sent. (2) The output cap stays the prompt's `max_tokens`. (3) A body over
350 words or four paragraphs (the greeting line is not a paragraph) triggers one request to
shorten it, which is the same single re-ask the plain-writing check uses (the ask-first panel names
it). (4) A draft still too long is kept and marked "Over length (N words, limit 350)" (or "Too many
paragraphs (N, limit 4)"); Kestrel never cuts it and never rejects it. (5) The editor shows a live
word count with the limit, a soft warning above 350, and refuses to save above 600 words, and the
server refuses the same (the typed text stays in the editor). (6) The PDF must fit one page: the
Preview makes the PDF and says so when it runs past one page, before it is saved; the font is never
shrunk. (7) Draft again does not feed the old draft to the model.

**Draft again (D-LETTER-4).** Draft again asks first, then goes the same way as a first draft (an
online model shows the ask-first panel again). The new draft is saved as `proposed` beside the
current one, which stays as it is, in Documents and attached to the application, until the person
chooses "Keep new draft" (the old one becomes `previous`) or "Keep previous draft" (the new one is
deleted). After keeping the new one, Undo brings the previous draft back exactly as it was and
deletes the newer one; it asks first, like Discard, saying that the current draft and any edits to
it are deleted, and it acts only on the draft named on screen. While a draft for the role is being
written, Undo and Keep previous wait. A draft that finishes when the role already has a current one
waits as `proposed`; it never replaces the current one by itself (D-LETTER-5, D-LETTER-7). Discard
still asks first and removes the draft and any previous one. On this computer the
draft starts with no consent step; an online model first shows the ask-first panel (what is sent,
what is not, the model and service, the plain-writing re-ask sentence) and nothing is sent until the
confirmed form is posted, checked again on the server for every call including the re-ask. The
draft has a check view (dotted underline: a claim traced to the person's own text, with its source
on a click; solid underline: unverified, "remove it or add it as a proof point"; stock phrasing
highlighted), an Edit text tab (markdown, word count against 250 to 350, or 600 to 900 for an
outline; Save confirms; Discard asks first; a cover letter over 600 words is not saved), and a Preview that is one true-size page scaled, with
Download PDF and a warning while an unverified claim remains. A failure shows one fixed sentence;
a reply that fails its schema twice is quarantined with the raw reply kept.

**The system never sends either.**

### 1.7 Suggested tailored resume, with lines drafted from stories (issue #242)

A shortlisted role gets a suggested tailored resume without being asked for, and the person's
accepted stories may offer new resume lines. A drafted line is a suggestion until the person
approves it; nothing reaches a resume, a preview, a PDF or an export that is not either the
person's existing line, word for word, or a line they approved (D-DOC-961 to D-DOC-967).

**Invariant.** Every line in a generated resume is the person's existing `doc_variant.text`, byte
for byte, or a story-drafted line the person approved, stored as a new `doc_variant` with exactly
the approved text. A pending draft is stored outside the catalog and the render config, so the
selection schema, the preview, the PDF and every export cannot see it.

**Trigger.** Every Shortlist, whatever the score, goes through one function (the add-to-list
service every Shortlist path calls: the role page, the Pipeline decision and its bulk action, the
actions panel and the extension) and queues one `resume_suggest` task for the role; a live task is
joined, never doubled. Bulk Shortlist queues one per role. **Generate tailored resume** on the role
page queues the same task on demand. Removing the role from the shortlist cancels a task that has
not started; approved lines are never removed.

**The task** (a `task` row, resumable, drained by the serve worker after the scoring tiers, like a
letter draft):
1. The resume master is the newest active resume master for the role's track; Generate offers a
   choice when there are several.
2. Selection of existing lines runs exactly as 1.3 (P3, the per-slot enum schema, `docsel`), and
   the render is stored as 1.3 step 6 stores it.
3. The story step (PROMPTS.md P18, `tier3`): candidates are accepted stories only (canonical and
   saved by the person, as cover letters use them, 1.6), ranked against the posting, at most
   five (owner, item 81, 2026-12-01: "Up to 5"). A story that already has an approved line is
   skipped (one story gives one line; that line is reused by selection like any other). A story whose earlier draft was refused stays a
   candidate, and the refused text is dropped as a repeat (step 4). Each story is sent as
   numbered sentences, leaving out every sentence that still carries a #216 suggestion mark
   (SPEC-MODULES 3.1). Numbers run on across the stories of one call (1, 2, 3 for the first
   story, 4, 5 for the second), so a number names one sentence of one story. The schema is built
   per call: the story key is an enum of the stories sent, the section an enum of the master's
   role sections, each cited sentence an enum of all the numbers sent (one enum, because a
   per-story enum would need `oneOf`, which constrained decoding cannot use); validation then
   rejects a number cited under a story it does not belong to. A draft citing anything else is
   impossible or rejected.
4. Every draft is checked by script, never by a model, in this order:
   - **Length:** no longer than the longest existing line in that section, and never over 220
     characters. A longer draft is dropped, never cut.
   - **Facts:** every number, date, proper name, job title, company and certification in the draft
     must appear in the sentences it cites (names may also come from the person's resume). A
     draft that fails is dropped and never shown; only a count is logged.
   - **Wording:** the #216 sentence check (story_grounding) compares the draft with the person's
     own text: resume lines, proof points, notes and the cited sentences themselves (unmarked
     sentences of a story the person accepted are their own text; the check adds them). A
     sentence it does not support is shown with the same suggestion mark a story draft gets; the
     draft is still offered and the person may use it. Marks never delete.
   - **Repeats:** a draft that repeats an existing line or a refused draft for the same story is
     dropped.
5. What is left is stored as `story_line_draft` rows (pending) beside the render.

**Approval** on the Tailor page. **Use this line** (or Edit, then save) adds, in one transaction,
a new optional slot in the drafted section holding one `doc_variant` whose text is exactly what the
person approved; the draft records the variant and the story it came from; this render picks it
and is marked stale. The approve step itself only writes rows (it flushes; the route commits) and
never makes a file; the route makes the PDF again after the commit, as a swap does. Approving a
draft twice adds no second line. Later roles may pick that line like any other, with no new
question. **Not this** records a refusal, and that draft for that story is never offered again.

**Routes and the queue.** Like the cover letter: `GET /opportunities/{id}/role/tailored-resume/start`
opens the ask-first dialog (online) or starts at once (on this computer), `POST
/opportunities/{id}/role/tailored-resume/generate` queues or confirms (online: with `confirmed=1`
and the consent fields the dialog carries, checked again on the server), and `GET
/opportunities/{id}/role/tailored-resume/status` answers the role's state. The drain runs queued
tasks one at a time until none can be leased (held tasks are left alone) and returns how many it
ran; its optional `stop` is an `asyncio.Event`, checked before each lease. Each task's send is
judged on the settings as the setting rows hold them when that task runs, never on settings
passed in or loaded earlier, and the client checks again before every request.

**Consent.** On this computer the task runs by itself. On an online model the task is queued held
and is never leased until the person confirms this send in an ask-first dialog that lists exactly
what is sent: the resume line texts and posting summary for the selection, and per story the
numbered sentences and the posting excerpt for the drafting. One confirmation covers both
destinations; a changed model or destination holds the task again; an online task that may
already have sent is never run again by itself. A confirmed task whose send is no longer allowed
when it runs (online switched off, On this computer chosen, another model) is held again, never
sent and never moved to this computer by itself; the role shows it waiting, and Generate on this
computer replaces it and runs at once. Nothing is sent without that confirmation,
including retries and repairs, and every send also passes the one gate for online sends (online
models in use at that moment). The standing disclosure text does not change. Confidential mode
codes the current employer before anything is sent, as everywhere else, and the checks run on the
restored text.

**Never acts externally.** It drafts and hands over; it never applies, sends or submits anything.

---

## 2. Research, contacts, and the networking graph

### 2.1 Company research

**`org_research`** — `id`, `org_id`, `summary_md`, `signals` json, `unknowns` json,
`angle` text, `sources` json, `researched_at`, `ttl_days`, `insufficient_sources` bool.

Source acquisition, in order, passing whatever is obtained to the model with its URL:

1. **Direct fetch of company URLs.** From `org.url` plus conventional paths: `/about`,
   `/careers`, `/team`, `/leadership`, `/news`, `/blog`, `/investors`. httpx first, Playwright
   (`channel="msedge"`) on a JavaScript shell.
2. **The ATS board itself**, which usually carries a company blurb and reveals every open role.
   A company posting five IT roles at once is a signal regardless of what they are.
3. **SEC EDGAR** for public companies: recent 8-K and 10-K risk factors. Free, verified, and the
   most factually reliable source available.
4. **Optional SearXNG** at `settings.research.searx_url`, which the operator may already run.
   Skipped when unset.
5. **Operator paste.** A text area on the research page. **This is the guaranteed path** and the
   reason the feature is never network-blocked.

The model **synthesizes supplied excerpts and does not browse.** Every substantive claim carries
a `source_index` resolving to a supplied excerpt. Fewer than two sources returns
`insufficient_sources: true` rather than a synthesized answer.

Signals are categorized (`ownership`, `funding`, `growth`, `layoffs`, `leadership_change`,
`tech_direction`, `culture`, `compliance`, `m_and_a`, `risk`) and **written back onto the `org`
record**, so they accumulate across every opportunity at that organization and feed the
consulting track's multi-signal promotion rule.

**Company summary (P16, D-UI-123, D-LLM-9).** The company page (`SPEC-INTERFACES.md` §2.1
`/orgs/{id}`) opens with a short summary written from the same public sources, so the operator
reads three or four sentences instead of the research memo. It is a separate, cheaper pass than
P5: P5 is the deep synthesis behind a role or a Research click; P16 is a labeled overview that
exists for every company the operator opens or follows.

**`org_summary`** — `id`, `org_id`, `sentences` json (an ordered array of `{text, source_indexes}`),
`tags` json (an array of `{key, text, source_indexes}` with `key` one of `does`, `serves`,
`direction`, `hiring`; a tag is left out when the sources do not say), `sources` json
(the excerpts used: `{index, url, title, kind, fetched_at}`), `model`, `prompt_version`,
`generated_at`, `insufficient_sources` bool, `source_count` int, `status` (`ok` | `insufficient` |
`quarantined`).

- Sources are acquired exactly as in the list above (direct fetch of company URLs, the ATS board,
  SEC EDGAR, optional SearXNG, operator paste), politely and with `robots.txt` respected, and
  refreshed about once a week; **no new fetch behavior** is added by the summary. The company page
  can show a source list only from this set.
- Fewer than two sources: `insufficient_sources` is true, **no model call is made**, and the page
  says "Not enough public information to write a summary yet. Kestrel found N sources."
- **The model summarizes supplied excerpts only; it does not browse and never invents.** Every
  sentence carries at least one `source_index` that resolves to a supplied excerpt, and the page
  shows it as a numbered marker that opens the source and the date it was seen. Any figure, name or
  date in a sentence must appear in one of the excerpts it cites. A failure of these checks is a
  validation failure: one repair call, then a quarantine row (`tier` 16, raw response kept) and the
  page keeps the previous summary or shows the not-enough state, never an unsourced sentence.
- Contacts and people names come only from the supplied excerpts and are not part of the summary.
- A **Refresh** control queues a new `org_summary` task (resumable, a `task` row). A stale summary
  (older than `ttl_days`) is labeled with its date.
- It runs on the tier-2 model. When Tier 2 is a hosted model, nothing is sent until the operator
  presses Refresh (no automatic pass sends data online without a user action, as P15).
- The page labels it "Written by the AI on this computer" (or names the online model), says it
  "can be wrong, so check the sources", and never presents it as a fact table: the public facts
  (headcount, headquarters, filings) are shown separately with their own sources.
- Public pay on the company page is arithmetic over `comp_observation` rows (§6.1) scoped to the
  organization, with the usual under-five rule, not model output.

### 2.2 Contacts

**Background work (D-UI-167).** Role-page Company research and Find contacts enqueue
`org_research` and `org_contacts` task rows, respectively. The worker drains them together on
Tier 3 after Tier 2 work, never beside another model tier. Progress and Cancel appear in the
Role page's Organization tab. A restart reclaims unfinished leases; results and completion
commit together so a restart cannot duplicate contacts or lose completed research. Cancel
stops in-flight work and discards uncommitted results. Existing results remain visible.
Online approval is bound to the configured backend, URL and model. The worker reloads settings
and checks Hosted mode and confidential handling again before sending. A changed destination
or missing approval holds the task for a new explicit action, never silently sends it.

**`contact`** — `id`, `org_id`, `name`, `title`, `contact_type` (`hiring_manager` | `recruiter` |
`peer` | `exec` | `referral` | `board` | `pe_operator`), `linkedin_url`, `email`, `phone`,
`source`, `source_url`, `confidence`, `notes`, `relationship` (`none` | `weak` | `known` |
`strong`), `last_contacted_at`, `created_at`.

Discovery rules, enforced in validation, not just in the prompt:

- **Never invent a person.** Every contact must carry a `source_index` resolving to supplied
  text.
- **Never construct or guess an email.** If it is not present verbatim in a source, it is null.
  No pattern-guessing from a domain. The LinkedIn connections import (§2.3) **never stores an
  email address**: the column is dropped when the file is read.
- Rank by usefulness for this opportunity: hiring manager for the function beats generalist
  recruiter beats peer beats unrelated executive. For consulting: economic buyer beats
  operating partner beats functional lead.
- Confidence is honest. Inferring "probably the hiring manager" from a title alone is medium at
  best.

**`outreach_draft`** — `id`, `opportunity_id`, `contact_id`, `channel` (`linkedin` | `email` |
`other`), `subject`, `body`, `status` (`draft` | `copied` | `sent_manually` | `discarded`),
`created_at`. Drafts only. LinkedIn messages capped at 300 characters. **The system never
sends, and no automation touches any social platform.**

### 2.3 Networking graph

**`connection`** — the operator's own network. `id`, `contact_id`, `how_known`, `strength`,
`last_interaction_at`, `notes`.

**`interaction`** — append-only. `id`, `contact_id`, `opportunity_id` nullable, `kind`
(`message` | `call` | `meeting` | `email` | `event`), `direction`, `occurred_at`, `summary`,
`outcome`.

**Seeding: the connections import (D-UI-115).** The operator exports their LinkedIn connections as
CSV (a legitimate first-party data export offered by the platform; **no scraping, no automation,
Kestrel never signs in to LinkedIn**) and imports it from Settings > Your data > Your contacts
(`SPEC-INTERFACES.md` §2.6). Fields read are name, company, position and connected-on date. The
file's email column is **dropped at read time and never stored**, so a contact created by this
import has `email` null. The preamble lines a real export prepends (the "Notes:" lines and a blank
line) are skipped. Nothing is stored until the operator presses Apply. All of it stays on the
operator's computer; the import is a single first-party file the operator chose, not "public data"
in the sense of hard rule 7, and holds only the fields above.

Two tables record it:

- **`contact_import`** — `id`, `imported_at`, `file_name`, `row_count`, `n_new`, `n_changed`,
  `n_missing`, `kept_missing` bool. One row per applied import. The file itself is not kept.
- **`connection_position`** — `id`, `contact_id`, `company_name` (as in the file), `org_id`
  nullable, `match` (`sure` | `possible` | `manual` | `none`), `title`, `connected_on`,
  `operator_decided` bool (the operator ruled on this company name, so a later import reuses the
  answer; this tells a remembered Not a match apart from a name that simply had no match yet),
  `first_import_id`, `last_import_id`, `is_current` bool. A person has one current row and zero or
  more earlier rows. The profile URL column is not read either; only name, company, position and
  connected-on are kept.

*Company matching.* Each distinct company name in the file is matched to an `org`. A match is
**Sure** when the normalized names are equal (case, punctuation and common suffixes such as Inc,
LLC, Co and Corp ignored; "&" equals "and") and **Possible** when one name contains the other or
they share their leading words ("Cedar Ridge" and "Cedar Ridge Foods"). A Possible match is
shown for the operator to confirm, change to a similar company, or mark Not a match; the choice
is remembered (`match` becomes `manual` or `none`) and reused by later imports. Contacts the import creates
carry `contact.source` = `linkedin_import`; Remove all contacts deletes only those and their
`connection_position` rows. An unmatched
company is kept for later, and a person with no company is counted but not matched. No fuzzy match
is ever applied silently.

*Phase 1: import and diff.* The first import creates contacts and current positions. A newer file
is compared with the stored state, by name plus connected-on date, and reports **new** people,
people whose company or position **changed**, and people **not in this file**. For people not in
the file the operator chooses to keep them or remove them. Applying writes the changes in one
transaction and records a `contact_import` row.

*Phase 2: history.* When a person's company changes, the earlier position is kept with
`is_current` false and the import that last saw it, so Kestrel can say a person used to work at an
organization. The only history is what earlier imports contained; Kestrel does not look anyone up.

**Warm path finding.** Given a target org, surface in ranked order:

1. **Works here now:** direct connections whose current position matches the org.
2. **Used to work here:** direct connections whose earlier position, from an earlier import,
   matches the org.

Each line shows the person's name, title, how long ago the file was imported and the match
confidence (a Possible match that the operator has not confirmed is labeled as such). This is a
graph query over `connection_position`, no ML needed. **Two further paths are deferred** (see
the private decision log, Deferred): connections at a company that shares an investor with the org (PE
portfolio overlap), and contacts who share a former employer with a known decision maker at the
org. Both need data the import does not carry and raise public-wording questions (Kestrel reads
only a file the operator downloads), so neither is added without a spec decision first. No path is
second-degree.

Nothing here contacts anyone. A drafted note is text the operator copies and sends themselves
(hard rule 1).

---

## 3. Interview preparation and the story bank

### 3.1 The story bank

Every Tier 2 employment evaluation emits STAR+Reflection sketches in Block F. Individually they
are disposable. Consolidated they become the operator's actual interview preparation.

**`story`** — `id`, `title`, `situation`, `task`, `action`, `result`, `reflection`,
`proof_point_key` nullable, `themes` json, `use_count`, `is_canonical`, `operator_edited`,
`embedding_id`, `created_at`, `updated_at`.

**`story_usage`** — `id`, `story_id`, `opportunity_id`, `question`, `created_at`.

**Consolidation.** A `consolidate_stories` task runs on demand and after every N evaluations:

1. Embed every Block F sketch produced since the last consolidation.
2. Cluster by cosine similarity above `settings.stories.merge_threshold` (default 0.88).
3. For each cluster, propose a single merged canonical story to the operator, showing the
   sketches it came from.
4. The operator edits it into their own words. `operator_edited` becomes true and **an
   operator-edited story is never overwritten by a later merge**; new sketches attach to it as
   usage instead.
5. Target 8-12 canonical stories. The UI shows coverage: which common behavioral themes
   (conflict, failure, influence without authority, turnaround, prioritization under
   constraint, difficult stakeholder, technical judgment, team building) have a strong story and
   which have a gap.

**A build runs in short passes (D-STORY-2).** Each cluster is saved in its own commit as soon as
its model call returns, so drafts appear while the build runs and a build cut short keeps what it
wrote. After about two minutes a pass stops between clusters and gives the worker back, so a
search or a letter the person is waiting for runs before the next pass carries on. A cluster
whose merge failed is not sent again by the same build, only by the next one.

**The first run builds once (D-STORY-700).** Pressing Start searching the first time arms one automatic build in the database. After a run has produced its first Tier 2 employment evaluations and the scoring tiers have drained, one `build_stories` task is queued through the same request the Build button uses, and the flag is spent. A run with no deep read leaves it armed; restarting onboarding never re-arms it. With Tier 2 online and no confirmed dialog nothing is queued (the flag is spent, so it never retries unasked). Stories are drafts the person reviews.

**Gap analysis is the point.** Knowing you have no good failure story is more useful than
having forty mediocre ones.

**A draft marks what the person did not say (issue #216, D-STORY-216, D-STORY-217).** Every
sentence of a draft is checked on the person's computer against their own text (resume, proof
points and notes), never against the model-written sketches. A sentence none of it supports is
marked as Kestrel's suggestion and kept as written, for the person to keep, change or remove. A
theme no supported sentence shows is a suggested theme: it does not count toward coverage until
the person keeps it and saves the story. The merge writes a reflection only when a sketch or a
note states one (D-STORY-219).

**Stories the operator writes (D-UI-97, D-UI-121).** The operator can add a story from a gap or
evidence line on a role, from Interview prep, or from Profile > Stories. The sheet has three
labeled boxes (what was the situation, what did you do, what changed), stored as `situation`,
`action` and `result` exactly as typed; `task` and `reflection` stay empty unless the operator
fills them. The story is saved as `operator_edited` and canonical, so no later merge overwrites it,
and Kestrel never rewrites it. "Save and re-score this role" queues a single-role re-score task
that includes the new story. The bank is shown as the Story bank tab of Interview prep and the
Stories tab of Profile; it is one bank.

### 3.2 Prep packs

**`prep_pack`** — `id`, `opportunity_id`, `content_md`, `stories` json (mapped question →
story_id), `questions_to_ask` json, `panel` json, `pdf_path`, `created_at`.

**`mock_session`** — `id`, `opportunity_id`, `mode` (`behavioral` | `technical_leadership` |
`executive_panel` | `consulting_discovery`), `started_at`, `ended_at`, `question_count`,
`mean_scores` json, `transcript` json (ordered `[{question, answer, critique, scores,
unsupported_claims}]`), `notes`.

Generated on demand for a shortlisted opportunity. Assembles: the role summary, the research
signals, the Block B gaps and their mitigations, the mapped canonical stories for the likely
questions, questions the operator should ask (drawn from research unknowns, which is what makes
them specific rather than generic), and any known panel members from `contact`.

Renders to PDF via the same pipeline. Practically, this is what the operator reads on the
morning of the interview.

**Interview questions on Applied (P14, D-INTERVIEW-1).** When the operator marks a role Applied,
a queued `interview_questions` task asks the Tier 2 model for a focused list of likely questions
for that role (`PROMPTS.md` P14), each optionally linked to one of the operator's real stories
and proof points by id. **`interview_question_set`** — `id`, `opportunity_id`, `pursuit_id`,
`prompt_version`, `questions` json, `created_at`, `superseded_at` nullable; one active set (null
`superseded_at`) per pursuit. The trigger is the applied branch of `move_to_status` only, so
every way of marking Applied (the verb button, the stage select, a drag, an offer) fires it once;
a bulk import of past applications does not. Regenerating writes a new set and supersedes the old
one only after the new one validates.

Once a set exists it **supersedes Block F for that role**: the prep pack, the mock interview's
first question and the debrief's predicted-vs-asked hit rate use the P14 set. Block F stays the
source for roles that are not Applied and for any Applied role with no set yet (the task has not
run, or its reply was quarantined).

### 3.3 Mock interview

A conversational loop, not a document.

1. The operator picks an opportunity and a mode: behavioral, technical-leadership,
   executive-panel, or consulting-discovery.
2. The model asks one question at a time, drawn from the prep pack.
3. The operator answers in text.
4. The model critiques against an explicit rubric: structure (did it follow STAR), specificity
   (were there concrete numbers), relevance (did it answer the question asked), length, and
   whether the claimed content matches a known proof point. **It flags any claim the operator
   made that is not in their own proof points**, which catches drift before it reaches a real
   interview.
5. Session stored as `mock_session` with a transcript and per-answer scores, so improvement is
   visible over time.

### 3.4 Debrief

After a real interview the operator captures a debrief: what was asked, what went well, what did
not, who was in the room, next steps, and read on the role. This writes `interaction` rows,
updates `pursuit`, adds any newly discovered contacts, and **feeds the learning loop as outcome
data** (§5.6). Questions actually asked are compared against questions predicted, and the hit
rate is reported in analytics — a direct measure of whether the predicted questions (the P14
set when present, else Block F) are any good.

---

## 4. Negotiation and offer analysis

### 4.1 Schema

**`offer`** — `id`, `pursuit_id`, `base`, `bonus_target_pct`, `equity_description`,
`equity_value_estimate`, `signing`, `benefits_notes`, `pto_days`, `start_date`, `deadline`,
`level_title`, `reports_to`, `location_policy`, `received_at`, `status`
(`verbal` | `written` | `accepted` | `declined` | `expired`), `notes_md`.

For consulting: **`engagement_offer`** — `id`, `pursuit_id`, `day_rate`, `days_committed`,
`duration_weeks`, `payment_terms`, `expenses`, `renewal_terms`, `exclusivity`, `ip_terms`,
`notice_period`, `received_at`, `status` (`verbal` | `written` | `accepted` | `declined` |
`expired`), `notes_md`.

### 4.2 Benchmarking

Grounded in the operator's own accumulated data, not model priors:

- The comp corpus (§6.1) for the normalized title, geography bucket, and organization size band.
- The stated band from the original posting, and whether the offer landed inside it.
- Any competing offers currently open: the offer recorded last for another application on the same track,
  verbal or written, whose application is not closed and whose deadline has not passed.
- Historical: what the operator has been offered before, and what they accepted.

Output is a range with an explicit sample size. **When the sample is under five, say so and
lower the confidence rather than presenting a precise-looking number from three data points.**
The interface words it "Not enough data yet" with the count and hides the bracket, and the same
rule applies before any offer exists: the Offers page's "What roles like yours pay" view shows
ranges against the operator's floor and target with the sample size in words, and "Too few" under
five (D-UI-122).

### 4.3 Scripts

Generated for the standard situations, in the operator's voice, always as a draft to edit:

- Deflecting the first-number question
- Countering below-target with a specific justified number
- Pushing back on a geographic discount
- Using a competing offer without bluffing
- Equity versus cash trade
- Start date and notice period
- Title and level, which for a senior-track candidate is frequently worth more than the base
- Consulting: rate versus scope, payment terms, renewal option, exclusivity

Each script includes the ask, the justification drawn from real proof points, and a stated
walk-away position the operator sets. **The model does not decide the walk-away number; the
operator does, and the model works within it.** With no other open offer recorded, a fixed line that
says so stands above every draft; Copy draft leaves it out (D-LLM-39754).

### 4.4 Offer comparison

When more than one offer is open, a comparison matrix across total first-year compensation,
four-year value, level and scope, reporting line, location and travel, organizational risk from
research signals, and trajectory fit (shown to the operator as career direction). Weights are the
operator's, adjustable live. The matrix states how each money row is computed: first-year total is
base, target bonus, signing bonus and one fourth of the equity estimate; four-year value assumes no
raises (D-UI-122). Judgment rows are the operator's own star ratings shown beside the source
fact; the summary reads "Ahead on ..." and says it reflects the operator's weights and ratings.

Presented as analysis, never as a recommendation to accept. This is a life decision and the
tool's job is to make the trade-offs legible.

---

## 5. The learning loop

The mechanism that makes the system worth more in month six than in week one. All machinery is
built up front; the models it trains come online as data accumulates.

### 5.1 What is captured

**`verdict_override`** — the operator disagrees with a score or verdict.
`id`, `opportunity_id`, `evaluation_id`, `system_verdict`, `system_score`, `operator_verdict`,
`operator_score`, `reason` text, `dimension_corrections` json (optional per-dimension), `created_at`.

**`selection_override`** — a resume or capability slot changed after model selection.
`id`, `doc_render_id` (nullable, FK ON DELETE SET NULL), `opportunity_id`, `slot_key`,
`model_choice`, `operator_choice`, `model_choice_text`, `operator_choice_text` (the wording each
choice key stood for, copied when the row is written), `created_at`. A row outlives its render
(D-DOC-7): deleting a resume detaches the rows (null `doc_render_id`) and keeps them unless the
person ticks "Also forget the N choices Kestrel learned from this resume". Readers skip the
render-dependent parts of a detached row and keep the learning signal.

**`label`** — an explicit gold judgment, usually from the active-learning queue.
`id`, `opportunity_id`, `track`, `score`, `verdict`, `dimensions` json nullable, `rationale`,
`source` (`active_learning` | `manual` | `quick` | `derived_from_outcome`), `created_at`.
A `quick` label is one answer from a Quick round (§5.5, D-LEARN-2): Top pick stores score 5, Yes
score 4, Not for me score 2, and the verdict is derived from that score exactly as for a Detailed
rating. "Not sure" stores nothing. Quick labels count fully toward the 15, 30 and 200 thresholds and
the sidebar count; the separate source exists so they can be weighted or filtered later without a
migration. Undo deletes the row.

**`requirement_correction`** — the operator corrects one thing a posting asks for (D-LEARN-3,
D-UI-290). `id`, `track`, `opportunity_id`, `evaluation_id`, `requirement_text`, `requirement_hash`
(normalized text, so a rescore that reorders rows still finds it: lowercase, letters and digits of
any script plus `+` and `#` kept, everything else one space, so C++, C# and C stay apart, D-LEARN-11), `kestrel_state` and
`operator_state` (`met` | `part` | `gap`), `reason` (`overstated` | `not_me` | `misread` | `all` |
`some` | `none` | `agree`; the one-click answers map to `all`, `some`, `none`; `agree` is "It's a
fair gap", confirming Kestrel's state), `scope` (`person` for every reason but `misread`, which is `posting`),
`note` nullable, `story_id` nullable (FK ON DELETE SET NULL), `basis` (`quoted` | `inferred` |
`none`), `agrees_now` bool, `archived_at` nullable, `story_deleted_at` nullable (set when the
linked story is deleted, D-LEARN-5), `created_at`, `updated_at`. A `person` row
applies to every role on its track whose requirement has the same `requirement_hash` (exact
normalized match; the rescore offer uses the same match, listing the roles first) and is listed in
Profile › Corrections; at most one `person` row per (`track`, `requirement_hash`), and a newer
answer replaces the older. A `posting` row applies to its role only and is archived, never deleted,
when the requirement leaves that posting; a `person` row is never archived by one posting. "Counts on
N roles" is computed live: open (not archived) opportunities on the track whose latest evaluation
has that hash. Rows persist across rescores: when the new read agrees, `agrees_now` is set; when it
disagrees, the operator's state wins. If the linked story is deleted, a Met from `all` or `some`
stops applying (the row falls back to Kestrel's state) and Profile › Corrections shows "The story
behind this was deleted". Removing a row deletes it, with Undo. Corrections are not `label` rows:
they do not count toward the 15, 30 or 200 thresholds or the Calibrate learning history, and they
never change a Tier 0 or Tier 1 keep or kill (hard rule 4). A role's scoring prompt states only its
own `posting` rows and the `person` rows whose hash is among its latest read's requirements (before
its first read, whose requirement text appears on whole words in its description, D-SCORE-7), never
every `person` row on the track (PROMPTS.md P2, D-SCORE-1), and the read records which corrections
it stated (`evaluation.correction_ids`), so its score reads as older exactly when that set changed
(D-SCORE-4). When a correction or its note is part of what an online model receives, the consent
dialog lists it, every line, never cut.

**`outcome`** — what actually happened. `id`, `pursuit_id`, `opportunity_id`, `final_status`,
`furthest_stage`, `days_to_first_response` nullable, `rejection_reason`, `operator_retrospective`,
`recorded_at`.

Every one of these is cheap to capture at the moment the operator is already acting. **The UI
must never present labeling as a separate chore**; it is a one-click side effect of reviewing.

**How the interface asks (D-UI-99).** Calibrate asks "Good match?" and takes a rating of Poor,
Weak, Maybe, Good or Great, stored as `label.score` 1 to 5, with the system's score hidden until
the rating is given. The optional "Tell Kestrel why" stores reason chips and per-dimension nudges
as `label.rationale` and `label.dimensions`, and a verdict derived from the score with the
operator's cutoffs (SPEC.md §7.3). The role page's "Your view" card (Yes or Adjust) and the four
"Not for me because..." reasons in Pipeline write the same records; shortlisting a low score and
hiding a high score for a fit reason are read implicitly as "too low" and "too high". **Bulk decisions are
excluded (D-PIPE-116).** A Pipeline bulk action (Shortlist, Not for me or Mark reviewed on a
selection of roles, including a whole group) applies to every selected role, but it is not the
operator's considered word on any one of them, so it never teaches. A bulk Not for me writes no
`verdict_override` row. A bulk Shortlist or Mark reviewed writes the row that records the state
(the role is decided, so Today stops asking) with `dimension_corrections` = `{"bulk": true}`, and
`labeled_examples`, and so calibration, the reranker and drift, skip every row carrying that
mark. Few-shot reads `label` rows only, which bulk never writes. A single decision on a role
later still teaches, even when a bulk row came first. Skipping a
queue item writes nothing and can be undone. Ratings can be changed later, and a changed rating
replaces the label and is shown as Changed in the history.

**One judgment per duplicate group (D-LRN-1).** Ingest groups copies of one posting
(`opportunity.dedup_group_id`) and keeps every row; a role with no group is its own group. A group
counts as labeled once any copy is rated or overridden, so Calibrate never asks about a second copy
of a rated role and the sidebar badge counts the groups Calibrate can ask about. Training and
calibration read one judgment per group (`capture.labeled_examples`: the most recent across the
copies, an earlier label or override on another copy is superseded, as a later correction replaces
an earlier label on one role), the reranker's rows are one per group, and every sample size shown or
used for a floor or promotion criterion counts distinct groups, not label rows (hard rule 6).
Stored rows are never merged or deleted.

### 5.2 Weight recalibration

When labeled examples reach `settings.learning.min_labels_for_calibration` (default 30):

1. Fit dimension weights to minimize error between `Σ(dimension × weight)` and the operator's
   own score, using ridge regression with non-negativity and a sum-to-one constraint.
2. Report current versus proposed weights, and cross-validated mean absolute error for each.
3. **The operator accepts or rejects.** Never applied silently. The interface shows the weights
   as read-only bars with no manual sliders: the only way a weight changes is an offered
   suggestion, where the operator presses Accept or Not now (D-UI-108). Before offering one, the
   system replays the operator's past ratings with the proposed weights and offers it only if they
   match the operator's calls better. An accepted change can be undone, and "Restore original
   weights" returns the shipped defaults.
4. Store as **`calibration`** — `id`, `track`, `created_at`, `n_samples`, `previous_weights`
   json, `proposed_weights` json, `cv_mae_previous`, `cv_mae_proposed`, `status`
   (`proposed` | `accepted` | `rejected`), `decided_at` — so any regression is traceable and
   revertible.

Runs per track independently. The consulting weights will diverge from the employment weights,
and that divergence is itself informative.

### 5.3 Few-shot example selection

The cheapest large quality win available, and it should be built early.

Few-shot retrieval starts once `settings.learning.min_labels_for_few_shot` (default 15, deliberately
lower than the calibration bar) labeled examples exist.

For every Tier 2 call, retrieve `settings.learning.few_shot_k` (default 3) past evaluations
where the operator either confirmed the score or corrected it, selected by embedding similarity
between the current description and the past one, with two constraints:

- Same track.
- **Diversity across verdicts.** Do not inject three `apply` examples; a model shown only
  positives inflates. Prefer a spread across the score range near the current item.

Injected as compact `{summary, dimensions, holistic, verdict, one-line rationale}`, not full
evaluations, to control token cost. The IDs used are recorded in `evaluation.few_shot_ids` so
any result is reproducible.

Below the minimum label count, run zero-shot and record that. In the interface this stage reads
"use your ratings as examples" and has an on and off switch (D-UI-108).

### 5.4 The learned reranker

Replaces the Tier 1 LLM call once it earns the right.

**Features:** the opportunity embedding (reduced to 64 dimensions by PCA fitted on the corpus),
plus structured features — `seniority_rank`, comp min/max/known-flag, `pre_score`, each soft
signal as a binary, source kind one-hot, `remote_type`, description token count, org size band,
org ownership, `seen_count`, days since posted, and for consulting the trigger event type and
confidence.

**Target:** the operator's score where labeled, otherwise the Tier 2 holistic where the operator
did not override it.

**Model:** `sklearn.ensemble.HistGradientBoostingRegressor`. No torch, no GPU, trains in seconds,
bundles cleanly into a PyInstaller build, and is the correct tool for tabular plus reduced-embedding
features at this data scale.

**Promotion criteria, all of which must hold on a held-out split:**

1. At least `settings.learning.min_labels_for_reranker` labeled examples (default 200).
2. Held-out mean absolute error below `settings.learning.reranker_max_mae` (default 0.6).
3. **Its keep/kill agreement with the operator at the Tier 1 threshold beats the Tier 1 LLM's
   agreement on the same held-out set.** Beating the LLM is the bar, not beating chance.
4. Recall on `apply`-verdict items above 0.95. **Missing a good opportunity is the one error
   that matters**, so the threshold is set for recall and the resulting false positives are
   accepted; they simply cost a Tier 2 call.

Once promoted, Tier 1 becomes a millisecond operation. Items where the reranker's prediction
falls within `settings.learning.reranker_uncertain_band` of the threshold still escalate to the
LLM. The LLM path is never deleted; it remains the cold-start behavior and the fallback.

**Pay with no read (D-SCORE-921).** The reranker never decides a role whose posted pay is not
`floor_comparable` (another currency, an assumed one, a lead's rate not stated per day): its raw
`comp_min` and `comp_max` features would mix units. `try_reranker_tier1` returns before loading the
model, and the role takes the guarded Tier 1 path. Its features, training and promotion are
unchanged; redesigning them for pay in more than one unit is a follow-up.

**`ml_model`** — `id`, `kind`, `track`, `version`, `trained_at`, `n_samples`, `metrics` json,
`artifact_path`, **`pca_artifact_path`**, **`sklearn_version`**, **`feature_names`** json,
`is_active`, `promoted_at`, `promoted_by` (`auto` | `operator`).

Three details that will otherwise bite:
- **The fitted PCA must be persisted alongside the model.** Without it the 64-dimension features
  are not reproducible and the model silently scores garbage after a restart.
- **Pickles are sklearn-version-locked.** Record the version and refuse to load a model trained
  under a different one, falling back to LLM Tier 1 and raising a notification rather than
  loading a mismatched artifact.
- **Set `n_jobs=1`.** joblib's loky backend re-executes `sys.executable`, which inside a frozen
  PyInstaller application relaunches the whole app rather than spawning a worker.

In the interface the reranker is "your own sorting model": it says that Kestrel tests it on the
operator's ratings first, uses it only if it beats the built-in scoring (criterion 3), and stops
using it if it slips, shows since when it has been in use and how often it is checked, and has an
on and off switch. After a failed promotion Kestrel retries every 50 ratings (D-UI-99).

**Drift detection.** Rolling MAE over the last 50 labeled items. Rising past
`settings.learning.drift_threshold` demotes the reranker back to LLM Tier 1 automatically and
raises a notification. Job markets change; a model trained in July should not be trusted
unexamined in December.

### 5.5 Active learning

Each label the operator gives should be the most informative one available.

Rank unlabeled evaluated opportunities by an uncertainty score combining:

- Proximity to the 4.0 decision threshold (a 3.9 is worth far more than a 1.2)
- `abs(holistic - weighted)` divergence
- Reranker prediction variance, once a reranker exists
- Distance from existing labeled examples in embedding space, to cover unrepresented regions
- Recency weighting, so the labeled set tracks the current market

Surface the top ten as a **"Calibrate" queue**: the description on the left and a one-click
rating ("Good match?", Poor to Great) first. The system's evaluation is revealed on the right
only after the operator has rated, so the rating is not anchored on the model's score (D-UI-99);
an optional "Tell Kestrel why" captures reasons and per-dimension nudges, and Skip is available.
Target under 30 seconds per item. Ten minutes a week meaningfully improves everything downstream.

**Quick round (issue 171, D-UI-272, D-LEARN-2).** The same ranking also feeds an optional round of
up to ten roles, one card at a time, answered yes or no from the title, organization, place, work
style, pay and age alone (Top pick, Yes, Not for me, Not sure). Kestrel's score is neither shown nor
computed for the round, nothing is sent anywhere and no model is called. Each answer is saved at
once as a `quick` label (§5.1); Not sure saves nothing, so the role stays in the queue. A finished
round offers "Keep going: 10 more", so a round can continue past ten. The ranking, the thresholds and
the Detailed rating card are unchanged.

The gold set used by `bench` is **regenerated from these labels** once there are enough, so
model comparison is measured against the operator's real judgment rather than synthetic
placeholders.

### 5.6 Outcome-driven calibration

The honest feedback nothing else provides. Scores measure predicted fit; outcomes measure
whether that prediction meant anything.

Computed and surfaced:

- Response rate by score band. **If 4.5+ converts at 12% and 4.0-4.5 at 11%, the score is not
  discriminating** and the prompt or the weights need work. This is stated plainly rather than
  buried.
- Response rate by source, organization size, ownership type, remote type, and track.
- Furthest stage reached by score band.
- Response rate by document configuration: which summary variant and which slot choices
  correlate with a reply. Correlational, small-sample, and **labeled as such** so it is not
  over-read.
- Time-to-first-response distribution, which sets the ghosting threshold empirically instead of
  by guess.

When response data contradicts scoring, the system says so on Analytics (its Summary) and on Today. That is the whole
point of collecting it.

### 5.7 Prompt versioning

Every prompt is a versioned file. `evaluation.prompt_version` records what produced each result.
`bench` accepts a prompt version so two versions can be compared on the same gold set with the
same model, **changing exactly one variable**. Results from a superseded version carry a subtle
marker in the UI so stale scores are visible. One exception (D-SCORE-4): an `evaluate/v2` or
`evaluate_consulting/v2` result is current under v3 unless a correction bears on its role (a
`posting` row on it, or a `person` row about a requirement it asks for, within the set the scoring
prompt would state), since v3 differs from v2 only by that block. A current-version result is
marked when a correction bearing on its role was added or changed after it was scored. The
Pipeline row, its panel, the role page and the rescore offers all use the one rule
(`kestrel/learning/score_age.py`).

---

## 6. Intelligence

### 6.1 Compensation corpus

Every observed compensation figure is retained and aggregated. Over a few hundred opportunities
this becomes a private dataset more relevant than any public salary source, because it is scoped
to exactly the roles the operator is actually looking at.

**Capture starts at ingestion, not here.** Both the comp corpus and the ghost score are pure
arithmetic over data the ingestion pipeline already has, with no model involved. They are written
during normalization (`SPEC.md` §5.4) from the very first scrape. This section describes how they
are *used*; the writing happens far earlier, because a corpus is worthless without history and
waiting until a late phase to start collecting would leave every evaluation before that point
ungrounded.

**`comp_observation`** — `id`, `opportunity_id`, `normalized_title`, `seniority_rank`,
`geo_bucket`, `org_size_band`, `org_ownership`, `sector`, `min`, `max`, `currency`, `interval`,
`source` (`structured` | `parsed` | `offer` | `operator_reported`), `observed_at`.

Queried by (normalized title, geo bucket, size band) returning median, p25, p75, and **sample
size**. Sample size is always shown. Below five observations the UI says "insufficient data"
rather than rendering a chart from three points.

Feeds Block D of the evaluation prompt, so market estimates are grounded in observed local data
rather than model priors, and feeds the negotiation module (§4.2).

### 6.2 Ghost job detection

A posting that has been live for months, reposted repeatedly, or never closes is frequently
pipeline-building rather than a real opening. Applying costs real effort for zero probability.

Signals, accumulated from `seen_count`, `first_seen_at`, `last_seen_at`, `version` history, and
liveness checks:

| Signal | Weight |
|---|---|
| `seen_count >= 5` across distinct scrape runs | strong |
| Live longer than 90 days with no description change | strong |
| Republished with a fresh `date_posted` but an identical `content_hash` | very strong |
| Same requisition id reappearing after being marked closed | very strong |
| No compensation, no location, and no team detail | moderate |
| Organization has more than 20 simultaneous postings with generic descriptions | moderate |

Combined into a `ghost_score` stored on the opportunity, shown as a badge, and passed into Block
G so the model reasons with the history rather than guessing from one snapshot. **This requires
accumulated history, so it is weak in week one and genuinely good by month three.** Capture
starts on day one regardless.

### 6.3 Liveness checking

A `liveness` task re-fetches the URL of every shortlisted and applied opportunity on a cadence
(default every 3 days).

An *expired read* is any of:

- HTTP 404 or 410 (`http_404`, `http_410`)
- Page text matching "no longer accepting", "position filled", "this job is closed" (`page_text`).
  Only text with no sign of hiding on it or around it counts (such as `hidden`, `aria-hidden`, a
  dialog, or a class named for hiding; ordinary classes and attributes are no sign), or the page's
  own JobPosting data, when every posting in it says so in its words. A past `validThrough` date
  alone does not count. The words in a script, style, comment, template or attribute are ignored;
  anywhere else, or when the page still plainly offers to apply, the read is *unclear*, neither
  expired nor live (D-INTEL-39873, D-INTEL-39874)
- ATS API no longer returning the id (`ats_missing`; reserved, not implemented)

**A posting closes only on the second consecutive expired read** (D-INTEL-1). The first expired
read sets `liveness_strikes` to 1, leaves `liveness` unchanged and stamps `liveness_checked_at`;
the row is read again after `liveness.recheck_hours` (default 24) instead of the cadence. The
second consecutive expired read sets `closed`, stores the `closed_reason`, and raises the
notification, which states the reason in plain words. A live read resets `liveness_strikes` to 0
and clears `closed_reason`. A transient failure (5xx, 429, 403, a robots.txt refusal, a network
error) changes neither the state, the strike count nor `liveness_checked_at`. Otherwise → `live`,
timestamp updated.

**A failed or unclear check waits like a finished one** (D-INTEL-39871) and changes nothing else: the site is asked again after the
cadence (or `recheck_hours` with one strike), so a site that refuses is not asked every hour and
does not keep other roles from being checked. A role that could not be reached waits only when
another site answered after it in the same pass; otherwise this computer may have lost its network,
and the role stays due and goes behind the others.

A shortlisted opportunity going closed raises a notification. Prevents preparing for something
that no longer exists, and the close date is useful data for the ghost model.

---

## 7. Analytics

One page answering: is any of this working, and where is the leak.

**Funnel**, per track, with conversion at each step:

```
ingested -> tier0 pass -> tier1 pass -> tier2 evaluated -> shortlisted
  -> pursued -> first response -> screening -> interview -> final -> offer
```

**Breakdowns:** by source, score band, organization size, ownership, remote type, seniority, and
for consulting by trigger event type. Each shows count, conversion, and sample size.

**Cost and throughput:** tokens consumed per tier, wall-clock per run, items per minute,
projected time for a run of N, and how much the reranker has saved since promotion. These and the
quality figures below are shown on the Models page, not on Analytics (D-UI-101); Analytics keeps
a pointer card.

**Quality:** JSON validity rate, quarantine rate, repair rate, override rate (how often the
operator disagrees), score-vs-outcome correlation, and Block F question-prediction hit rate from
interview debriefs.

**Time:** applications per week, time from shortlist to submission, time to first response by
source, and current pipeline age with stale items flagged.

**Exports (D-UI-101).** An Export menu offers the summary and charts as a PDF, all numbers as a
CSV, and every application with its history as a CSV. Files are written locally through the Save
dialog; nothing is sent. This is new scope recorded in the private decision log.

**Work search log (D-EXPORT-1).** Applications (employment track) has an "Export work search log"
button that opens a sheet: a date range (quick picks This week, Last week and This month, each
Monday to Sunday, or a custom From and To) and a live line "12 applications, May 4 to May 10"
that counts what the file will hold. The CSV is served at `/analytics/export/work-search-log.csv`
(`from`, `to` as YYYY-MM-DD) and is local only (D-SEC-9). Columns: Role, Company, Applied. A row is a
pursuit whose status is in `APPLIED_OR_LATER` and whose `applied_at` falls in the range (a date
given when the application was logged after the fact counts, as it is the stored date); the
current status never filters, so rejected, withdrawn, ghosted, accepted and closed-posting roles
all stay. The title and company are read from the stored role, never a live page. One row per
application. A shortlisted or researching role is not an application and never appears. A pursuit
in an applied-or-later status with no applied date, other than one closed straight from
shortlisted, is listed after a "Date unknown" line instead of being dropped; the sheet counts it
separately. The Remotive rule (D-SRC-19) applies as for the other exports. Confidential mode
redacts the current employer; with no employer set the export is not held (unlike the other
exports), and the sheet shows a warning so the person chooses. The file count always equals the
count shown. No rates are computed. Address, link, method and result columns, and a PDF, are
deferred (owner decision on issue 136).

**The honest summary.** Titled "Summary" on the page, with a Rewrite summary button and an
"Updated" time. A short generated narrative at the top: what is working, what is not,
and the one thing most worth changing. Grounded strictly in the numbers on the page, with
explicit sample sizes, and **it must be willing to say the system is not discriminating well
when that is what the data shows.** An analytics page that always reports good news is worse
than no analytics page.
