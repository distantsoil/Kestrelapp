# Releasing Kestrel

A release is one tag. CI builds the three installers from it and publishes them to a GitHub
Release. Nothing is built by hand on the operator's machine, and nothing is signed unless the
signing secrets exist.

## Cut a release

1. Bump the version in exactly one place: `__version__` in `kestrel/__init__.py`. pyproject reads
   it through hatch; the window title, `/health`, `/about`, the installer file names and the macOS
   bundle version all come from it. Then regenerate the Inno Setup include so the committed file
   matches (`uv run python packaging/gen_version_iss.py`).
2. Make sure `main` is green (`.github/workflows/ci.yml`: ruff and pytest on Ubuntu and Windows for pull requests, and on
   Ubuntu, macOS and Windows for pushes to `main`). macOS does not run on pull requests, so the
   first macOS result for a change is the push to `main`; the release tag builds macOS again.
   Before the long gate, the private tree runs the ship preflight
   (`python scripts/ship.py --preflight`, also run by every tier of `scripts/check.py`): the same
   export checks the real ship runs, on a scratch export of HEAD, with nothing synced or pushed. It
   prints file paths and counts only and ends with `Ship preflight passed.` or
   `Ship preflight FAILED: <check names>`. The public tree has no such script and skips it.
   Before the tag, also do the "Packaged Mac dialog check" below on the commit you will tag.
3. Tag and push:

   ```bash
   git tag -a v0.2.0 -m "Kestrel 0.2.0"
   git push origin v0.2.0
   ```

   **Never use the Releases page's "Draft a new release" form.** The public repository has
   immutable releases on: a published release takes no more uploads, and its tag can never be
   used again, even after the release is deleted. A release published from the form before the
   build ends is stuck with no installers, and the version has to move on. This happened to
   0.6.0, which shipped as 0.6.1. The workflow creates the release as a draft, attaches every
   installer, and then publishes it. Preflight fails at once if a release for the tag is already
   published.

4. `.github/workflows/release.yml` runs three build jobs and then a release job:

   | Job | Runner | Script | Artifact |
   |---|---|---|---|
   | Windows installer | `windows-latest` | `packaging/build_windows.ps1` | `Kestrel-Setup-<version>.exe` |
   | macOS dmg | `macos-latest` (Apple silicon) | `packaging/build_dmg.sh` | `Kestrel-<version>.dmg` |
   | Linux AppImage | `ubuntu-latest` | `packaging/build_appimage.sh` | `Kestrel-<version>-x86_64.AppImage` |

   Each job smoke-tests the frozen CLI (`version`, `doctor --quick`) before uploading. The release
   job attaches the three files plus `SHA256SUMS.txt` to a GitHub Release named after the tag, with
   the CHANGELOG section for that version as its body (see "Release notes and the website").
   The AppImage needs `libfuse2` on the machine that runs it. Where it is missing, run it with
   `--appimage-extract-and-run` (for example `./Kestrel-<version>-x86_64.AppImage
   --appimage-extract-and-run`).

5. Check the Release page, download one installer and launch it on a machine that is not the build
   machine. The window opening and `<kestrel> doctor` running are the acceptance test.
6. On the final (stable) tag, open the workflow run and confirm the `website` and `homebrew-tap`
   jobs ran on the tag and were not skipped. A skipped job does not turn the run red.

### Packaged Mac dialog check

Done on a real Mac with the packaged app, because the browser tests do not show what the app's own
window does. The bug: in the released 0.7.7 Mac app, "Run a scan" on Today can show the run choice
as a one-row box with a scrollbar, the Run button out of reach and Tab only selecting the box.
It was reported on macOS 26.6.2.

1. Freeze the candidate: note the commit. Build its disk image from that commit (see "Building
   locally"; unsigned is fine) and keep the released 0.7.7 disk image beside it.
2. Unlock the screen and keep it unlocked. Run each app's binary with a new, empty data folder
   (`KESTREL_DATA_HOME=<folder> <app>/Contents/MacOS/<binary>`), never your own data, one app at a
   time. Send nothing online.
3. In 0.7.7, press "Run a scan" and record the symptom with a screenshot.
4. In the candidate, do the same: the whole dialog shows, and Tab reaches Run. Screenshot it.
5. Report the macOS version and chip, the candidate commit, both screenshots, the gate results
   already recorded for that commit, and which release approvals are still open.

The check passes only when 0.7.7 shows the symptom and the candidate does not. If 0.7.7 does not
show it, or the app window cannot be seen or driven, the check is not done: say which, and do not
substitute a browser.

### Dry run

Actions, Release, Run workflow (`workflow_dispatch`). The **platform** choice builds `all` three
installers (the default) or just `windows`, `macos` or `linux`. Results are uploaded as workflow
artifacts under the run; no Release is created. Use it to test a packaging change before tagging,
and pick a single platform when you are only testing one installer: macOS minutes cost 10x and
Windows 2x, so a Windows-only dry run costs a fraction of a full one. A tag push ignores the
choice and always builds and publishes all three.

### Building locally

Every script runs PyInstaller itself and takes `--skip-build` (`-SkipBuild` on Windows) when
`dist/` already holds the build. `PYTHON` names the interpreter with kestrel and pyinstaller
installed (`uv sync --extra dev` installs both). The scripts also fetch the bundled embedding
model (`scripts/fetch_embed_model.py`, about 90 MB, never committed) when
`fetch_embed_model.py --check` says it is missing, because `kestrel.spec` refuses to build without
it; run `uv run python scripts/fetch_embed_model.py` yourself first to do it ahead of time or
offline (`--archive`). The dmg script uses `diskutil image create` when macOS has it and
`hdiutil create` otherwise (hdiutil is deprecated on macOS 27; the diskutil path was verified on macOS 27.0.1).

```bash
PYTHON=.venv/bin/python packaging/build_appimage.sh      # Linux
PYTHON=.venv/bin/python packaging/build_dmg.sh           # macOS
$env:PYTHON=".venv\Scripts\python.exe"; packaging\build_windows.ps1   # Windows, needs Inno Setup 6
```

#### The macOS disk image window, checked on a Mac

The window (background, arrow, icon positions, volume icon) needs dmgbuild, which `uv sync` does
not install. Without it the script builds the plain image and prints "dmgbuild is not installed";
that image is not the one to check. From a clone of the branch, on an Apple silicon Mac:

```bash
uv python install 3.12
uv sync --extra dev
uv pip install --no-config --only-binary :all: --require-hashes -r packaging/macos/dmg-requirements.txt
uv run python scripts/fetch_embed_model.py
env -u APPLE_SIGNING_IDENTITY PYTHON="$(uv python find)" packaging/build_dmg.sh
```

It prints `==> writing .../dist/Kestrel-<version>.dmg with the Kestrel window (dmgbuild)` and ends
with `UNSIGNED` and `done: .../dist/Kestrel-<version>.dmg`. If it says "making the plain image",
the line above it says why; fix that before taking screenshots.

To look at the window in light and then dark mode (the version is the one in
`kestrel/__init__.py`):

```bash
VERSION="$(sed -nE 's/^__version__ = "([^"]+)"$/\1/p' kestrel/__init__.py)"
osascript -e 'tell application "System Events" to tell appearance preferences to set dark mode to false'
open "dist/Kestrel-$VERSION.dmg"
# Screenshot the window: Cmd+Shift+4, then Space, then click the window (it saves to the Desktop).
hdiutil detach "/Volumes/Kestrel $VERSION"
osascript -e 'tell application "System Events" to tell appearance preferences to set dark mode to true'
open "dist/Kestrel-$VERSION.dmg"
# Screenshot again, then eject and set dark mode back to your usual setting.
hdiutil detach "/Volumes/Kestrel $VERSION"
```

Check: a 660 by 400 window with no toolbar or sidebar; the Kestrel band at the top; Kestrel.app on
the left and Applications on the right with the indigo arrow between them; "Drag Kestrel to
Applications" near the bottom; the Kestrel icon on the mounted disk; icon labels readable in both
modes; a sharp background on a Retina screen. If the window keeps old positions from an earlier
build, eject it, delete the old disk image and build again.

## Release notes and the website

The release notes are the operator-facing CHANGELOG section, not a list generated from pull
requests. The same text feeds the update checker's "What's new" dialog (SPEC-INTERFACES 1.5).

For each release:

1. Write the section in `CHANGELOG.md` before tagging: a heading `## [X.Y.Z] - YYYY-MM-DD` with
   `### New`, `### Fixed` and `### Changed` bullets, plain and operator-facing. No pull request
   numbers, commit hashes, branch names or repository paths.
   Put a `### In short` block first: at most 8 bullets, each `- **New:**`, `- **Better:**` or
   `- **Fixed:**` in that order, one plain sentence of 22 words or fewer, with no decision ID, issue
   number, code span, em dash, path or command. The update feed's notes carry only this block (the
   full list stays in this file); a section without one still goes into the feed whole.
   `uv run python scripts/changelog_section.py X.Y.Z --check-release` checks it (the release preflight
   runs the same flag, before anything builds, and the feed build refuses a missing or bad block), and
   `tests/test_changelog_summary.py` fails any release from 0.7.6 on that has none (D-REL-1130).
2. Check the section: `uv run python scripts/changelog_section.py X.Y.Z` must print its body (the
   `### New`, `### Fixed` and `### Changed` parts, without the version heading).
   A prerelease version (one containing `-`, such as `0.5.0-rc.1`) may have no section of its own:
   the `preflight` job and the release body then use the `[Unreleased]` section
   (`scripts/changelog_section.py X.Y.Z-rc.1 --allow-unreleased`). A stable version always needs
   its own section.
3. Tag and push (step 3 above). Add the `WEBSITE_TOKEN` secret before the first tag (see "One-time
   setup" below): the `preflight` job runs before any installer is built and fails a stable tag
   push with a clear error if the secret is empty.
4. The release job publishes the GitHub Release with that section as its body.
5. The separate `website` job (not the release job, which only publishes the GitHub Release)
   commits `latest.json` to `distantsoil/kestrelapp-site` with the
   `WEBSITE_TOKEN` secret. Cloudflare Pages rebuilds on push. The feed holds the last 10 sections,
   newest first. A tag with a prerelease suffix (for example `v0.4.0-rc.1`) is never written.

Installers stay on GitHub Releases. The site's download buttons link to the GitHub asset URLs,
because Cloudflare Pages caps each file at 25 MiB. Kestrel never downloads or installs anything;
the operator downloads the installer from the site.

### One-time setup on the public repository

Settings, Secrets and variables, Actions, on `distantsoil/Kestrelapp`:

| Name | Kind | Value |
|---|---|---|
| `WEBSITE_REPO` | repository variable | `distantsoil/kestrelapp-site`. The website job uses this default when the variable is unset |
| `WEBSITE_TOKEN` | secret | a fine-grained personal access token: resource owner `distantsoil`, repository access "Only select repositories" with `distantsoil/kestrelapp-site` alone, permission Contents: read and write, nothing else |

Rotation: the token expires on the date chosen at creation. Record the dates here when it is set
and when it is rotated. Created: `____`. Rotate by: `____`. Last rotated: `____`. Replace the
secret the same day. The website job must fail loudly when the token is rejected, never skip
the update silently.

### Website side

In `distantsoil/kestrelapp-site`:

- The download page reads `/latest.json` to show the current version and the download buttons.
- A `_headers` file at the site root sets a short cache on the feed:

  ```
  /latest.json
    Cache-Control: max-age=300
  ```

## Signing

The builds are **unsigned by default** and that is a working release: Windows SmartScreen asks
for "More info, Run anyway" once, macOS Gatekeeper needs a right-click Open once, Linux has no
equivalent. Signing removes those steps and needs the maintainer's own certificates, added as
repository secrets (Settings, Secrets and variables, Actions). The build scripts print exactly
which secrets are missing and what the operator will see.

### Windows (Authenticode)

| Secret | Value |
|---|---|
| `WINDOWS_CERT_PFX_BASE64` | the code-signing certificate and key as a .pfx, base64-encoded: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("cert.pfx"))` |
| `WINDOWS_CERT_PASSWORD` | the .pfx password |
| `WINDOWS_CERT_TIMESTAMP_URL` (optional) | RFC 3161 timestamp server; default `http://timestamp.digicert.com` |

`build_windows.ps1` signs `Kestrel.exe`, `kestrel-cli.exe` and the finished installer with
`signtool` from the Windows SDK (present on the GitHub runner). An EV certificate removes the
SmartScreen prompt immediately; an OV certificate removes it once the file has built reputation.

### macOS (Developer ID + notarization)

macOS signing is off until it is set up, and an unsigned disk image says so in the release notes.
It uses **repository variables** for the names and IDs (not secret: every signed app carries them)
and **environment secrets** for the certificate and the key, so only the job that names the
environment can read them.

| Name | Kind | Value |
|---|---|---|
| `APPLE_TEAM_ID` | variable | the ten-character team ID |
| `APPLE_DEVELOPER_ID_NAME` | variable | the certificate's full name, such as `Developer ID Application: Jane Doe (ABCDE12345)` |
| `APPLE_NOTARY_KEY_ID`, `APPLE_NOTARY_ISSUER_ID` | variables | the App Store Connect API key's Key ID and Issuer ID |
| `APPLE_CERT_P12_BASE64`, `APPLE_CERT_PASSWORD` | `release` secrets | the Developer ID Application certificate exported from Keychain Access as .p12 (`base64 -i cert.p12 \| pbcopy`), and its password |
| `APPLE_NOTARY_KEY_P8` | `release` secret | the whole text of the API key's `AuthKey_<id>.p8` |
| `APPLE_TEST_SIGNING_NAME` | variable | optional: an **Apple Development** certificate's full name, for the dry run |
| `APPLE_TEST_CERT_P12_BASE64`, `APPLE_TEST_CERT_PASSWORD` | `release-test` secrets | optional: that certificate as .p12 text, and its password |

With all four production variables set, a version tag signs and notarizes; with none set it builds
unsigned; with some set, preflight stops the release and names what is missing, and the signing
job does the same for a missing secret. A release whose `release` environment holds an Apple secret
while the variables are missing also stops (the `macos-sign-check` job), and so does a dry run with
`APPLE_TEST_SIGNING_NAME` but no `APPLE_TEAM_ID`. A version tag must read `vX.Y.Z` or
`vX.Y.Z-suffix`; preflight refuses any other shape before anything builds. The `macos` job builds with no secret; `macos-sign` (version
tags, `release` environment) imports the certificate into a temporary keychain with a random
password, signs every Mach-O file inside-out with the hardened runtime and
`packaging/macos/entitlements.plist`, signs the disk image, notarizes it with `notarytool` and the
API key, staples the ticket, deletes the keychain and the key, and then verifies with `codesign
--verify --deep --strict`, the signer name and team, `stapler validate` and `spctl` before it marks
the build signed. The script is `packaging/macos/sign_dmg.sh`.

**Dry run.** A manual run from `main` with the test variables set runs `macos-sign-test` in the
`release-test` environment: the same steps with the Apple Development certificate, no
notarization, and a check that Gatekeeper refuses the result. It cannot read the Developer ID
certificate or the API key. The first notarized build is a prerelease tag such as `v1.2.3-rc.1`.

**The window.** `build_dmg.sh` lays out the disk image with dmgbuild (pinned by hash in
`packaging/macos/dmg-requirements.txt`): the background from `packaging/macos/dmg-background.svg`,
whose colors are light-theme tokens from `kestrel/web/static/css/tokens.css` (rerun
`scripts/make_dmg_background.py` after changing either, and commit the two PNGs), fixed icon positions and window
size, and the Kestrel volume icon. If dmgbuild fails, or the layout files would carry a local
path, it makes the plain image instead.

### Homebrew tap

After a stable release with a notarized disk image, the `homebrew-tap` job updates
`Casks/kestrel.rb` and `LICENSE` in `distantsoil/homebrew-tap` from the release's own
`latest.json` (`scripts/homebrew_cask.py` checks the version, URL and SHA-256 first). It needs a
fine-grained token limited to that repository with Contents read and write, stored as the
`HOMEBREW_TAP_TOKEN` secret of the `release` environment. Without a notarized build it prints
"skipped: macOS build not notarized" and changes nothing. The repository needs at least one commit
on `main` first, or the job cannot check it out. Users install the cask with
`brew install --cask distantsoil/tap/kestrel`.

### Linux

AppImages are not signed in a way desktops enforce. `SHA256SUMS.txt` on the Release is the
integrity check. `build_appimage.sh` pins `appimagetool` to release 1.9.1 by URL and sha256 and
the AppImage runtime by sha256 (its upstream publishes only a moving `continuous` tag), so a build
fails loudly rather than silently picking up a changed tool.

The runtime itself is vendored (#44): `packaging/linux/runtime-x86_64` is the reviewed upstream
file, marked binary in `.gitattributes`, and `build_appimage.sh` uses it when its sha256 equals
`RUNTIME_SHA256` (an `APPIMAGE_RUNTIME_FILE` override wins; a missing or mismatched file falls back
to a pinned download). Its MIT license and the libraries it links are in
`packaging/linux/RUNTIME-NOTICE.txt`, which the AppImage carries under `usr/share/doc/kestrel/` and
the Linux notices page lists. To bump it:

1. Download `runtime-x86_64` from the `continuous` release of `AppImage/type2-runtime` and compare
   GitHub's digest for the asset with the file's `sha256sum`.
2. Inspect it: it must be an x86_64 ELF of about 1 MB, and read the upstream commits since the last
   pin.
3. Replace `packaging/linux/runtime-x86_64`, set `RUNTIME_SHA256` in `packaging/build_appimage.sh`
   (keep the previous hash in its comment), and update the commit, hash and size in
   `packaging/linux/RUNTIME-NOTICE.txt`.
4. `uv run --extra dev pytest tests/test_packaging.py tests/test_notices.py` must pass; the hash
   test fails if the file and the pin disagree.

## What is verified where

- **Linux** is verified in CI and in the cloud build session: the frozen binary writes
  `runtime.json`, answers `/health`, falls back to the browser when no GTK WebKit is present, and
  dispatches CLI arguments; the AppImage runs with and without FUSE (the runtime extracts itself
  when `fusermount` is missing).
- **macOS** builds only on a macOS runner (`hdiutil`, `codesign`, `notarytool`, `iconutil`). The
  bundle structure, `Info.plist` keys and `packaging/kestrel.icns` are checked by
  `tests/test_packaging.py`; the signing, notarization and tap steps by `tests/test_release_macos.py`
  with stand-in tools; the disk image window and a notarized launch are verified on a real Mac.
- **Windows** builds only on a Windows runner (Inno Setup, `signtool`). The `.iss` and the
  `kestrel-cli.exe` twin are checked by the same tests; the installer is verified by installing it.
