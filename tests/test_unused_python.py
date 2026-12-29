"""Code nothing calls stays out, and the one quarantine hook stores what the copies stored
(D-ARCH-40081 to D-ARCH-40084)."""

from __future__ import annotations

import ast
import importlib
import tomllib
from pathlib import Path

import pytest
from sqlalchemy import select

from kestrel.db.models import MockSession, Opportunity, Org, Quarantine
from kestrel.llm.failure_kind import UNREADABLE, KindedReason
from kestrel.llm.guard import GuardResult
from kestrel.web.app import build_app

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = [{"role": "user", "content": "invented prompt"}]


def _defines(module: str, name: str) -> bool:
    return hasattr(importlib.import_module(module), name)


def test_the_old_warm_path_module_is_gone_and_the_company_page_finder_stays():
    assert not (ROOT / "kestrel" / "research" / "graph.py").exists()
    assert not _defines("kestrel.research.connections", "adopt_org")
    assert _defines("kestrel.research.connections", "connection_paths")


def test_the_old_today_columns_are_gone_and_the_live_counts_stay():
    today = "kestrel.analytics.today"
    unused = ("review_queue", "overnight", "honest_line", "latest_run", "_utc_today")
    assert [n for n in unused if _defines(today, n)] == []
    live = ("actions_due", "act_summary", "worth_a_look", "ghosting_count", "system_asks")
    assert [n for n in live if not _defines(today, n)] == []


@pytest.mark.parametrize(
    ("module", "unused", "live"),
    [
        ("kestrel.learning.calibration", "CalibrationProposal", "dimension_keys"),
        ("kestrel.learning.corrections", "count_roles", "roles_using"),
        ("kestrel.learning.score_age", "older_among", "older_ids"),
        ("kestrel.pipeline.scoring", "noted_blockers", "counted_blockers"),
        ("kestrel.services.pursuit_board", "verbs_for_card", "column_key"),
        ("kestrel.services.saved_roles", "saved_ids", "unsave"),
        ("kestrel.learning.capture", "record_outcome", "record_label"),
        ("kestrel.learning.capture", "record_selection_override", "choice_texts"),
        ("kestrel.ingest.dedup", "significant_title_tokens", "title_tokens"),
        ("kestrel.llm.storyline", "validate_reply", "parse_lines"),
        ("kestrel.llm.profiles", "_tier_for_model", "check_model_fit"),
        ("kestrel.llm.guard", "_array_string_counts", "_scan_arrays"),
    ],
)
def test_a_helper_with_no_caller_is_gone_and_its_neighbor_stays(module, unused, live):
    assert not _defines(module, unused)
    assert _defines(module, live)


@pytest.mark.parametrize(
    ("unused", "live"),
    [
        ("/pursuits/{pursuit_id}/next-action", "/pursuits/reminder"),
        ("/documents/{master_id}/accent", "/documents/{master_id}/look"),
        ("/renders/{render_id}/wording", "/documents/variant/{variant_id}"),
        ("/settings/appearance", "/settings/prefs/scheme"),
        ("/settings/updates", "/settings/computer/option"),
        ("/settings/calibration/{calibration_id}/{action}",
         "/settings/scoring/suggestion/{cal_id}/{do}"),
        ("/settings/models", "/settings/computer/checklist"),
        ("/settings/filters/preview", "/settings/section/{pane}"),
        ("/sources/company-board", "/sources/check/company"),
        ("/sources/rss", "/sources/add/{kind}"),
        ("/offers/{offer_id}/qual", "/offers/{track}/{offer_id}/rate"),
        ("/opportunities/{opp_id}/actions", "/opportunities/{opp_id}/role/side"),
        ("/opportunities/{opp_id}/add", "/opportunities/{opp_id}/role/shortlist"),
        ("/opportunities/{opp_id}/shortlist", "/opportunities/{opp_id}/decide/shortlist"),
        ("/opportunities/{opp_id}/remove", "/opportunities/{opp_id}/role/remove"),
        ("/opportunities/{opp_id}/not-for-me", "/opportunities/{opp_id}/role/not-for-me"),
        ("/opportunities/{opp_id}/restore", "/opportunities/{opp_id}/role/put-back"),
        ("/opportunities/{opp_id}/research", "/opportunities/{opp_id}/role/research"),
        ("/opportunities/{opp_id}/contacts", "/opportunities/{opp_id}/role/research"),
        ("/opportunities/{opp_id}/archive", "/opportunities/{opp_id}/role/archive"),
        ("/opportunities/{opp_id}/unarchive", "/opportunities/{opp_id}/role/unarchive"),
        ("/opportunities/{opp_id}/prep", "/prep/{opportunity_id}/build"),
    ],
)
def test_a_route_with_no_caller_is_gone_and_the_one_the_page_calls_stays(unused, live):
    from tests.test_contracts import _walk

    paths = {path for path, _route in _walk(build_app(worker=False).routes)}
    assert unused not in paths
    assert live in paths


def test_no_module_carries_its_own_copy_of_the_quarantine_hook():
    copies = set()
    for path in (ROOT / "kestrel").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.FunctionDef) and n.name.endswith("quarantine_hook")
               for n in tree.body):
            copies.add(path.relative_to(ROOT).as_posix())
    assert copies == {"kestrel/pipeline/_shared.py"}


async def _company(s, monkeypatch):
    from kestrel.config import get_settings
    from kestrel.research.company import research_org

    await research_org(s, object(), await _org(s), settings=get_settings(), excerpts=_excerpts())


async def _contacts(s, monkeypatch):
    from kestrel.research.contacts import discover_contacts

    await discover_contacts(s, object(), await _org(s), _excerpts())


async def _mock(s, monkeypatch):
    from kestrel.interview.mock import start_session, submit_answer

    opp = Opportunity(track="employment", opp_type="job_posting", title="Invented role",
                      org_name="Invented Mills", url="https://x.invalid/1")
    s.add(opp)
    await s.commit()
    ms: MockSession = await start_session(s, opp.id, "behavioral", first_question="Why?")
    await submit_answer(s, object(), ms.id, "An answer", proof_points=[], stories=[])


async def _negotiation(s, monkeypatch):
    from kestrel.negotiation.scripts import draft_scripts

    await draft_scripts(s, object(), None, walk_away="$100,000", proof_points=[])


async def _signal(s, monkeypatch):
    from types import SimpleNamespace

    from kestrel.config import get_settings
    from kestrel.ingest.signal_base import RawSignal
    from kestrel.ingest.triggers import classify_and_store

    out = await classify_and_store(
        s, object(), RawSignal(text="Invented Mills opens a second plant."),
        source=SimpleNamespace(kind="rss"), settings=get_settings())
    assert out.action == "quarantined"


async def _stories(s, monkeypatch):
    from kestrel.interview.stories import _merge_cluster
    from kestrel.llm.prompts import load_prompt

    await _merge_cluster(s, object(), load_prompt("story_consolidate/v2"), [], [])


async def _summary(s, monkeypatch):
    from kestrel.analytics import summary

    async def metrics(session, track):
        return {"track": track, "score_vs_outcome": {
            "n_outcomes": 99, "discriminating": True, "headline": "Invented"}}

    monkeypatch.setattr(summary, "collect_metrics", metrics)
    await summary.honest_summary(s, object(), "employment")


async def _org(s) -> Org:
    org = Org(name="Invented Mills", normalized_name="invented mills")
    s.add(org)
    await s.flush()
    return org


def _excerpts():
    from kestrel.research.excerpts import Excerpt, ExcerptSet

    return ExcerptSet(excerpts=[
        Excerpt(index=i, url=f"https://x.invalid/{i}", kind="company_page", text="Invented text")
        for i in (1, 2)
    ])


@pytest.mark.parametrize(
    ("tier", "call"),
    [(0, _signal), (5, _company), (6, _contacts), (8, _stories), (9, _mock), (11, _negotiation),
     (12, _summary)],
)
async def test_a_failed_call_with_no_role_stores_the_same_row_as_before(
    sm, monkeypatch, tier, call
):
    """The row holds the reason cut at 4000 characters and no kind line, so the words shown for it
    do not change."""
    async def failed(session, client, spec, messages, *, on_quarantine, **kw):
        reason = KindedReason("e" * 5000, UNREADABLE)
        await on_quarantine(MESSAGES, "r" * 30000, reason, "invented-model")
        return GuardResult(ok=False, quarantined=True, error=reason)

    for module in ("kestrel.pipeline._shared", "kestrel.research.company",
                   "kestrel.research.contacts", "kestrel.negotiation.scripts",
                   "kestrel.ingest.triggers"):
        monkeypatch.setattr(f"{module}.run_prompt_hosted", failed)
    async with sm() as s:
        await call(s, monkeypatch)
        await s.commit()
        (row,) = (await s.execute(select(Quarantine))).scalars()
    assert (row.opportunity_id, row.tier, row.model, row.attempts) == (
        None, tier, "invented-model", 2)
    assert row.prompt == "[user]\ninvented prompt"
    assert row.raw_response == "r" * 20000
    assert row.error == "e" * 4000


def test_no_scheduler_package_is_installed_for_nothing():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    names = {p["name"] for p in lock["package"]}
    assert not names & {"apscheduler", "tzlocal"}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "apscheduler" not in project["project"]["dependencies"]
    assert {"tzdata", "sqlalchemy"} <= names  # what the app does use stays locked


def test_the_one_time_crash_diagnosis_script_is_gone():
    assert not (ROOT / "scripts" / "diag" / "bisect_import_crash.py").exists()
