"""A photo that could not be saved leaves the earlier one as it was (D-UI-39993)."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from PIL import Image

from kestrel.services import profile_photo as pp

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _picture(kind: str, color: str = "white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(out, kind)
    return out.getvalue()


@pytest.fixture
def earlier():
    """A PNG photo saved a while ago; no other photo in the folder."""
    pp.remove()
    path = pp.save(_picture("PNG"))
    os.utime(path, (1_700_000_000, 1_700_000_000))
    yield path.read_bytes()
    pp.remove()


@pytest.mark.parametrize("kind", ["PNG", "JPEG"])
@pytest.mark.parametrize("step", ["write", "replace"])
def test_a_failed_save_keeps_the_earlier_photo(earlier, monkeypatch, kind, step):
    def full_disk(self, data):
        with open(self, "wb") as fh:
            fh.write(data[:10])
        raise OSError(28, "No space left on device")

    def refused(src, dst):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as mp:
        if step == "write":
            mp.setattr(Path, "write_bytes", full_disk)
        else:
            mp.setattr(pp.os, "replace", refused)
        with pytest.raises(pp.PhotoError, match="Could not save the photo"):
            pp.save(_picture(kind, "black"))
    assert pp.current() is not None and pp.current().read_bytes() == earlier
    assert [p.name for p in pp.folder().iterdir()] == ["photo.png"]  # no half-written file


@pytest.mark.parametrize("kind, name", [("PNG", "photo.png"), ("JPEG", "photo.jpg")])
def test_a_saved_photo_replaces_the_earlier_one_of_any_kind(earlier, kind, name):
    path = pp.save(_picture(kind, "black"))
    assert path == pp.current() and path.read_bytes() != earlier
    assert [p.name for p in pp.folder().iterdir()] == [name]


def test_the_new_photo_shows_even_when_the_earlier_file_cannot_be_removed(earlier, monkeypatch):
    """Windows refuses to remove a file that is being read, for example while a page loads it."""
    real = Path.unlink

    def in_use(self, missing_ok=False):
        if self.name == "photo.png":
            raise PermissionError(13, "The file is in use")
        real(self, missing_ok=missing_ok)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", in_use)
        path = pp.save(_picture("JPEG", "black"))
    assert pp.current() == path


@pytest.mark.parametrize("ahead_s", [0, 3600])
def test_the_last_saved_photo_shows_when_the_times_do_not_tell(earlier, monkeypatch, ahead_s):
    """The two files can carry one time (a coarse disk clock), or the earlier one a later time
    (the clock was set back)."""
    with monkeypatch.context() as mp:
        mp.setattr(pp, "remove", lambda keep=None: None)  # both kinds stay
        path = pp.save(_picture("JPEG", "black"))
        old = pp.folder() / "photo.png"
        stamp = path.stat().st_mtime_ns + ahead_s * 1_000_000_000
        path.unlink()
        os.utime(old, ns=(stamp, stamp))
        real = Path.write_bytes

        def same_time(self, data):
            real(self, data)
            now = stamp - ahead_s * 1_000_000_000
            os.utime(self, ns=(now, now))

        mp.setattr(Path, "write_bytes", same_time)
        path = pp.save(_picture("JPEG", "black"))
    assert old.exists() and pp.current() == path
