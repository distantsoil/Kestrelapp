"""Every modal dialog in the app and how a test opens it (issues 309 and 311, D-TEST-37902).

CASES is the one list: the dialog crawl (tests/test_layout_crawl_browser.py) and the Tab check
(tests/test_dialog_tab_browser.py) both run every case, so this file says which dialogs are
covered. `template_dialogs` reads the templates and the routes; tests/test_dialog_cases.py fails
when a dialog they hold has no case here. All text is invented, and the online model is a
stand-in: opening a case sends nothing."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.browser import default_timeout_ms, wait_for_app_ready, wait_for_layout

ROOT = Path(__file__).resolve().parents[1]
MODEL = "vendor/invented-dialog-model"
ONLINE_TIERS = ("tier1", "tier2", "tier3", "trigger", "docsel")


@dataclass(frozen=True)
class Case:
    """`source` is a template and the dialog's selector in it, as `template_dialogs` names them.
    Each step is a selector to click, or JavaScript after `js:`. `close` is a selector to click
    where Escape is refused on purpose. `tells` are the app's own routes a close reports to."""

    source: tuple[str, str]
    seed: str
    path: str
    steps: tuple[str, ...] = ()
    online: bool = False
    close: str = ""
    tells: tuple[str, ...] = ()

    @property
    def sel(self) -> str:
        return self.source[1]


def _id(name: str) -> str:
    return f'[id="{name}"]'


def _tid(name: str) -> str:
    return f'[data-testid="{name}"]'


def _get(url: str, slot: str, method: str = "GET", values: str = "{}") -> str:
    """The request the page's own button makes, for a button that sits in a menu or a fold."""
    return (f"js:htmx.ajax('{method}', '{url}', "
            f"{{target: '{slot}', swap: 'innerHTML', values: {values}}})")


def _modal(name: str) -> str:
    return f"js:window.KUI.openModal('#{name}')"


_SCORE_AGAIN = """js:(() => {
  const box = document.createElement('span');
  box.className = 'score-again';
  box.innerHTML = '<button class="score-again-btn" type="button">Score again</button>'
    + '<span class="score-again-slot" id="case-slot"></span>';
  document.body.appendChild(box);
  htmx.ajax('GET', '/rescore/choose?opp_ids={opp}', {target: '#case-slot', swap: 'innerHTML'});
})()"""


def _online_pick(which: str) -> tuple[str, ...]:
    """Another model, an online one, and the button: the dialog's own consent step."""
    return (_tid(f"{which}-other"), _tid(f"{which}-pick-input"),
            '[role="option"]:has-text("Invented dialog model")', _tid(f"{which}-go"))


_RUN = ("partials/run_now_dialog.html", _tid("run-now-dialog"))
_AGAIN = ("partials/score_again_dialog.html", _tid("score-again-dialog"))
_ASK = "partials/doc_online_consent.html"
_DOCS = "/documents?master_id={master}"
_ROLE = "/opportunities/{strong}"

CASES: dict[str, Case] = {
    # Scoring: which model, and the online consent step.
    "run-now": Case(_RUN, "cue", "/", (_tid("scan-now"),)),
    "run-now-consent": Case(_RUN, "cue", "/", (_tid("scan-now"), *_online_pick("run-now")),
                            online=True),
    "score-again": Case(_AGAIN, "cue", "/", (_SCORE_AGAIN,)),
    "score-again-consent": Case(_AGAIN, "cue", "/", (_SCORE_AGAIN, *_online_pick("score-again")),
                                online=True),
    # The app's own notices.
    "update": Case(("partials/update_details.html", _tid("update-dialog")), "cue", "/help",
                   (_tid("update-details-toggle"), _tid("update-whats-new"))),
    "whats-new": Case(("partials/update_whats_new.html", _tid("whats-new-card")), "cue-new", "/",
                      close=_tid("whats-new-dismiss"), tells=("/updates/whats-new/dismiss",)),
    "first-run-break": Case(("partials/first_run_break.html", _tid("first-run-break")),
                            "cue-break", "/", tells=("/onboarding/first-run-break/dismiss",)),
    "quit": Case(("partials/quit_confirm.html", _tid("quit-confirm")), "cue", "/help",
                 ("js:window.kestrelQuit.open()",)),
    "palette": Case(("base.html", ".k-pal"), "cue", "/help", (_tid("search"),)),
    "install-id": Case(("about_install.html", _id("ai-new-dialog")), "cue", "/about/install",
                       (_modal("ai-new-dialog"),)),
    # Today, Sources, Runs, Needs another try, Models.
    "today-review": Case(("dashboard.html", _tid("td-drawer")), "today", "/",
                         ("[data-td-review]:visible",)),
    "source-details": Case(("partials/source_drawer.html", _tid("source-drawer")), "cue",
                           "/sources", (_tid("source-details"),)),
    "source-add": Case(("partials/source_sheet.html", _tid("add-sheet")), "cue", "/sources",
                       ("[data-src-add]",)),
    "sources-check-all": Case(("partials/sources_check_all.html", _id("sources-check-dialog")),
                              "cue", "/sources", (_tid("check-all"),)),
    "run-details": Case(("runs.html", _id("rn-drawer")), "runs", "/runs", (_tid("rn-run"),)),
    "run-once": Case(("partials/runs_choose.html", _id("rn-choose-dialog")), "runs", "/runs",
                     (_get("/runs/start/choose", "#rn-dialog"),), online=True),
    "retry-anyway": Case(("partials/retry_anyway.html", _id("rt-anyway-dialog")), "retry",
                         "/quarantine", (_tid("rt-anyway"),)),
    "retry-online": Case(("partials/retry_online.html", _id("rt-online-dialog")), "retry",
                         "/quarantine", (_tid("rt-model"), _tid("rt-online")), online=True),
    "model-change": Case(("models.html", _id("mo-change")), "cue", "/models",
                         (_tid("mo-change-tier2"),)),
    "model-online": Case(("models.html", _id("mo-online-so")), "cue", "/models",
                         ("js:window.KUI.openSlideOver('#mo-online-so')",)),
    "model-network": Case(("models.html", _id("mo-network-so")), "cue", "/models",
                          (_tid("mo-network-open"),)),
    "model-overrides": Case(("models.html", _id("mo-overrides-so")), "cue", "/models",
                            (_tid("mo-overrides-open"),)),
    "summary-online": Case(("partials/analytics_online.html", _id("an-online-dialog")), "today",
                           "/analytics",
                           (_get("/analytics/narrative/online?track=employment", "#an-dialog"),),
                           online=True),
    # A role, its documents and its company.
    "role-story": Case(("partials/role_body.html", _id("rl-story")), "role", _ROLE,
                       (_modal("rl-story"),)),
    "role-why": Case(("partials/role_body.html", _id("rl-why")), "role", _ROLE,
                     (_modal("rl-why"),)),
    "role-preview": Case(("partials/role_preview.html", _tid("doc-preview")), "role", _ROLE,
                         (_get(_ROLE + "/role/preview/{render}", "#rl-dialog"),)),
    "role-letter": Case(("partials/role_letter.html", _tid("cover-letter-dialog")), "role", _ROLE,
                        (_get(_ROLE + "/role/cover-letter", "#rl-dialog"),), online=True),
    "role-tailored": Case(("partials/role_tailored.html", _tid("tailored-dialog")), "role",
                          _ROLE, (_get(_ROLE + "/role/tailored-resume", "#rl-dialog"),),
                          online=True),
    "role-research-online": Case(("partials/role_online.html", _id("rl-online")), "role", _ROLE,
                                 (_get(_ROLE + "/role/research", "#rl-dialog", "POST",
                                       "{kind: 'company'}"),), online=True),
    "role-deeper": Case(("partials/role_deeper.html", _id("rl-deeper")), "role", _ROLE,
                        (_get(_ROLE + "/role/deeper", "#rl-dialog"),), online=True),
    "role-deeper-refused": Case(("partials/role_deeper.html", _id("rl-deeper")), "role", _ROLE,
                                (_get("/opportunities/{unscored}/role/deeper", "#rl-dialog"),)),
    "company-draft": Case(("partials/org_detail.html", '[id^="co-draft-c"]'), "company",
                          "/orgs/{org}", ('[data-k-modal^="#co-draft-c"]',)),
    "tailor-pick-online": Case(("partials/tailor_pick_dialog.html", _tid("tl-ask")), "tailor",
                               "/renders/{render}",
                               (_get("/renders/{render}/pick", "#tl-dialog"),), online=True),
    "tailor-gate": Case(("renders.html", _tid("tl-gate")), "tailor", "/renders/{render}",
                        (_modal("tl-gate"),)),
    "tailor-zoom": Case(("renders.html", _id("tl-zoom")), "tailor", "/renders/{render}",
                        (_tid("tl-enlarge"),)),
    "tailor-posting": Case(("partials/render_review.html", _id("tl-post")), "tailor",
                           "/renders/{render}", (_tid("tl-view-posting"),)),
    # Profile and its documents: the send consents and the import.
    "import-consent": Case((_ASK, _id("doc-import-online")), "profile", _DOCS,
                           (_get("/api/documents/import/read", "#import-proposal", "POST",
                                 "{text: 'Led a team of four planners.'}"),), online=True),
    "assess-consent": Case((_ASK, '[id^="doc-assess-"]'), "profile", _DOCS,
                           (_get("/documents/{master}/assess", "#assessment", "POST"),),
                           online=True),
    "suggest-consent": Case((_ASK, '[id^="doc-suggest-"]'), "profile", _DOCS,
                            ("js:htmx.trigger(document.querySelector('.slot-suggest'), 'submit')",),
                            online=True),
    "assess": Case(("partials/assess_model.html", _tid("assess-model")), "profile", _DOCS,
                   (_tid("assess-btn"),)),
    "document-delete": Case(("partials/documents_body.html", _tid("doc-delete-dialog")),
                            "profile", _DOCS, (_tid("doc-delete-btn"),)),
    "document-enlarge": Case(("profile.html", _tid("doc-enlarged")), "profile", _DOCS,
                             (_tid("doc-enlarge"),)),
    "profile-story": Case(("profile.html", _id("pf-story-new")), "profile",
                          "/profile?tab=stories", ('[data-k-modal="#pf-story-new"]',)),
    # Interview prep, applications and offers.
    "prep-preview": Case(("partials/pp_preview.html", _tid("pp-preview")), "prep", "/prep/{opp}",
                         (_tid("pp-pdf"),)),
    "story": Case(("partials/pp_story_sheet.html", _tid("pp-story-sheet")), "prep", "/stories",
                  ('[data-testid="pp-story-card"] .pp-scard__open',)),
    "story-delete": Case(("partials/pp_delete.html", _tid("pp-delete")), "prep", "/stories",
                         ('[data-testid="pp-story-card"] .pp-scard__open',
                          _tid("delete-story"))),
    "practice-online": Case(("partials/pp_online.html", _id("pp-online")), "prep", "/prep/{opp}",
                            (_get("/mock/{opp}/online", "#pp-dialog"),), online=True),
    "practice-online-none": Case(("partials/pp_online.html", _id("pp-online")), "prep",
                                 "/prep/{opp}", (_get("/mock/{opp}/online", "#pp-dialog"),)),
    "follow-up": Case(("pursuits.html", _id("ap-follow-up")), "apps", "/pursuits",
                      ("[data-follow-up]:visible",), online=True),
    "work-search-log": Case(("pursuits.html", _id("ap-wsl")), "apps", "/pursuits",
                            ('[data-k-modal="#ap-wsl"]',)),
    "application-add": Case(("pursuits.html", _id("ap-add")), "apps", "/pursuits",
                            (_tid("add-role"),)),
    "offer": Case(("partials/offer_sheet.html", _tid("of-sheet")), "offers", "/offers",
                  (_get("/offers/new", "#of-dialog"),)),
    # Settings. Restore opens here as it does once a backup file is chosen.
    "restore": Case(("partials/st_data.html", _id("st-restore-dialog")), "cue", "/settings#data",
                    (_modal("st-restore-dialog"),)),
    "clear-everything": Case(("partials/st_data.html", _id("st-clear-dialog")), "cue",
                             "/settings#data", (_tid("st-clear"),)),
    "contacts-how": Case(("partials/st_ct_how.html", _id("st-how-dialog")), "cue",
                         "/settings#data", (_tid("st-ct-how"),)),
    "contacts-remove": Case(("partials/st_contacts.html", _id("st-ctremove-dialog")), "company",
                            "/settings#data", (_tid("st-ct-remove"),)),
    "forget-ratings": Case(("partials/st_scoring.html", _id("st-forget-dialog")), "cue",
                           "/settings#scoring", (_tid("st-forget-open"),)),
    "rule-matches": Case(("partials/st_see.html", _id("st-see-dialog")), "cue",
                         "/settings#roles",
                         (_get("/settings/roles/see?track=employment&key={rule}", "#st-dialog"),)),
    "lan-key": Case(("partials/st_access.html", _id("st-rotate-dialog")), "lan",
                    "/settings#privacy", (_modal("st-rotate-dialog"),)),
    "lan-access": Case(("partials/st_access.html", _id("st-access-dialog")), "cue",
                       "/settings#privacy", (_modal("st-access-dialog"),)),
    "extension-key": Case(("partials/st_xt_key.html", _id("st-xt-rotate-dialog")), "cue",
                          "/settings#privacy", (_modal("st-xt-rotate-dialog"),)),
    "scenes": Case(("partials/st_preferences.html", _id("st-mg-scenes")), "cue",
                   "/settings#preferences", (_tid("st-manage-scenes"),)),
    "seasonal-touches": Case(("partials/st_preferences.html", _id("st-mg-touches")), "cue",
                             "/settings#preferences", (_tid("st-manage-touches"),)),
}

# role="dialog" that is not modal: the page behind stays in use, so Tab may leave it.
NOT_MODAL = {
    ("base.html", _tid("npanel")),  # the bell's panel
    ("dashboard.html", _id("td-tour")),  # the walkthrough's card
    ("pursuits.html", _id("ap-panel")),  # an application's panel beside the board
}

_MACROS = "ui/macros.html"  # defines modal, slide_over and flyout; their callers are counted
_CALL = re.compile(r"\b(?:modal|slide_over)\(\s*(?:'([^']+)'(\s*~)?|(\w+))")
_ROUTE_ID = re.compile(r"""["']dialog_id["']: f?["']([\w-]+)(\{)?""")


def template_dialogs(templates: Path, pages: Path) -> tuple[Counter, set[tuple[str, str]]]:
    """(modal dialogs counted by (template, selector), the ones that are not modal). An id that a
    route fills in (`dialog_id`) is read from the routes in `pages`."""
    route_ids = {(m[1], bool(m[2])) for p in sorted(pages.glob("*.py"))
                 for m in _ROUTE_ID.finditer(p.read_text(encoding="utf-8"))}
    found: Counter = Counter()
    loose: set[tuple[str, str]] = set()
    for path in sorted(templates.rglob("*.html")):
        name = path.relative_to(templates).as_posix()
        if name == _MACROS:
            continue
        text = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)
        for m in re.finditer(r'<dialog\b|role="(?:alert)?dialog"', text):
            start = text.rfind("<", 0, m.end())
            tag = text[start:text.index(">", m.end())]
            tid, own = re.search(r'data-testid="([^"]+)"', tag), re.search(r'\bid="([^"]+)"', tag)
            cls = re.search(r'class="([\w-]+)', tag)
            sel = (_tid(tid[1]) if tid else _id(own[1]) if own else f".{cls[1]}" if cls else tag)
            if tag.startswith("<dialog") or 'aria-modal="true"' in tag:
                found[(name, sel)] += 1
            else:
                loose.add((name, sel))
        for m in _CALL.finditer(text):
            ids = {(m[1], bool(m[2]))} if m[1] else route_ids
            for own_id, more in ids:
                found[(name, f'[id^="{own_id}"]' if more else _id(own_id))] += 1
    return found, loose


# ------------------------------------------------------------------------------ data and stand-ins
def _company() -> dict[str, int]:
    """The company page's seed plus an outreach draft for each contact."""
    from tests.test_company_browser import _seed

    async def go() -> dict[str, int]:
        from sqlalchemy import select

        from kestrel.db.engine import forget_engine, get_sessionmaker
        from kestrel.db.models import Contact, OutreachDraft

        org = await _seed()
        async with get_sessionmaker()() as s:
            for contact in (await s.execute(select(Contact))).scalars().all():
                s.add(OutreachDraft(contact_id=contact.id, channel="email", subject="Hello",
                                    body="An invented note to a person who does not exist."))
            await s.commit()
        forget_engine()
        return {"org": org}

    return asyncio.run(go())


def _cue(which: str) -> dict[str, Any]:
    from kestrel.web.settings_view import RULES
    from tests.test_dialog_scroll_cue_browser import _seed

    return {"opp": _seed(which), "rule": RULES["employment"][0].key}


def _lan() -> dict[str, Any]:
    """Access from other devices is on, so its key can be made again."""
    from kestrel.services import lan_access

    lan_access.set_bind_all(True)
    return _cue("run-now")


def _prep() -> dict[str, int]:
    from tests import prep_seed

    return {"opp": prep_seed.seed(with_pack=True)["Larkspur Logistics"]["opp"]}


def _other(name: str) -> Callable[[], dict[str, Any]]:
    def go() -> dict[str, Any]:
        from tests import (
            apps_seed,
            offers_seed,
            profile_seed,
            retry_seed,
            role_seed,
            runs_seed,
            tailor_seed,
            today_seed,
        )

        if name == "profile":
            return {"master": profile_seed.seed()}
        if name in ("role", "today"):
            return asyncio.run({"role": role_seed.seed_async, "today": today_seed.seed}[name]())
        module = {"apps": apps_seed, "offers": offers_seed, "retry": retry_seed,
                  "runs": runs_seed, "tailor": tailor_seed}[name]
        return module.seed() or {}

    return go


SEEDS: dict[str, Callable[[], dict[str, Any]]] = {
    "cue": lambda: _cue("run-now"), "cue-new": lambda: _cue("whats-new"),
    "cue-break": lambda: _cue("first-run-break"), "company": _company, "prep": _prep,
    "lan": _lan,
    **{n: _other(n) for n in ("role", "today", "profile", "retry", "apps", "offers", "runs",
                              "tailor")},
}


def _go_online() -> None:
    """The online models tick is accepted and every step uses the stand-in model."""
    from kestrel.config import HostedMode
    from kestrel.db.engine import forget_engine, get_sessionmaker
    from kestrel.db.models import Setting

    rows: dict[str, Any] = {
        "llm.hosted_mode.enabled": True,
        "llm.hosted_mode.acknowledged_at": "2026-10-01T00:00:00+00:00",
        "llm.hosted_mode.acknowledged_terms": HostedMode().disclosure_terms(),
        "setup.run_choice": "hosted", "llm.mode": "hosted",
    }
    for tier in ONLINE_TIERS:
        rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
        rows[f"llm.hosted_tiers.{tier}.model"] = MODEL

    async def go() -> None:
        async with get_sessionmaker()() as s:
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()
        forget_engine()

    asyncio.run(go())


def prepare(case: Case, monkeypatch) -> tuple[dict[str, Any], list[str]]:
    """Seed the case's data (before the server starts) and stand in for every model and provider.
    Returns the ids its path names and the list any model call would be written to."""
    from kestrel.llm import client
    from kestrel.llm import providers as prov
    from kestrel.services import hosted_balance as hb
    from kestrel.services import hosted_models as hm
    from kestrel.services import setup_state as ss
    from kestrel.web.pages import rescore
    from tests import today_seed

    sent: list[str] = []

    async def complete(self, *_args, **kw):
        sent.append(str(kw.get("tier")))
        raise AssertionError("a model was called")

    async def fake_models(name, backend, *, refresh=False):
        return [prov.ModelInfo(id=MODEL, name="Invented dialog model", context_length=128000,
                               structured_outputs=True, json_mode="schema")]

    async def no_balance(backend):
        return hb.Reading(False)

    monkeypatch.setattr(client.LLMClient, "complete", complete)
    monkeypatch.setattr(hm, "fetch_models", fake_models)
    monkeypatch.setattr(hb, "_fetch", no_balance)
    monkeypatch.setattr(rescore, "_local_models", lambda settings: (["local-one:latest"], None))
    monkeypatch.setattr(ss, "probe_ollama",
                        lambda settings, fresh=False: ("0.5.0", ["local-one:latest"]))
    today_seed.pin_today(monkeypatch)
    ids = SEEDS[case.seed]()
    if case.online:
        monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
        _go_online()
    return ids, sent


# The open dialog the selector names, or null. A list can hold several of a kind, each with its own.
OPEN_JS = """sel => [...document.querySelectorAll(sel)].find(d => d.open === true ||
    d.classList.contains('is-open') ||
    (d.classList.contains('k-pal') && d.getClientRects().length > 0)) || null"""


def settle(page) -> None:
    from playwright.sync_api import Error

    try:
        wait_for_layout(page)
    except Error as exc:  # a preview frame the page replaced while this waited in it
        if "detached" not in str(exc):
            raise
        wait_for_layout(page)


def _fill(text: str, ids: dict[str, Any]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(ids[m[1]]) if m[1] in ids else m[0], text)


def open_case(page, base: str, case: Case, ids: dict[str, Any]) -> str:
    """Open the case's dialog the way the app does; its selector, once it is open and at rest."""
    page.goto(base + _fill(case.path, ids))
    wait_for_app_ready(page)
    settle(page)
    for step in case.steps:
        if step.startswith("js:"):
            if step.startswith("js:window.KUI.open"):  # its section can arrive after the page
                page.wait_for_selector(case.sel, state="attached")
            page.evaluate(f"() => {{ {_fill(step[3:], ids)}; }}")
        else:
            page.locator(step).first.click()
        settle(page)
    page.wait_for_function(OPEN_JS, arg=case.sel, timeout=default_timeout_ms())
    settle(page)
    own = page.evaluate(f"sel => ({OPEN_JS})(sel).id", case.sel)
    return _id(own) if own else case.sel
