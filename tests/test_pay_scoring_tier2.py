"""Tier 2 and Tier 3 for pay with no read (issue 319 change 2, D-SCORE-921).

A role whose posted pay cannot be set against the person's floor (`margin.floor_comparable` says
no) is a "no-read role". From evaluate/v5 (and evaluate_consulting/v5) its Tier 2 and Tier 3
prompts leave the floor and target out, say so in one profile line, and carry a note after the
posted pay. For every other role v5 renders byte for byte as v4. v5 is the default; v4 and v3 stay
selectable through the internal setting `scoring.evaluate_version`.

T2-1 `handle_t2` sends v5 for a no-read role and v4's exact bytes for a stated US dollar role.
T2-2 The deeper read's preview (local only, never sent) has no floor figure, and a confirmation
     token made from a v4 payload of the same role does not match the v5 payload.
T2-3 The configuration: v5 default, the resume lines rule, v4 and v3 still selectable, and the
     settings Undo check.
Invented data only; the model is faked and nothing reaches a network."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from kestrel.config import bind_disclosure, get_settings
from kestrel.db.models import Evaluation, FrontierTransmission, Opportunity
from kestrel.pipeline import tier2, tier3
from kestrel.pipeline.profile import _build, empty_block
from tests.pipeline_fakes import FakeLLM

FLOOR, TARGET = "$65,000", "$80,000"
RATE_FLOOR, RATE_TARGET = "$600", "$900"

PROFILE_LINE = {
    "employment": ("Pay floor and target: left out for this posting, because its pay cannot be "
                   "compared with them."),
    "consulting": ("Day rate floor and target: left out for this opportunity, because its rate "
                   "cannot be compared with them."),
}
NOTE = {
    "employment": (" (This pay cannot be compared with the candidate's pay floor or target, so "
                   "both are left out. Do not judge the pay against them, do not name pay as a "
                   "blocker, and score comp_logistics on location, remote policy, travel and work "
                   "authorization only. Do not let pay raise or lower the holistic score.)"),
    "consulting": (" (This rate cannot be compared with the practitioner's day rate floor or "
                   "target, so both are left out. Do not judge the rate against them, do not name "
                   "the rate as a blocker, and score economics 3.0, since the rate cannot be "
                   "judged. Do not let the rate raise or lower the holistic score.)"),
}
FIGURES = {"employment": (FLOOR, TARGET), "consulting": (RATE_FLOOR, RATE_TARGET)}

_DESC = "Run the terminal schedule and the crane rota for three harbors. " * 12

# A no-read role per track, and a comparable twin per track.
NO_READ = {
    "employment": dict(comp_min=40_000.0, comp_max=50_000.0, comp_currency="GBP",
                       comp_currency_known=True, comp_interval="year", comp_interval_known=True,
                       comp_source="structured"),
    "consulting": dict(comp_min=45.0, comp_max=55.0, comp_currency="USD",
                       comp_currency_known=True, comp_interval="hour", comp_interval_known=True,
                       comp_source="structured"),
}
STATED_USD = {
    "employment": dict(NO_READ["employment"], comp_currency="USD"),
    "consulting": dict(NO_READ["consulting"], comp_interval="day", comp_min=450.0,
                       comp_max=550.0),
}


def _profile(track: str):
    block = empty_block(track)
    if track == "employment":
        block["employment_terms"].update(comp_floor_usd=65_000, comp_target_usd=80_000,
                                         target_titles=["Terminal Lead"])
    else:
        block["consulting_terms"].update(day_rate_floor=600, day_rate_target=900)
    block["geo_rules"].update(remote_ok=True, remote_country_allowlist=["US"])
    block["narrative"] = "Runs harbor terminal operations."
    block["proof_points"] = [{"key": "p1", "claim": "Cut crossing delays by a third",
                              "evidence": "harbor ledger", "metric": "33%"}]
    return _build(block)


def _profiles() -> dict:
    return {"employment": _profile("employment"), "consulting": _profile("consulting")}


def _settings(version: str):
    """The effective settings with the internal `scoring.evaluate_version` set to `version`."""
    s = get_settings().model_copy(deep=True)
    s.scoring.evaluate_version = version
    bind_disclosure(s)
    return s


async def _seed(sm, track: str, pay: dict, *, stage: str = "t1_pass") -> int:
    async with sm() as s:
        o = Opportunity(
            track=track, opp_type="contract_posting" if track == "consulting" else "job_posting",
            title="Terminal Lead", org_name="Gullwing Ports", stage=stage,
            stage_reason="invented", description_md=_DESC, location_raw="Remote, US",
            remote_type="remote", url="https://boards.example.test/gullwing/1", seen_count=1,
            version=1, ghost_score=0.0, **pay)
        s.add(o)
        await s.commit()
        return o.id


class _Recording(FakeLLM):
    def __init__(self, settings, *, forbid: bool = False) -> None:
        super().__init__(settings)
        self.sent: list[list[dict]] = []
        self.forbid = forbid

    async def complete(self, **kw):
        if self.forbid:
            raise AssertionError("the model must not be called on a refused send")
        self.sent.append([dict(m) for m in kw["messages"]])
        return await super().complete(**kw)


async def _t2(sm, settings, oid: int) -> tuple[list[dict], Evaluation]:
    llm = _Recording(settings)
    out = await tier2.handle_t2(sm, llm, settings, opportunity_id=oid, profiles=_profiles())
    assert out.action == "t2_done", out
    assert len(llm.sent) == 1
    async with sm() as s:
        ev = (await s.execute(select(Evaluation).where(
            Evaluation.opportunity_id == oid, Evaluation.tier == 2))).scalar_one()
    return llm.sent[0], ev


def _user(messages: list[dict]) -> str:
    return next(m["content"] for m in messages if m["role"] == "user")


# ------------------------------------------------------------------------------------ T2-1
@pytest.mark.parametrize("track", ["employment", "consulting"])
async def test_t2_1_handle_t2_sends_v5_with_no_floor_or_target_for_a_no_read_role(sm, track):
    oid = await _seed(sm, track, NO_READ[track])
    messages, ev = await _t2(sm, _settings("v5"), oid)
    sent = "\n".join(m["content"] for m in messages)
    for figure in FIGURES[track]:
        assert figure not in sent, figure
    user = _user(messages)
    assert user.count(PROFILE_LINE[track]) == 1
    assert user.count(NOTE[track]) == 1
    expected = "evaluate/v5" if track == "employment" else "evaluate_consulting/v5"
    assert ev.prompt_version == expected


@pytest.mark.parametrize("track", ["employment", "consulting"])
async def test_t2_1_handle_t2_sends_v4_bytes_under_v5_for_a_stated_usd_role(sm, track):
    v4_role = await _seed(sm, track, STATED_USD[track])
    v5_role = await _seed(sm, track, STATED_USD[track])
    v4_messages, v4_ev = await _t2(sm, _settings("v4"), v4_role)
    v5_messages, v5_ev = await _t2(sm, _settings("v5"), v5_role)
    expected = "evaluate/v5" if track == "employment" else "evaluate_consulting/v5"
    assert v5_ev.prompt_version == expected
    assert v4_ev.prompt_version == expected.replace("/v5", "/v4")
    assert v5_messages == v4_messages
    floor, target = FIGURES[track]
    assert floor in _user(v5_messages) and target in _user(v5_messages)


# ------------------------------------------------------------------------------------ T2-2
async def test_t2_2_tier3_preview_of_a_no_read_role_has_no_floor_and_a_v4_token_is_refused(
        sm, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")  # available, so only the token gates
    monkeypatch.setattr(tier3, "load_profile", _profile)
    oid = await _seed(sm, "employment", NO_READ["employment"], stage="t2_done")
    v5 = _settings("v5")
    async with sm() as s:
        v5_preview = await tier3.build_escalation_preview(s, v5, oid)
        v4_preview = await tier3.build_escalation_preview(s, _settings("v4"), oid)
    payload = "\n".join(m["content"] for m in v5_preview.messages)
    assert FLOOR not in payload and TARGET not in payload
    assert payload.count(NOTE["employment"]) == 1
    assert FLOOR in "\n".join(m["content"] for m in v4_preview.messages)  # the test can fail
    assert v4_preview.confirmation_token != v5_preview.confirmation_token
    client = _Recording(v5, forbid=True)
    async with sm() as s:
        res = await tier3.transmit_escalation(
            s, client, v5, oid, confirmation_token=v4_preview.confirmation_token)
    assert res.sent is False
    assert client.sent == []
    async with sm() as s:
        n = (await s.execute(select(func.count()).select_from(FrontierTransmission))).scalar_one()
        assert n == 0
        assert (await s.get(Opportunity, oid)).stage == "t2_done"


# ------------------------------------------------------------------------------------ T2-3
def test_t2_3_v5_is_the_default_evaluate_version():
    from kestrel.config import Scoring

    assert Scoring().evaluate_version == "v5"
    assert get_settings().scoring.evaluate_version == "v5"
    assert tier2._VERSION_V5 == {"employment": "evaluate/v5",
                                 "consulting": "evaluate_consulting/v5"}
    assert tier2.evaluate_versions(get_settings()) == tier2._VERSION_V5
    assert tier3._versions(get_settings()) == tier2._VERSION_V5


def test_t2_3_v5_sends_resume_lines():
    from kestrel.config import sends_resume_lines

    assert sends_resume_lines("evaluate/v5") is True


def test_t2_3_v4_and_v3_still_select_their_prompts_beside_v5():
    from kestrel.config import Settings
    from kestrel.llm.prompts import load_prompt

    data = get_settings().model_dump()
    chosen = {}
    for version in ("v3", "v4", "v5"):
        data["scoring"]["evaluate_version"] = version
        chosen[version] = tier2.evaluate_versions(Settings.model_validate(data))
    assert chosen == {
        v: {"employment": f"evaluate/{v}", "consulting": f"evaluate_consulting/{v}"}
        for v in ("v3", "v4", "v5")
    }
    for versions in chosen.values():
        for name in versions.values():
            assert load_prompt(name).version == name


def test_t2_3_settings_io_accepts_v5_and_refuses_v6():
    from kestrel.web.settings_io import plausible

    assert plausible("scoring.evaluate_version", "v5") is True
    assert plausible("scoring.evaluate_version", "v4") is True
    assert plausible("scoring.evaluate_version", "v3") is True
    assert plausible("scoring.evaluate_version", "v6") is False
