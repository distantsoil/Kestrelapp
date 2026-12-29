"""Kestrel never offers, sets or uses more requests at once than its own memory formula fits
(card DIS-136; D-LLM-38201 to D-LLM-38205).

The formula is the one the doctor's fit check uses (profiles.check_model_fit), so every case here
asks that check, never a copy of its arithmetic. A count the person chose is kept, and a computer
Kestrel knows nothing about is treated as before. Invented data only; no network, no model."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from kestrel.config import load_settings
from kestrel.llm import profiles
from kestrel.llm.profiles import Hardware
from kestrel.services import ollama_env as oe

LOCAL = "http://127.0.0.1:11434"


class _Env(oe.Backend):
    """Where Ollama reads its settings, holding one value for each."""

    def __init__(self, parallel: str | None) -> None:
        super().__init__(mechanism="test", where="an invented place")
        self.values: dict[str, str | None] = {oe.PARALLEL: parallel, oe.KEEP_ALIVE: "2h"}
        self.writes: list[dict[str, str]] = []

    def owned(self) -> dict[str, str | None]:
        return dict(self.values)

    def write(self, values: dict[str, str]) -> None:
        self.writes.append(dict(values))
        self.values.update(values)

    def commands(self, values: dict) -> list[str]:
        return []


@pytest.fixture
def ollama(monkeypatch):
    def _with(parallel: str | None) -> _Env:
        env = _Env(parallel)
        monkeypatch.setattr(oe, "_override", [env])
        return env

    return _with


def _nvidia(gb: float) -> Hardware:
    return Hardware(os="windows", gpu_vendor="nvidia", vram_gb=gb, ram_gb=64.0)


def _mac(gb: float) -> Hardware:
    return Hardware(os="macos", gpu_vendor="apple", vram_gb=gb, ram_gb=gb, apple_silicon=True)


def _use(hw: Hardware, profile: str | None = None) -> str:
    name = profile or profiles.recommend_profile(hw)[0]
    profiles.save_active_profile(name, "test", hw)
    return name


def _counts(s: Any) -> tuple[int, int, int]:
    return s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed


def _parallel_row(s: Any) -> oe.Row:
    return next(r for r in oe.assess(s, None, LOCAL).rows if r.name == oe.PARALLEL)


def _fit(monkeypatch, s: Any, hw: Hardware, parallel: int) -> str:
    """The verdict of Kestrel's own fit check at `parallel` on `hw`, with Ollama not answering."""

    class _NoShow:
        def show(self, model: str) -> dict:
            raise httpx.ConnectError("not running")

    class _Rep:
        status = ""

        def add(self, name: str, status: str, *rest: Any, **kw: Any) -> None:
            self.status = status

    monkeypatch.setattr(profiles, "detect_hardware", lambda: hw)
    rep = _Rep()
    profiles.check_model_fit(rep, s, _NoShow(), parallel=parallel)
    return rep.status


# Every size a local profile is recommended for: each threshold, what real cards report just under
# their round number, and the sizes between.
SIZES = [
    *(pytest.param(_nvidia(gb), id=f"nvidia-{gb:g}")
      for gb in (11.0, 11.9, 12.0, 15.0, 16.0, 20.0, 22.0, 22.5, 24.0, 32.0, 48.0)),
    *(pytest.param(_mac(gb), id=f"mac-{gb:g}")
      for gb in (14.0, 16.0, 18.0, 24.0, 30.0, 32.0, 36.0, 48.0, 60.0, 64.0, 96.0, 128.0)),
]


@pytest.mark.parametrize("hw", SIZES)
def test_the_requests_kestrel_sends_and_offers_fit_every_supported_size(monkeypatch, ollama, hw):
    assert _use(hw) != profiles.HOSTED_PROFILE
    ollama(None)
    s = load_settings()
    offered = _parallel_row(s).target
    assert offered == str(max(_counts(s)))
    assert _fit(monkeypatch, s, hw, int(offered)) == "PASS"


@pytest.mark.parametrize("hw", SIZES)
def test_a_value_above_what_fits_is_never_shown_as_fine(monkeypatch, ollama, hw):
    """Gap 2: 16 fits none of the profiles' limits, and what is offered instead fits."""
    _use(hw)
    ollama("16")
    s = load_settings()
    row = _parallel_row(s)
    assert row.verdict == "high"
    assert row.sentence == (f"16 is more than this computer's models fit at once; Kestrel can set "
                            f"it to {row.target}.")
    assert _fit(monkeypatch, s, hw, int(row.target)) == "PASS"


def test_a_value_an_earlier_version_set_is_lowered_only_by_the_press(ollama):
    _use(_nvidia(16.0))
    env = ollama("4")
    s = load_settings()
    shown = oe.assess(s, None, LOCAL)
    assert [(c.name, c.old, c.new) for c in shown.plan.changes] == [(oe.PARALLEL, "4", "1")]
    assert env.writes == []
    oe.apply(s, None, shown.plan.digest, LOCAL)
    assert env.writes == [{oe.PARALLEL: "1"}]


@pytest.mark.parametrize("stored", ["hosted", "both"])
def test_online_mode_that_falls_back_to_this_computer_keeps_the_limit(stored):
    """Gap 3: online is not usable here (nothing was accepted), so every step runs locally."""
    _use(Hardware(os="linux", ram_gb=8.0), "cpu_8gb")
    s = load_settings(db_overrides={"llm": {"mode": stored}})
    assert s.llm.mode == "local"
    assert _counts(s) == (1, 1, 1)


def test_the_fallback_keeps_a_count_the_person_chose():
    _use(_nvidia(16.0))
    s = load_settings(db_overrides={"llm": {"mode": "hosted"}, "concurrency": {"tier1": 4}})
    assert s.llm.mode == "local"
    assert _counts(s) == (4, 1, 1)


@pytest.mark.parametrize(("value", "verdict", "target"), [
    (None, "unset", "1"), ("four", "unreadable", "1"), ("0", "low", "1"), ("1", "low", None),
    ("4", "high", "1"),
])
def test_a_chosen_count_is_kept_but_never_becomes_the_offer(ollama, value, verdict, target):
    """The person's 4 stays what Kestrel sends; the value offered for Ollama is what fits."""
    _use(_nvidia(16.0))
    ollama(value)
    s = load_settings(db_overrides={"concurrency": {"tier1": 4}})
    assert s.concurrency.tier1 == 4
    row = _parallel_row(s)
    assert (row.verdict, row.target) == (verdict, target)


def test_a_step_that_runs_online_does_not_count_toward_ollamas_requests(ollama):
    """An online Rating sends 4 at once; none of them reach this computer's Ollama."""
    _use(_nvidia(16.0))
    s = load_settings(db_overrides={
        "llm": {"tiers": {"tier2": {"backend": "frontier", "model": "vendor/invented"}}}})
    assert _counts(s) == (1, 4, 1)
    ollama("1")
    assert _parallel_row(s).verdict == "ok"
    ollama(None)
    assert _parallel_row(s).target == "1"


def test_the_doctor_names_no_value_when_there_is_none_to_set(ollama):
    from kestrel import doctor

    _use(_nvidia(16.0))
    ollama("1")
    s = load_settings(db_overrides={"concurrency": {"tier1": 4}})
    rep = doctor.DoctorReport()
    doctor._check_ollama_env(rep, s)
    row = next(r for r in rep.results if r.name == oe.PARALLEL)
    assert (row.status, row.code) == (doctor.INFO, "")
    assert "None" not in f"{row.detail} {row.remediation}"


# ------------------------------------------------------------------ a computer nothing is known of
def test_no_recorded_profile_is_treated_as_before(ollama):
    s = load_settings()
    assert _counts(s) == (4, 2, 4)
    ollama(None)
    assert _parallel_row(s).target == "4"
    ollama("16")
    assert _parallel_row(s).verdict == "ok"


def test_the_smallest_setup_runs_one_request_though_even_one_is_over(monkeypatch):
    """An 8 GB card can choose the smallest profile. One request is the least there is; the fit
    check still warns about the model."""
    hw = _nvidia(8.0)
    _use(hw, "cpu_8gb")
    s = load_settings()
    assert _counts(s) == (1, 1, 1)
    assert _fit(monkeypatch, s, hw, 1) == "WARN"
