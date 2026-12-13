"""D-TEST-817: which browser the browser tests try first."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import browser


@pytest.fixture
def chromium_path(monkeypatch):
    monkeypatch.setattr(browser, "fallback_chromium", lambda: "C:/pw/chrome.exe")
    return "C:/pw/chrome.exe"


def test_edge_is_tried_first_by_default(monkeypatch, chromium_path):
    monkeypatch.delenv(browser.TEST_BROWSER_ENV, raising=False)
    assert browser._launch_kwargs() == [{"channel": "msedge"}, {"executable_path": chromium_path}]


def test_the_env_switch_puts_chromium_first_and_keeps_edge_as_the_fallback(
    monkeypatch, chromium_path
):
    monkeypatch.setenv(browser.TEST_BROWSER_ENV, "Chromium")
    assert browser._launch_kwargs() == [{"executable_path": chromium_path}, {"channel": "msedge"}]


def test_with_no_chromium_installed_the_switch_still_leaves_edge(monkeypatch):
    monkeypatch.setattr(browser, "fallback_chromium", lambda: None)
    monkeypatch.setenv(browser.TEST_BROWSER_ENV, "chromium")
    assert browser._launch_kwargs() == [{"channel": "msedge"}]


@pytest.mark.parametrize("arch", ["chrome-mac-arm64", "chrome-mac-x64"])
def test_fallback_finds_playwright_chrome_for_testing_on_macos(monkeypatch, tmp_path, arch):
    """Playwright's macOS Chromium is Chrome for Testing in chrome-mac-arm64 or chrome-mac-x64.
    Without these layouts a Mac with no Edge skipped every browser test."""
    binary = (tmp_path / "chromium-1228" / arch / "Google Chrome for Testing.app" / "Contents"
              / "MacOS" / "Google Chrome for Testing")
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    monkeypatch.delenv(browser.BROWSER_PATH_ENV, raising=False)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert browser.fallback_chromium() == str(binary)


# Playwright launches Chromium with --disable-features=...,RenderDocument,... (its own default).
# With that switch, Chromium 149 on macOS never draws again after a cross-document view
# transition (components.css @view-transition), so every full page load in a browser test froze.
# Chrome as people run it keeps RenderDocument and does not freeze. On macOS the shared launch
# passes Playwright's list again without RenderDocument; a later --disable-features replaces
# the earlier one.


def _features(args: list[str]) -> list[str]:
    values = [a.split("=", 1)[1] for a in args if a.startswith("--disable-features=")]
    assert len(values) == 1, args
    return values[0].split(",")


def test_on_macos_the_launch_keeps_render_document_and_every_other_playwright_disable():
    feats = _features(browser.launch_args("darwin"))
    assert "RenderDocument" not in feats
    assert sorted(feats) == sorted(
        f for f in browser.PLAYWRIGHT_DISABLED_FEATURES if f != "RenderDocument")


def test_on_linux_the_launch_is_playwrights_own():
    assert browser.launch_args("linux") == []


def test_on_windows_the_launch_only_turns_the_gpu_off():
    """D-VRAM-4: parallel headless browsers on Windows each started a hardware GPU process on
    the card a local model uses; tests run without it."""
    assert browser.launch_args("win32") == ["--disable-gpu"]


def test_the_copied_list_is_the_installed_playwrights_list():
    """When Playwright changes its disabled features this fails, so the macOS list is updated
    rather than silently dropping one Playwright needs."""
    import re
    from importlib import resources

    driver = resources.files("playwright") / "driver" / "package" / "lib"
    bundle = Path(str(driver / "coreBundle.js")).read_text(encoding="utf-8")
    block = re.search(r"disabledFeatures = \[(.*?)\]\.filter", bundle, re.S)
    assert block, "Playwright's disabledFeatures list was not found in its driver bundle"
    body = "\n".join(line.split("//")[0] for line in block.group(1).splitlines())
    assert re.findall(r'"([A-Za-z]+)"', body) == list(browser.PLAYWRIGHT_DISABLED_FEATURES)


def test_launch_sync_passes_the_platform_args(monkeypatch):
    seen: list[dict] = []

    class _Chromium:
        def launch(self, **kw):
            seen.append(kw)
            return object()

    class _PW:
        chromium = _Chromium()

    monkeypatch.setattr(browser, "_launch_kwargs", lambda: [{"channel": "msedge"}])
    monkeypatch.setattr(browser, "launch_args", lambda platform=None: ["--x-test"])
    monkeypatch.setattr(browser, "_capture_before_stop", lambda p: None)
    monkeypatch.setattr(browser, "_wrap_browser", lambda b: b)
    browser.launch_sync(_PW())
    assert seen == [{"headless": True, "args": ["--x-test"], "channel": "msedge"}]
