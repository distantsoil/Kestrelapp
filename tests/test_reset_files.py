"""Clear everything removes every file that holds the person's data (D-SEC-39633).

The list below is every file and folder Kestrel writes under its data folder. Each one is either
gone after Clear everything, or kept for the reason beside it.
"""

from __future__ import annotations

import pytest

from kestrel import paths
from kestrel.services import profile_photo, reset

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

PNG = b"\x89PNG\r\n\x1a\n" + b"invented"

GONE = [
    "config/profile.yml",                      # who the person is
    "config/settings.yml",
    "config/settings.yml.bak",                 # the settings a restore replaced
    "config/settings.yml.bak.1",               # and the ones earlier restores replaced
    "config/filters.yml.bak",
    "config/profile.yml.bak",
    "config/profile.yml.editing.k3x9q",        # left by a save that was killed
    "config/profile.yml.broken-20261224-101500",  # the copy Start fresh keeps
    "data/documents/invented-resume.pdf",      # made PDFs
    "data/prep_packs/invented-prep.pdf",
    "data/ml/reranker.joblib",                 # learned from the person's choices
    "data/profile/photo.png",                  # the profile photo (the reported case)
    "data/evals/goldset.employment.regenerated.jsonl",  # the person's judged roles
    "data/kestrel.db.pre-restore-20261224",    # a full copy of the old database
]
KEPT = {
    ".env": "online model keys stay, as the page says",
    "config/hardware_profile.json": "this computer's model setup (D-UI-31)",
    "config/models/tier1.Modelfile": "this computer's model setup (D-UI-31)",
    "data/secrets/model_signing.key": "a random key of this install, no personal data (D-SEC-13)",
    "data/doctor_report.json": "the result of this computer's checks",
    "logs/kestrel.log": "kept so a problem with the reset itself can be read",
    "cache/sounds/chime.wav": "Kestrel's own alert sound, drawn by the app",
    "exports/invented-export.csv": "a file the person saved there themselves",
    "runtime.json": "the running app's port",
    "startup.json": "the last start's health",
    "window.json": "the window's size and place",
}


def _seed() -> None:
    home = paths.data_home()
    for rel in [*GONE, *KEPT]:
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(PNG if rel.endswith(".png") else b"invented")


def _left() -> set[str]:
    home = paths.data_home()
    return {p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file()}


def test_clear_everything_removes_the_profile_photo():
    _seed()
    assert profile_photo.current() is not None
    reset._clear_files(True)
    assert profile_photo.current() is None
    assert not profile_photo.folder().exists()


def test_clear_everything_leaves_only_the_files_with_a_reason():
    _seed()
    before = _left()
    reset._clear_files(True)
    assert before - _left() == set(GONE)
    assert _left() >= set(KEPT)


def test_clear_everything_removes_the_keys_only_when_asked():
    _seed()
    reset._clear_files(False)
    assert ".env" not in _left()
    assert set(KEPT) - _left() == {".env"}


# ------------------------------------------------------------------ the database file itself
MARK = "invented-quartz-zebra-marker"
RESET = {"choice": "clear", "confirm": "RESET", "keep_keys": "on"}


def _holding_the_mark() -> list[str]:
    folder = paths.db_path().parent
    return sorted(p.name for p in folder.glob("kestrel.db*") if MARK.encode() in p.read_bytes())


def _add_a_marked_role(c) -> None:
    text = f"Director of Invented Things. {MARK}. " + "Own the invented strategy. " * 20
    assert "Added to your list" in c.post("/pursuits/add", data={"text": text}).text
    assert _holding_the_mark()  # the precondition: the text is in the file before the reset


def test_clear_everything_leaves_no_old_text_in_the_database_or_its_wal():
    """The reported case: the rows were deleted and the role's text stayed in the file."""
    from tests.test_pursuit_board import _fresh

    c = _fresh()
    with c:
        _add_a_marked_role(c)
        r = c.post("/onboarding/restart", data=RESET, follow_redirects=False)
        assert r.headers["location"] == "/onboarding"
        assert _holding_the_mark() == []
    assert _holding_the_mark() == []


def test_a_database_that_cannot_be_rewritten_is_reported_and_the_rows_are_still_gone(monkeypatch):
    """A full disk or a locked file: Clear everything finishes, and does not say it all worked."""
    import sqlite3

    from sqlalchemy import func, select

    from kestrel.db.models import Opportunity
    from tests.test_pursuit_board import _fresh, _run

    def full_disk(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(reset, "_rewrite_database", full_disk, raising=False)
    c = _fresh()
    with c:
        _add_a_marked_role(c)
        r = c.post("/onboarding/restart", data=RESET, follow_redirects=False)
        assert "reset_files_in_use" in r.headers["location"]
    assert _run(lambda s: s.scalar(select(func.count(Opportunity.id)))) == 0


@pytest.mark.parametrize("keep_keys", [True, False])
def test_clear_everything_forgets_the_plan_even_if_keeping_api_keys(keep_keys):
    _seed()
    folder = paths.secrets_dir()
    plan = folder / "chatgpt_plan.json"
    interrupted = folder / ".chatgpt_plan-unfinished"
    claude = folder / "claude_plan"
    for record in (plan, interrupted, claude):
        record.write_bytes(b"invented-account")
    removed, _, failed = reset._clear_files(keep_keys)
    assert not failed and "data/secrets/chatgpt_plan.json" in removed
    assert not plan.exists() and not interrupted.exists()
    assert not claude.exists() and "data/secrets/claude_plan" in removed
    assert (folder / "model_signing.key").read_bytes() == b"invented"
    assert paths.dotenv_path().exists() == keep_keys


def test_clear_everything_cancels_a_pending_sign_in(monkeypatch):
    from kestrel.llm import chatgpt_auth
    from tests.test_pursuit_board import _fresh

    monkeypatch.setattr(chatgpt_auth.webbrowser, "open", lambda url: True)
    with _fresh() as c:
        c.portal.call(chatgpt_auth.start)
        try:
            assert chatgpt_auth.pending()
            r = c.post("/onboarding/restart", data=RESET, follow_redirects=False)
            assert r.headers["location"] == "/onboarding"
            assert not chatgpt_auth.pending()
            assert not (paths.secrets_dir() / "chatgpt_plan.json").exists()
        finally:
            c.portal.call(chatgpt_auth.cancel)
