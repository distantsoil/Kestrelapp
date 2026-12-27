"""A kill at any write of a save or an Undo leaves a whole profile (D-UI-39995). No patched
loader: the refused text is a hand-edited block with a key that is not text. Invented data."""

from __future__ import annotations

import pytest

from kestrel import paths
from kestrel.services import profile_edit as pe

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

STEPS = [(n, when) for n in range(1, 4) for when in ("before", "after")]
HAND_EDITED = ("employment:\n  track: employment\n  is_active: true\n  headline: invented one\n"
               "consulting:\n  1: 2\n")


class Kill(BaseException):
    """The process ends here: nothing in the app catches it."""


@pytest.fixture
def target():
    paths.ensure_dirs()
    path = pe.profile_path()
    yield path
    for left in path.parent.glob("profile.yml*"):
        left.unlink()


def _kill_at(mp, step: int, when: str) -> None:
    """Stop just before or just after the numbered write (a copy or a replace)."""
    done = []

    def wrap(real):
        def write(*args, **kwargs):
            done.append(1)
            if len(done) == step and when == "before":
                raise Kill
            out = real(*args, **kwargs)
            if len(done) == step:
                raise Kill
            return out
        return write

    mp.setattr(pe.shutil, "copy2", wrap(pe.shutil.copy2))
    mp.setattr(pe.os, "replace", wrap(pe.os.replace))


@pytest.mark.parametrize("step, when", STEPS)
def test_an_undo_to_a_version_the_loader_refuses_never_changes_the_profile(
    target, monkeypatch, step, when
):
    target.write_text(HAND_EDITED, encoding="utf-8")
    pe.save_section("employment", "about", {"headline": "invented two"})
    newest = target.read_bytes()
    assert b"invented two" in newest
    assert target.with_name(pe.PROFILE_BAK).read_text(encoding="utf-8") == HAND_EDITED
    with monkeypatch.context() as mp:
        _kill_at(mp, step, when)
        with pytest.raises((Kill, pe.EarlierVersionUnreadable)):
            pe.restore_backup()
    assert target.read_bytes() == newest


@pytest.mark.parametrize("step, when", STEPS)
def test_a_save_the_loader_refuses_never_changes_the_profile_or_its_undo(
    target, monkeypatch, step, when
):
    before = "consulting:\n  1: 2\n"
    target.write_text(before, encoding="utf-8")
    bak = target.with_name(pe.PROFILE_BAK)
    bak.write_text("consulting: {track: consulting}\n", encoding="utf-8")
    kept = bak.read_bytes()
    with monkeypatch.context() as mp:
        _kill_at(mp, step, when)
        with pytest.raises((Kill, pe.ProfileEditError)):
            pe.save_section("consulting", "about", {"headline": "invented"})
    assert target.read_text(encoding="utf-8") == before
    assert bak.read_bytes() == kept


@pytest.mark.parametrize("step, when", STEPS)
def test_a_good_undo_killed_at_any_write_leaves_one_whole_version(
    target, monkeypatch, step, when
):
    pe.save_section("employment", "about", {"headline": "invented one"})
    first = target.read_bytes()
    pe.save_section("employment", "about", {"headline": "invented two"})
    second = target.read_bytes()
    with monkeypatch.context() as mp:
        _kill_at(mp, step, when)
        try:
            pe.restore_backup()
        except Kill:
            pass
        else:
            assert target.read_bytes() == first
    assert target.read_bytes() in (first, second)


@pytest.mark.parametrize("then", ["save", "undo"])
def test_a_file_left_by_a_killed_save_goes_at_the_next_one(target, then):
    pe.save_section("employment", "about", {"headline": "invented one"})
    pe.save_section("employment", "about", {"headline": "invented two"})
    left = target.with_name("profile.yml.editing.k3x9q")
    left.write_text("employment: {full_name: Invented Person}\n", encoding="utf-8")
    if then == "save":
        pe.save_section("employment", "about", {"headline": "invented three"})
    else:
        pe.restore_backup()
    assert not left.exists()
    assert target.is_file() and target.with_name(pe.PROFILE_BAK).is_file()
