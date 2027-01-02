# Kestrel — Interface Specification

> The desktop application, the web UI it hosts, the REST API, the MCP server, the browser
> extension, notifications, and the CLI. Read `SPEC.md` §0-§2 first.

| § | Interface |
|---|---|
| 1 | Desktop application shell |
| 2 | Web UI |
| 3 | REST API |
| 4 | MCP server |
| 5 | Browser extension |
| 6 | Notifications |
| 7 | CLI |

---

## 1. Desktop application shell

The product is `Kestrel.exe`. The operator double-clicks it. Everything is reachable from the
window. The CLI exists for debugging and for the build agent's verification gates, not as the
user interface.

### 1.1 Startup sequence

**The process model is the hardest part of this whole build. Get it exactly right or Phase 14
will consume a week.** Build the ~100 line spike described in `BUILD_PROMPT.md` Phase -1 before
anything else, and freeze the result.

```
main thread                          background threads
───────────                          ──────────────────
multiprocessing.freeze_support()
fix sys.stdout/stderr (None in --windowed builds)
acquire mutex "Local\Kestrel..." ── already held? POST /api/focus, exit
resolve paths, seed config
configure structlog to files
run Alembic (SYNC engine, sqlite://)
                                     ├─ thread: uvicorn.Server.run()
                                     │    install_signal_handlers=False
                                     │    worker + scheduler start from the
                                     │    lifespan after the first /health answer
wait for /health 200 (30s; 90s in total if the thread is still alive, with
   "Still starting (N s)" and a Cancel)
                                     └─ thread: pystray icon.run()
run preflight
webview.create_window(...)
webview.start()  ◄── BLOCKS FOREVER
```

**What the operator sees first (D-UI-89).** The diagram shows the order of dependencies, not the
order of what is visible. The window is created first, at its final size (§1.7), and shows a
loading screen while the steps above run behind it: the Windhover mark hovering, one line of
status, a progress bar. The loading page is a file shipped in the package, served by the shell's
own small server on 127.0.0.1 (a random port and a per-launch path token), so it needs no app
server and shows the problem card when the app server cannot start. Heavy imports are deferred so the window appears quickly. When setup finishes the screen
fades into the app. A startup failure appears in the same window (§1.8).

**Five things that will each cost you a day if missed:**

1. **`webview.start()` blocks the main thread and can be called only once per process.** There is
   no restarting the GUI loop. "Close hides to tray, reopen shows progress" is implemented by
   subscribing to `window.events.closing`, returning `False` to cancel the close, and calling
   `window.hide()`. Reopening calls `window.show()` from the tray thread. **Never call
   `webview.destroy()`** unless you are quitting the process. **Verified in Phase -1:** on quit
   you *do* call `window.destroy()`, and pywebview (6.2.1) **re-fires the same `closing` event**
   for that programmatic destroy. A `closing` handler that unconditionally returns `False` cancels
   its own quit and the process hangs alive forever. Guard it: a module-level `_quitting` flag,
   handler returns `True` (allow close) when quitting else hides and returns `False`, and
   `do_quit()` sets the flag before calling `destroy()`.
2. **`uvicorn.Server.run()` off the main thread.** Historically this raised `ValueError: signal
   only works in main thread`. **Verified in Phase -1 against uvicorn 0.52.0:** modern uvicorn no
   longer has an `install_signal_handlers` attribute at all — `Server.capture_signals()` already
   skips signal installation when not on the main thread, so off-thread serving works with no extra
   step. On OLDER uvicorn `install_signal_handlers` is a *method* that raises off-thread; override
   it with a no-op **callable** (`server.install_signal_handlers = lambda: None`). Do **not** set it
   to `False` (a bool that gets called and raises `TypeError` on those versions), and do not treat
   the assignment as load-bearing protection on current uvicorn.
3. **The worker, the scheduler, and every DB session must live on uvicorn's event loop.** Start
   them from the FastAPI `lifespan` context. A second loop means `aiosqlite` and SQLAlchemy throw
   cross-loop errors that look like random corruption.
4. **In a `--windowed` PyInstaller build `sys.stdout` and `sys.stderr` are `None`.** structlog,
   uvicorn's logger, and anything that prints will raise `AttributeError` on first write. Replace
   both with file handles or `io.StringIO` before configuring logging.
5. **`multiprocessing.freeze_support()` must be the first statement** in the entry point, or any
   library that spawns a process relaunches the whole application.

**Single instance:** use `Local\Kestrel` as the mutex name, not `Global\`. The global namespace
requires `SeCreateGlobalPrivilege` and would block a second Windows user on the same machine.
`CreateMutexW` then `GetLastError() == ERROR_ALREADY_EXISTS (183)`; never close the handle.

**A mutex gives detection, not focus.** `SetForegroundWindow` from a non-foreground process
silently fails on Windows. The second instance instead reads `runtime.json` and issues
`POST /api/focus`, which the running instance handles by calling `window.show()` and
`window.restore()` on the GUI thread.

**A command can hold the lock.** `kestrel serve`, `run` and `worker` take the same lock and put
their name in `runtime.json` (`"command"`). The app opened beside `serve` opens its address in the
browser. Beside `run` or `worker`, or a `serve` that does not answer yet, it shows the startup card
(STA-009) at once, naming the command and what ends it, with Try again (D-UI-39906).

**Free port, not a fixed one.** A hardcoded port collides eventually, and the operator already
runs a dozen local services. **Verified in Phase -1:** bind a socket to `("127.0.0.1", 0)`
in-process, read the OS-assigned port off it, then hand it to `uvicorn.Server.run(sockets=[sock])`.
This yields the port *before* serving, which is cleaner than reading it back from the started
server. Write the chosen port and the process id to `%LOCALAPPDATA%\Kestrel\runtime.json` so the
MCP server, browser extension, and a second launch can find the running instance.

### 1.2 Preflight

A guided setup window, not a stack trace. Each check reports pass, warn, or fail, with a
remediation and, where possible, a one-click fix.

| Check | On failure |
|---|---|
| Ollama reachable at the configured base URL | "Ollama is not running." Button: open the Ollama download page. Retry button. |
| Required base models pulled | List missing. Button: pull each with a live progress bar. |
| Derived `num_ctx` models built | Button: build them (runs `ollama create` per Modelfile). |
| Effective `num_ctx` adequate per tier | Show required versus actual, offer rebuild. **Blocking.** |
| Thinking-suppression probe returns no `<think>` span | Warn with the correct parameter for the backend. |
| `OLLAMA_NUM_PARALLEL` at least max concurrency | Warn with the value to set and how. |
| Edge / WebView2 present | Almost always true on Windows 11. Offer `playwright install chromium` fallback. |
| Database migrated | Auto-fix. |
| Profile configured for at least one track | Open the profile editor. **Blocking.** |
| At least one enabled source | Open the sources page. Warn only. |

**Local AI check** (issues #144, #166; read-only, nothing is sent anywhere, no Ollama setting,
firewall rule or model is ever changed, and a warning is advice that never stops scoring). It runs
with the preflight when the local engine is in use, and reports each row as *pass*, *warn*, *info* or
**unverified**; a check that could not run (Ollama not reachable, the operating system refusing to list
connections, a setting that cannot be read) is "unverified" and is never shown as a pass:

| Local AI row | Reads | Result |
|---|---|---|
| Backend address | `llm.backends.local.base_url` | Loopback passes; any other address warns "Your text goes to <address>, not this computer." |
| Ollama bind address | `OLLAMA_HOST` | Unset or loopback passes; otherwise warns that other devices can reach it |
| Cloud model tags | Ollama's installed tags | A tag ending `-cloud` warns (prompts go to Ollama's servers) |
| Ollama cloud features | `disable_ollama_cloud` in `~/.ollama/server.json` or `OLLAMA_NO_CLOUD` (Ollama FAQ, "How do I disable Ollama's cloud features?", verified 2026-11-05 from the docs, not from a running Ollama) | On: passes. Not seen turned off: info (that is Ollama's default). Backend not on this computer, or the file unreadable: unverified |
| Connections | Remote addresses of Ollama's processes (psutil), sampled about every 100 ms **while the model probes run** and for a few seconds after; loopback is fine, a private-network address warns, a public address warns with address and port, Ollama's own download and update services are listed apart | Access denied or no list readable: unverified |
| Model digests | Installed digests against `model_digests.json` | Matches, differs (the tag has moved: warns), or not a tag Kestrel tested. Kestrel's own `kestrel-*` models are never "unknown" |

Stated limits (UI and docs): sampling can miss very short connections; name lookups are not visible;
only Ollama's processes are watched; macOS may refuse to show other processes' connections
(unverified); it proves nothing about the future. The firewall tip is copyable text for blocking
Ollama from the internet, with the note that models must be downloaded first; Kestrel does not
change system settings. A **Local AI notes** guide (`docs/guide/local-ai-notes.md`) lists, per shipped
model, what Kestrel tested and what it did not. Under the Online choice the whole check is not
needed, is not run and is not shown (see `/models`).

The same checks reach the operator in plain words as the Health check on Models, the Health check
article in Help, and step 2 of onboarding (D-UI-105); a failed check offers **Fix it**, never a
command.

### 1.3 Tray behavior

Multi-hour runs are the normal case, so the window is not the process.

- **Closing the window hides to tray. The worker keeps running.** A first-time toast says so.
  This is the default and is optional: Settings > This computer > Everyday options > "Keep running
  when I close the window" turns it off (`ui.close_to_tray`), after which closing the window is a graceful quit, the same as the tray's
  Quit. With no tray available, closing always quits, so the app is never left running unseen.
- Tray tooltip shows live state: `Kestrel — run 7: 412/900, 18/min, ~27m left`.
- Tray menu: Open, Pause worker, Resume worker, Run scan now, Recent notifications, Open data
  folder, Open logs, Quit. The labels read in plain words ("Run a search now", "Pause searching",
  "Resume searching"); the set of items is unchanged. Recent notifications opens the window with
  the notifications panel showing. The "Kestrel is still running" close notice is also kept there
  as a notification, because the operating-system banner can fail to appear (D-NOTIFY-639).
- Quit stops the scheduler and the worker, stops in-flight tasks and exits within one to two
  seconds (D-UI-90, which revises D-UI-17). A running model call gets `server.quit_grace_s`
  (5 s default, 0 to 30) before it is cut off; idle work stops at once (D-QUEUE-5). A stopped
  task keeps its row and its lease expires, so it resumes at the next launch (hard rule 5);
  nothing durable is lost.
- Icon state: idle, working, attention needed.

### 1.4 Packaging

**PyInstaller one-folder**, not one-file. One-file extracts to a temp directory on every launch,
is slow, and triggers antivirus heuristics. One-folder plus an installer is faster and quieter.

**Inno Setup** produces `Kestrel-Setup-x.y.z.exe`: installs to `%LOCALAPPDATA%\Programs\Kestrel`
(no admin rights needed), creates Start menu and optional desktop shortcuts, registers an
uninstaller, and offers a "launch on login (minimized to tray)" checkbox. The installer never
writes `%LOCALAPPDATA%\Kestrel`; after removing the program, the uninstaller asks whether to delete
that data folder too (default No; a silent uninstall always keeps it).

Bundle as package data: Alembic migrations, Jinja templates, static assets, **vendored HTMX,
Alpine, and the prebuilt Tailwind stylesheet**, the Manrope font files (SIL OFL, listed in the
third-party notices, D-UI-127), the scene and seasonal-touch art (§2.5) and the notification
sounds (D-UI-95), prompt files, Modelfiles, default config, the
vendored `cl100k_base` tiktoken encoding, the tray icons, and the in-process embedding model
(`kestrel/resources/embed_model/`, fetched at build time). Access all through
`importlib.resources`.

**PyInstaller specifics that are not obvious and will each cost a build cycle:**

| Dependency | What is needed |
|---|---|
| **Alembic** | `versions/*.py` must be `datas`, **not** analyzed modules, because `ScriptDirectory` imports them from disk at runtime. Set `script_location` to the resolved absolute path. `env.py` must contain no `__file__` arithmetic. `command.upgrade()` is synchronous and the URL must be `sqlite://`, **not** `sqlite+aiosqlite://` |
| **Playwright** | `--collect-all playwright`. The `playwright/driver` directory (`node.exe` plus `package/`) is not collected by default and nothing works without it |
| **Playwright fallback** | If Chromium is ever installed, set `PLAYWRIGHT_BROWSERS_PATH` to `%LOCALAPPDATA%\Kestrel\browsers`. The install directory is read-only |
| **scikit-learn** | `collect_submodules('sklearn')` plus explicit hidden imports for `sklearn.utils._typedefs`, `_heap`, `_sorting`, `_vector_sentinel`, and `scipy.special.cython_special`. Adds roughly 150-250MB to the bundle |
| **pywebview** | The EdgeChromium backend needs `pythonnet`/`clr`. Historically the most fragile hook in this stack; verify it in the Phase -1 spike, not in Phase 14 |
| **tiktoken** | Ship the encoding file as data and set `TIKTOKEN_CACHE_DIR`, **and add `tiktoken_ext.openai_public` (with `tiktoken_ext`) as hidden imports.** Verified in Phase -1: the encoding constructor is a namespace-package plugin invisible to the module graph, so without the hidden import `get_encoding("cl100k_base")` fails in the frozen app even with the cache vendored. The `blobfile` missing-module warning is benign (tiktoken's *remote* loader, unused offline). **The vendored cache file must keep its exact SHA-1 name** (e.g. `9b5ad71b…`, the hash of the blob URL); tiktoken locates the cache by hashing the URL, so renaming it forces a network fetch. Vendor by running tiktoken once online with `TIKTOKEN_CACHE_DIR` set and copying the cache dir verbatim |

Yes, sklearn costs more bundle size than the Chromium being avoided. The Chromium decision is
about avoiding a **download and a second browser engine on the machine**, not about bytes.

**Do not bundle Chromium.** Playwright uses `channel="msedge"`.

**Do not bundle Ollama or any Ollama model.** They are external dependencies preflight
verifies. The one exception is the in-process embedding model (`SPEC.md` §8.1.1): about 90MB of
ONNX weights plus `onnxruntime` and `tokenizers`, fetched and hash-verified at build time by
`scripts/fetch_embed_model.py`, so a hosted-only install needs no Ollama for embeddings.

Version stamping: a single `__version__` feeds `pyproject.toml`, the installer, the window
title, the `/health` response, and the About page.

### 1.5 Update checker

Kestrel tells the operator when a newer release exists and shows what changed. **It never
downloads or installs anything.** The operator downloads and runs the installer themselves. Two
public promises bind this subsection, and every rule below keeps them:

- "Asking is fine; installing on its own is not." Checking for a newer release is a request out
  to the internet. Kestrel says it does this, lets the operator turn it off, and never downloads or
  installs anything without the operator's click. "It never acts on your behalf" covers this.
- "Send nothing about the user." The check is a plain request for the latest release version. It
  sends no ID, no profile details and no usage data. "You are not the product" covers this.

**When it runs.** About 60 seconds after startup, then every 24 hours while Kestrel runs. On by
default. A switch in Settings turns it off, and while it is off no request is made at all,
including the startup check.

**Where it goes.** `https://kestrelapp.co/latest.json`, not the GitHub API (D-UPD-4). The check
goes to kestrelapp.co rather than GitHub; the rules above apply unchanged.

**What the request carries.** These headers and nothing else:

- `User-Agent: Kestrel-Updater`
- `Accept: application/json`
- `If-None-Match: <cached ETag>`, only when a cached copy exists

No version, no query string, no cookies. The User-Agent is fixed so the running version never
leaves the machine through it (D-UPD-3).

**What the response carries.** The feed, schema 1:

```json
{"schema":1,"version":"0.4.0","published_at":"2026-11-02T15:00:00Z",
 "download_page":"https://kestrelapp.co/download",
 "downloads":{"windows":{"file":"Kestrel-Setup-0.4.0.exe","url":"<asset url>","sha256":"...","signed":false},
              "macos":{...},"linux":{...}},
 "releases":[{"version":"0.4.0","date":"2026-11-02","notes_md":"### New\n- ..."}]}
```

- `releases` holds the last 10 CHANGELOG sections, newest first. Prerelease versions are never
  written to the feed.
- A feed whose `schema` is not 1 is ignored quietly: no banner, no error.
- `downloads.<platform>.file` and `downloads.<platform>.url` name this platform's installer on the
  GitHub release; the download button below opens that address once it passes the allowlist.
- `downloads.<platform>.sha256` is published so the operator can check the file they downloaded
  against it, and the release-notes dialog shows it behind Show details. Kestrel does not download
  the file, so it does not check it.

**What the operator sees.** A newer version is one that is higher than `kestrel.__version__` by
semantic version comparison. Then:

- A non-blocking banner on every page that reads "Kestrel 1.5.0 is available. You are on 1.4.0."
  (the new and the running version numbers), with Show details, Later and the download button
  described below. The banner and every other surface never say "restart to update" or "install
  now": Kestrel does not update itself, and wording that implies it does breaks the promise above
  (D-UI-93).
- "See what is new" opens a dialog with the `releases` sections newer than the running version,
  newest first. Release notes render `**text**` as bold after escaping, and nothing else: no
  links, no other markup, and raw HTML in the notes is always shown as text. The dialog says where
  the file comes from ("The file comes from GitHub, the Kestrel release page.") and, behind Show
  details, lists the file name, the release and its SHA-256 so the operator can check the file
  they downloaded.
- **Release notes links (D-UPD-11).** "Release notes" (About beside the version, and the
  what-is-new dialog's fallback when the feed has no notes) opens the running version's GitHub
  release, `https://github.com/distantsoil/Kestrelapp/releases/tag/v<version>`, built from
  `kestrel.__version__` only. The version is checked with fullmatch and ASCII digits (`X.Y.Z`,
  optionally `-prerelease`); a dev or unparseable version falls back to the full CHANGELOG.
  "See every change" (About, and the what-is-new dialog's footer) always opens the full
  CHANGELOG. So does any build whose tag is not known to exist: no cached feed yet, or a build
  ahead of the newest version in it (a prerelease build reports its base version, whose tag exists
  only once the stable release does). A prerelease version opens its tag only when the feed names
  that exact version, which it never does, so in practice it opens the CHANGELOG. The what-is-new
  fallback text names its target: "GitHub release page" or "full changelog". Nothing about the
  person is in either address.
- One tray and bell notification per new version. The daily check does not repeat it.
- **The download button (D-UPD-8, D-UPD-9).** On the banner, in the release-notes dialog, in the
  Settings and About check results and on the bell notification, one button reads "Download
  Kestrel 1.5.0" and opens this platform's installer file from the GitHub release in the default
  browser, so the file downloads with no site visit. The browser saves the file and the operator
  runs it; Kestrel still never downloads, verifies or installs anything itself. Kestrel opens
  only an https address of exactly the form
  `https://github.com/distantsoil/Kestrelapp/releases/download/v<version>/<file>`, rebuilt on
  the machine from validated parts: `<version>` equals the feed's own `version`, `<file>` equals
  `downloads.<platform>.file` for the running platform (`windows`, `macos` or `linux`), that
  entry's `url` says exactly that address, and its `sha256` is 64 hex digits. The feed's string
  is never placed in a link as given. Any other value (plain http, another host or repository, a
  version that differs from the feed's, a query string, fragment, userinfo or port, a file name
  with a path in it, a malformed checksum) or a missing entry falls back to `download_page`,
  validated as before (D-UPD-7), and the button then reads "Get it from kestrelapp.co". The link
  carries no query string: nothing about the operator is sent.
- The first launch after the operator has installed a newer version shows a one-time "Kestrel is
  now on version X" dialog: the version they came from, the `releases` sections since then from
  the cached feed, "See every change", "Got it", and the line "Nothing about you was sent to
  check for updates." With no cached notes the dialog is skipped quietly.
- Settings > This computer > Everyday options has the switch ("Check for updates automatically"),
  the running version with the time of the last check, and a "Check now" button. Behind Show
  details: "Kestrel checks kestrelapp.co once a day for a newer version. Nothing about you is
  sent. The installer comes from GitHub, the Kestrel release page: your browser saves the file and
  you run it. Kestrel itself never downloads or installs anything. You choose if and when to
  update." The same switch is the one described under "When it runs".
- **A self-updater is deferred.** Downloading, verifying a signature and installing without the
  operator running the installer is a future, separately planned feature (the private decision log, Deferred)
  that would also need the public promise wording reviewed. Nothing in this section may be read
  as allowing it. Opening the file's address in the browser is not a self-updater: the browser
  saves the file, Kestrel reads nothing back, and the operator runs the installer.

**When it fails.** A network error, a non-200 response or malformed JSON is logged with context
and tried again at the next interval. A failed check never blocks startup, never shows an error to
the operator, and changes nothing on screen unless a newer version is confirmed. The ETag is kept
on the operator's machine, so an unchanged feed costs a 304.

The release side that publishes the feed is in `docs/RELEASING.md`. The decisions are D-UPD-1 to
D-UPD-10 in the private decision log.

### 1.6 In-app announcements

A dismissible notice on Today can tell the operator about a change. The shipped list is empty;
the mechanism stays for a future notice. **It is local.** The text is fixed in the build
(`kestrel/web/announcements.py`), nothing is fetched, and there is no remote announcement feed:
Kestrel never phones home for this.

- Each announcement has an id. Today carries one slot (D-UI-157) that loads `GET /announcements`
  and shows the first announcement not yet dismissed.
- "Got it" posts `POST /announcements/{id}/dismiss`, which stores the id in the
  `ui.announcements_dismissed` setting row on this install (not the browser), then empties the
  slot. The sentence after a restore or a clear that was stopped (D-DATA-40111) comes first in this
  slot; closing it removes its row, so the next stop is said again. A later announcement has a
  new id and shows again. An unknown id is ignored with a 200; a
  failed write is logged and answered with a plain line, never a 500.
- UI only: it never appears in a PDF, export or generated document.
- It reuses the update banner's pattern (an htmx slot and the `warnbox` token styling). There is
  no second banner system.

### 1.7 Window, frame and controls

**Size (D-UI-87; revises D-UI-14 and the 90 percent rule recorded under D-UI-21).** The window
opens at one fixed design size of about 1680x1000 logical pixels, never larger than a 15-inch
laptop's default scaled resolution (about 1710x1107). It is not maximized and it is not a
percentage of the screen, because a percentage looks wrong on an ultrawide display. On a smaller
screen it is clamped to the usable area (the screen minus the taskbar or dock and a margin).
The minimum stays 960x640 and the operator can resize freely. The fallback when screen size is
unavailable is 1440x900.

**Reflow, not scroll.** The layout is fluid (grids that drop columns, container queries), so a
smaller window rearranges its content instead of adding scroll bars or a horizontal page scroll.
The design range is 1280 to 1680 wide. Examples: Today shows fewer cards with the next one
peeking from the edge; below 1100 the sidebar collapses to an icon rail rather than hiding;
Settings' section list becomes a top bar at 1300 and below so help cards stay on the right.

**Frameless window with controls in the sidebar (D-UI-88).** The window uses
`webview.create_window(frameless=True)`; the operating system title bar is not shown. The window
controls sit at the top of the left sidebar on every page, above the Kestrel mark:

- **macOS:** the real traffic lights (close, minimize, full screen) kept over a transparent,
  full-size title bar through a small pyobjc setting, which keeps native behavior, including the
  full-screen tile menu. They are not drawn by the app.
- **Windows and Linux:** minimize, maximize or restore, and close, drawn by the app, with a red
  hover on close.
- **Close means close to tray** (§1.3), or a graceful quit when close-to-tray is off or no tray
  exists. The controls reach the shell over HTTP: `POST /api/window/call/<name>` on the app server
  (the loading page posts to its own server), and the shell's news for the page (maximized, the
  closing screen, the update dialog) is a long poll of `/api/window/events`. Never pywebview's
  `js_api` or `evaluate_js`: both build code from strings in the page, which the policy (§2)
  refuses. The `closing` guard of §1.1 is unchanged.
- **Drag and resize.** The top of the sidebar and the top row of the page are the drag region;
  a double click on it toggles maximize. Edge and corner resizing must work on every platform. It
  is not optional, and a build that cannot resize from the edges does not ship. Keyboard window
  management (Win+Arrow snap, Alt+Space menu on Windows) must keep working.
- **Known risks, to verify on real hardware:** a frameless Windows window may lose Snap Layouts on
  the maximize hover and may lose edge-resize unless the window procedure is handled; macOS
  full-screen behavior depends on the pyobjc tweak. These are local-required gates
  (logged as blocked, requires local, in a cloud session).
- The operating-system button colors are the one place a non-token color is allowed (they mimic
  the system).

The earlier idea of tinting the native Windows title bar to match the theme is superseded by this
design; frameless is no longer a later trial behind a setting.

### 1.8 Launch, quit and relaunch

- **Launch** (§1.1): window first, loading screen, then the app. The status line names what is
  happening in plain words ("Opening your data"). The first launch after an update shows
  "Updating your data to the new version" while migrations run.
- **Startup failure** (D-UI-89): the same window shows "Kestrel couldn't start" with one plain
  reason sentence (for example, another app is using the connection Kestrel needs), the buttons
  Try again, Open logs folder and Quit, and a Show details block with the startup step and the
  cause (ports tried, log file name). Never a stack trace. The reassurance line says the operator's
  roles and settings are safe on this computer.
- **A slow start is waited for** (#148, D-DESK-2): if the server thread is still alive when the
  first 30 s pass, the wait extends to 90 s in total, and the loading page says "Still starting
  (N s)" every few seconds with a Cancel button. Cancel is neither a quit nor a counted failure:
  the window stays, and its card "The start was cancelled." offers Try again and Quit. A start
  that never answers saves a thread dump (every thread's stack, the waiting tasks by type and
  status, the last errors) to a file in the logs folder, and the card names the file.
- **Try again** (#148): a new start stops a server a previous attempt left running first (a
  graceful shutdown, up to 35 s) and only then starts. If the old server is still alive when the
  stop times out, the start is refused with a plain "wait a moment" message. A second server never
  starts beside a live one: one database, one event loop, one process.
- **Safe mode** (#130, D-UI-252): each start attempt is counted in `startup.json` in the data folder
  (`paths.startup_health_json`) and the count is cleared when the app is up. After two failed starts in
  a row the next start does not try again by itself: the same window says "Kestrel could not start
  the last two times" and offers **Start with optional features off** beside Try again. Safe mode
  lasts for that run only. It leaves the database, the web app and the pipeline worker on and skips
  the optional starts: the MCP server, the scheduler, the update check, the notification delivery
  loop, model setup tasks and keep-awake. The Settings MCP card says so while it is on.
- **Data saved by a newer Kestrel** (#105): when the database's revision is newer than this build
  knows, the same window says "This data was saved by a newer Kestrel (x.y.z). Install the latest
  version to open it." with a Download latest button and no Try again (it would fail the same way).
  Kestrel never changes or downgrades that database. The release number comes from one setting row,
  `app.saved_by_version`, which every build writes when it opens the database and never lowers; it
  is named only when it is newer than this build, and a database saved before the row existed (or
  with an unreadable one) reads "a newer Kestrel" with no number, never an invented one.
- **Relaunch while the old copy is still closing:** the new launch finds the mutex held, reads
  `runtime.json`, and instead of failing or opening a second window shows "Finishing closing the
  last session" and opens by itself when the old process has exited. The operator never has to
  click again.
- **Power button** (D-UI-197): the top row ends with a round power button beside the bell, theme
  toggle and avatar, tooltip "Quit Kestrel", in the window and in the browser. It opens the same
  Quit dialog as the palette's Quit entry.
- **Quit** (D-UI-90): a short closing screen ("Closing Kestrel. Your work is saved and picks up
  where it left off next time."), in-flight tasks are stopped (their rows resume at the next
  launch, and the quit gives back each one's in-flight attempt, SPEC.md §4.6), and the process
  exits in one to two seconds. Quit never waits up to 30 seconds.
- **Measure.** Launch and quit times are measured before and after on real Windows and macOS
  machines; this cannot be verified in a cloud session.

---

## 2. Web UI

Server-rendered Jinja, HTMX for partial updates, Alpine for local state, vendored Tailwind.
Paper and Indigo (D-UI-53): indigo `#4F5BD5` on white paper, with a dark variant of the same
palette. Every color comes from the theme tokens in `kestrel.css`, never a hardcoded hex in a
template. Everything works offline.

**Content-Security-Policy (D-INST-8, D-SEC-56 to D-SEC-61).** Every app response, whatever made
it (a page, an htmx partial, JSON, a static file, a download, a redirect, a 404, Starlette's own
500 or TrustedHost 400), carries exactly one policy, the same bytes everywhere:
`default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:;
form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'`. No page has an
exception. So templates carry no inline `<script>` (a JSON data block is not a script), no
`<style>`, no `style=` attribute, no inline handler, no `hx-on`, no htmx trigger filter and no
`js:` value: scripts are files under `/static/js` loaded where the inline code was; a static
style is a `u-*` class (`csp.css`); a value the template computes is a `data-k-style` attribute
that `k-head.js` applies through the CSSOM, for an allowlisted set of properties and plain values
only; handlers and htmx extras are `data-k-*` attributes handled in `k-head.js`. htmx runs with
`allowEval` and `includeIndicatorStyles` off and without `style` in `attributesToSettle`; Alpine is
its CSP build, with components registered through `Alpine.data`. A print document shown in the
app (a resume, a letter, a prep pack) has its stylesheets served as `/frame-css/<sha256>.css`,
since a `srcdoc` frame inherits the page's policy; the PDF path keeps them inline. The desktop
loading page carries the same policy from the shell's own server (§1.1), and the desktop window
reaches its pages only over HTTP (§1.7), never through code built from strings. Browser tests
fail on any policy violation on any page they visit, and the route crawler fails any answer that
carries markup the policy refuses.

**Global chrome:** a track switcher that persists and scopes every page: when both tracks are in
use, two tabs (Employment | Consulting, no "Both" view), each with a badge counting what waits
for the operator on that track (Worth a look plus follow-ups due, hidden at zero); with one
track in use, no switch (D-UI-57); the two-line status readout at the foot of the sidebar (below);
a notification bell; a command palette (below). The Pipeline nav badge counts the active
tab's roles not yet rated (its Being scored group), in the same badge style as Calibrate, hidden
at zero, with a small spinning ring beside it, and on the Being scored header, only while a run
is active (the worker not paused and work waiting on a track that is switched on); reduced
motion stops the spin (D-UI-61). Every badge counts exactly the rows of the page or chip it
opens, on the active tab's track. A switched-off track does not scan or score (its tasks wait,
unclaimed), and its open pursuits are never hidden: Today's Applications card and Applications name the
track and link to its board (D-UI-68). Work the operator asked for (Score again, a Retry, an MCP
scan) is never held by the switch.

**Frame and navigation (D-UI-91).** The left sidebar holds, top to bottom: the window controls
(§1.7), the Kestrel mark, the track switcher (when two tracks are in use), the page list in three
groups, and the status readout. Help and About sit at the foot. Where a track changes a label,
the nav follows it (Applications reads Leads in consulting mode).

| Group | Entries |
|---|---|
| Work | Today, Pipeline, Applications (Leads), Profile, Interview prep, Offers |
| Learn | Calibrate, Analytics |
| Setup | Sources, Models, Runs, Settings |
| Foot | Help, About |

There is **no Bench entry**: the model check lives under Models (§2.1 `/models`). Pages with no
nav entry are reached from where they are needed: a role, the company page, the tailor-resume
page, Needs another try and the interview-prep pack for one role. Every nav item has an icon.
Below 1100 px the sidebar collapses to an icon rail; it never disappears.

**The icon rail, the open sidebar and the pushpin (#126, D-UI-249).** The sidebar has two forms in
the page: the full sidebar (232 px) and the 68 px rail. The rail is chosen (the toggle at the top
of the sidebar, or Ctrl B / Cmd B) or forced by the window: under 1100 px unless pinned, and under
900 px always (700 px and under is the bottom bar). Owner decision (2026-11-05): "The original
intent was that it does not resize the window, but expands /over/ existing content until a
pushpin is selected. After inactivity the sidebar should collapse."
- *Open over the page.* The toggle (or Ctrl B) on the rail draws the full sidebar OVER the page.
  The page does not move or reflow; the rail's column stays 68 px. It fades and slides in and out;
  reduced motion snaps. This works at every width the sidebar exists, the minimum included.
- *Close.* An open sidebar closes by the toggle, Esc (focus returns to the toggle), a press
  outside it, choosing a page, and after 5 seconds of inactivity. The idle timer runs only while
  the pointer is outside the sidebar and no keyboard focus is inside it; the pointer entering or
  focus arriving cancels it.
- *Pushpin.* A pushpin in the open (or in-page) sidebar keeps it in the page: it then takes layout
  space and pushes the content. Pinned is `aria-pressed` and is remembered. On the open rail it is
  off; pressing it pins (the grid eases to the wide width while the sidebar stays drawn at full
  width, so no text clips). In the page it is on; pressing it returns the sidebar to the rail.
  Under 900 px the pin is disabled with a tooltip, and a pinned choice falls back to the overlay.
- *Remembered, server-rendered.* The `kestrel-side` (rail chosen) and `kestrel-side-pin` cookies,
  with localStorage copies. The server renders `k-side-collapsed` or `k-side-pinned` on `<html>`
  and `is-side-collapsed is-rail` on the window, so first paint is right; blocked storage falls
  back to the cookies, and a missing or bad value renders the default (full above 1100 px).
- *The rail keeps* a compact track switch (one letter per track, full name as tooltip and
  accessible name), the counts as badges, the status dot and the window controls, stacked so all
  three fit 68 px. The toggle's arrow, `aria-expanded` and tooltip always reflect the real state.
- *One width variable.* `--side-w-now` is the sidebar's width in the page; the grid, the toast
  stack and the Profile save bar read it and move with it. An overlay does not change it.

There is no fixed top band. The search field, the bell, the theme toggle and the avatar sit at
the top of the page and scroll with it, with the page title and today's date under them. The
avatar is a link to Profile; Kestrel has no accounts. Company logos and job-board logos are not
used anywhere (D-UI-126): a company is shown as a lettered monogram badge.

**Status readout (D-UI-91).** Two short lines, never wrapping (an ellipsis if too long):

1. Activity: "Idle · next run 8:00 AM", "Working · search 3 of 5" (live, in the same step words
   as the Runs page), or "Problem · 2 failed scoring". The problem form is a link to Needs
   another try (§2.1 `/quarantine`).
2. The AI in use: "Local AI ready · <model>", "OpenRouter key · $4.82 left", or, in Both mode,
   "Local + OpenRouter · $4.82 left". A provider that does not report a balance shows no amount.
   Low credit turns the line amber (default threshold $1) and raises a "needs attention"
   notification (§6).
   While a run is working, this line and the Today run card show what that run is really using
   (#103): a run keeps the settings it was confirmed with, so a change to where the models run,
   the model, reasoning or parallel requests applies to the NEXT run. The line's tooltip says so,
   and the save that made the change answers with a notice ("This run is still using <model>
   <online|on this computer>, as confirmed. Your change applies to the next run. Stop the run if
   you do not want it to continue.") and a Stop the run button (the Runs page's Stop). No notice
   appears when no run is working, and each distinct change is announced once.

The balance comes from the provider's key endpoint (OpenRouter `/key`, `limit_remaining_usd`
through `providers.verify_key`). It and the provider's model list are the two reads the
online-models disclosure names in the text the user ticks ("Online models will periodically check
the model list and your balance with your provider. Nothing else is sent.", D-REL-41). They run
only while online is actually in use and that tick is current (`hosted_balance._eligible`,
`setup_state.online_not_in_use_now`, `hosted_mode.active`); a stale tick holds the reads as it
holds the sends. Each read goes only to the key's own provider host and carries the key and
nothing else: no body and no query. The balance is cached for 5 minutes (a failed read for 1
minute) and the model list for about a day. Within that, a page that shows the credit left or an
online model picker may start a read when the cache is cold; the routes that may do so are exactly
those in `tests/_crawl_support.py` (`BALANCE_ROUTES`, `MODEL_LIST_ROUTES`), and any other page view
that reaches a provider fails the crawl. The status polls (`/status/rail`, `/api/status`) never
wait for it (#106): a cached reading answers at once, an expired one is shown while a background
read replaces it, and with none yet the read starts in the background and the line appears on a
later poll. The ask-first dialogs read it in place so the confirmed line can state the credit left.
A failed refresh keeps the last value and says nothing; a slow or failed read is unknown, never $0.

**Command palette (D-UI-91).** The search field opens a palette (Ctrl+K on Windows and Linux,
Cmd+K on macOS; the label in the field follows the operating system). With an empty query it
shows Recent entries and two suggested actions. With a query it groups matches under Roles,
Companies, Settings and Actions, with the matched text highlighted, keyboard movement (up, down,
Enter, Esc) and a result count. Actions include Run a search now (opens the Run now dialog),
Open Calibrate, Turn on dark mode (it reads Turn off dark mode when dark), and Pause searching.
Settings entries are searchable by plain words and synonyms (for example "ollama", "backup",
"linkedin", "dates"). An empty result says what to try, in one line. The palette only navigates
and runs the actions above; it never sends anything.

**Error and notice text (D-SEC-2).** A response never carries exception text, a file path or a
URL taken from an exception. The route logs the exception (`error_type`, `error`, the ids) and
shows an authored sentence plus `plain_error(exc)` (`kestrel/web/errors.py`), which returns an
exception's own message only when it is a `UserFacingError` (`kestrel/errors.py`), a type whose
text Kestrel wrote. A redirect notice travels as `?msg=<code>`, never as text: the page looks
the code up in `kestrel/web/flash.py` and shows nothing for a code it does not know, so a
crafted link cannot display a message of its own.

### 2.1 Pages

**`/` Today** (D-UI-92; replaces the Dashboard and the run panel of D-UI-59 and D-UI-60 on this
page)
The daily start. It opens with the page's scene (§2.5) behind a time-based greeting by first name
("Good morning, Jordan.", "Good afternoon", "Good evening") and one line of purpose. Below it, top
to bottom:

- **Status strip**, three clickable segments that stack vertically below about 1300 px.
  1. *Last run* (its local time and outcome), which cross-fades to *Next run* every few seconds
     and holds on Last run while a problem exists. It carries the Run now action.
     Its hover background follows the strip's outer radius only (square on the inner edges,
     clipped inside the strip).
  2. *New roles found*, with live counts while a search is running ("12 rated · 2 failed · 2
     pending").
  3. *The model*: on this computer, "Model on this computer · <model> · local and private"; with
     the operator's own key, "Online model, your key · <provider> · <model> · BYOK · $4.82
     credit left"; in Both mode, "<local model> · <provider> · $4.82 left". The run is global,
     one figure for every track, as before.
- **The retry note**, shown only when something needs it: "N roles need another try. The AI could
  not read its own answer. They are kept in Pipeline." with Review, which opens Needs another try
  (§2.1 `/quarantine`). It is not shown on the first-run Today that carries the walkthrough
  (D-UI-116), and it never shows a past run's problems.
- **The sleep note** (issue 303, D-UI-30301), below the retry note, in the same strip family with
  the info tint: "This run paused for 17 minutes while this Mac was asleep." ("1 minute"; an
  hour or more reads "about N hours"). It shows only when the stall monitor measured a sleep of a
  minute or more from the Mac's second clock (`slept_ms`) and the wake falls inside the latest
  run's time span; a stall with no measured sleep is never called one. Other systems record no
  sleep, so it never shows there. Kept in memory: a restart forgets it. Not on the first-run
  Today.
- **The quick-round strip** (issue 171, D-UI-272), below the retry note and above Top matches, in the
  retry note's strip family with the info tint. It offers "N roles to sort, yes or no. About a
  minute." (the real N, up to 10) and shows after the first finished run, then after every 3rd
  finished run (a run that finished normally, status done; D-LEARN-8), only with at least 5 roles
  Calibrate can ask about and never while a run is active. It names the next unlock with the real counts ("6 of 15 answers. At 15, Kestrel ranks new roles
  using your examples.", then 30, then 200). "Start sorting" opens the round; "Not now" offers "Ask
  after the next 3 runs" and "Stop asking", each closing the strip with a toast that has Undo, which
  restores the strip exactly. State lives in settings rows, never browser storage. The same
  offer can be turned off or changed in Calibrate ("Offer a quick round after runs"; "How often":
  after the first run then every 3 runs, after every run, or once a week).
- **New signals** (Consulting only, above Top matches): public trigger events with their fit,
  and Research, Add to leads and Not relevant. Trigger events appear only here.
- **Top matches today**: the best of today's newly found roles, ranked by fit, whatever the score
  (a day that only produced 1s and 2s still shows them). Today's roles only, not the backlog.
  Only roles with a full review and a fit score become cards (D-UI-211). Eligible roles still
  waiting for that review count as "N more being reviewed" under the heading, never as cards.
  The count is absent at zero; its line reserves space so completing a review does not shift
  the screen. The existing refresh inserts the finished role with the arrival animation and
  updates the count in place. The first reviewed card replaces the empty state with a smooth
  height transition. The heading's found count still includes all roles found today.
  A horizontal carousel of fixed-width cards (about 270 to 300 px): a wider window shows more
  cards, a narrower one fewer, with the next card peeking from the edge. Arrows, keys, the page
  dots (large hit area), and touch, pen or mouse dragging move it (a drag never presses the button
  under it). A tap or click on the active card's body opens its summary, as Review does, with a
  brief press; a drag never opens it, a tap on the peeking card moves to it, and the card's own
  controls do only their own job (D-UI-223). A card shows the company monogram, the title (two lines reserved so every card has
  one height), company and place, the fit word and score out of 5, pay (an estimate is labeled
  "est." with a hover disclaimer and its sample size, hard rule 6), skill tags (the operator's own skills, from their resume skill groups and profile must-haves, that
  the posting mentions, matched by text with no model call), and a short "why it fits" of two to
  three sentences (clamped to three lines, labeled as model-written): the evaluation's
  `headline_reason` followed by the evidence line of its strongest `b_fit.matches` entry, so
  it adds no model call and no new evaluation field (D-UI-92). Actions: a bookmark
  (Save for later, distinct from Shortlist, retrievable under the Saved chip in Pipeline), Shortlist
  (Add to leads in consulting), and Review. Shortlist or Save for later removes the card
  (it fades, collapses, and the shortlisted
  role appears in Decisions waiting); Review alone does not. When every card is actioned a single
  dashed card says "You're done for now! Run another scan or check out your pipeline." with Run a
  scan and Open Pipeline. With nothing yet, one dashed card shows "New roles appear here after
  today's run." (or "New opportunities appear here after today's run." in Consulting) with Run a
  scan. The card has no heading and is an item in the matches list. The status stays in the
  subtitle beside Top matches today.
  A new match during a scan opens a gap at its ranked position and the card rises in with a brief
  brand ring and a NEW tag; if the operator has scrolled the carousel the view stays anchored.
  Review opens the role in a slide-over panel on the right (§2.4) with "Open full role".
- **Decisions waiting**: roles the operator has not decided (shortlist, applied or set aside)
  plus shortlisted roles not yet applied to. In Consulting: undecided work plus leads not yet
  contacted (Draft outreach, I reached out). Tailor resume, here and in the role summary, opens the
  Tailor page as the role page's own button does, or the role page while there is no resume
  (D-UI-39785). Rows slide out when actioned. **One definition of
  "needs a decision" (D-UI-249, issue #113):** a role in Worth a look or Maybe that is either
  undecided (no shortlist entry, not saved, no label of the operator's, first seen before today
  because today's roles wait in Top matches) or shortlisted and not yet applied to. The count
  here, the Pipeline **Your call** chip and any alert that counts decisions all read that one
  definition (`needs_decision_clause`, `needs_decision_count`), so they always agree. A Maybe
  role counts whether or not it was flagged for review.
- **Applications needing action** (Leads needing action in Consulting): follow-ups and interviews
  coming up (Consulting: proposal due, follow-up, call), with the same verbs as Applications.

The page no longer carries the Calibrate count (the nav badge does), the errors and quarantine
count (the sidebar status and the retry note do), the source health grid (Sources), or the honest
summary (Analytics, "Summary"). Confidential mode redacts the current employer as on every list.
The launch entrance is a short stagger (sidebar, nav items, header, greeting, scene, strip, cards,
panels, in about 1.5 seconds, 8 to 10 px of movement); it is off under reduced motion.
A fresh install (no completed onboarding, no `profile.yml`, no stored `llm.mode`) is redirected
from `/` to `/onboarding`; an install whose onboarding is not complete gets a banner ("Finish
setting up Kestrel: 2 steps left. Add your resume text and choose how scoring runs.") that links
there (D-UI-30, D-UI-116).

**`/onboarding` Onboarding wizard and walkthrough** (D-UI-30 as revised by D-UI-116; replaces
the Setup page and the earlier ten-step list)
One self-contained flow from model setup to the first search, for an operator who has never seen
Kestrel, followed by a short tour of the real app. Full-page (no sidebar) with the scene band,
"Step N of 6", a progress row whose ticks are read from the real state on every render, Back and
Next on every step, and a help panel on every step (what this is, why it matters, what happens
next). It is meant to take about five minutes. The current step, the steps passed and the steps
skipped persist in the setting table (`onboarding.state`), so a killed app resumes at the same
step ("Picked up where you left off"). Steps:
1. **Welcome**: what Kestrel does (finds roles, scores the fit, tailors the operator's own resume
   lines, tracks applications) and never does (never applies, emails or messages anyone, never
   logs in to a site as you; it drafts and hands over), privacy (local by default; online only if
   chosen, and it asks first and shows what would be sent), free and "you are not the product".
2. **How Kestrel will think**: detected hardware, "Our pick" and the low-spec warning, and On this
   computer, Online model or Both completed inside the step. Online: a plain explanation of
   bring your own key, where each provider's keys page is, provider, key, "I understand what gets
   sent" box, and Connect (the same connect service as Settings > This computer). Local: install
   the local AI helper, models download in the background and the operator may continue while
   they finish; Kestrel keeps trying if a download fails. Next needs a choice (and a connected
   account for Online). For review (D-HOSTED-40517, D-HOSTED-40521), the Online model
   and Both choices show an existing subscription section above Bring your own key.
   Show equal radio cards labeled Claude and ChatGPT in that order, neither selected.
   Use “Sign in with Claude” and “Sign in with ChatGPT” as the captions in both
   modes (D-UI-40527). Keep account-specific details in the selected notice.
   Selection opens that account's notice without signing in or changing any approval.
   The radio controls which setup panel is visible. Switching panels does not disconnect
   an account or choose a scoring model.
   OpenCode Go is the fifth Bring your own key choice (D-HOSTED-40520). Keep the
   approved access, session, retention and balance notice visible above the key until
   the provider changes. Reuse a current enabled online approval. Never infer consent
   from a key, a selected card or account sign-in.
   Follow D-HOSTED-40526. ChatGPT uses the Models disclosure. One Continue action
   starts sign-in and model discovery. With current enabled approval, the returning
   user sees the plan and model in the setup status. No second scope choice. Keep
   first approval and resuming a pause explicit. Leaving the panel while waiting
   removes the automatic finish action. A late catalog response cannot select
   ChatGPT after the user switches to Claude. Starting Claude login elsewhere
   also cancels an earlier automatic choice (D-HOSTED-40528). A status read
   cannot select a plan. Closing the Models drawer while waiting ends automatic
   setup too. Keep the scoring table, active plan and sign-in controls current
   after switching or signing out, without a page reload (D-HOSTED-40534).
   The Claude card is for browser OAuth with a
   Claude subscription. Setup and Models never lead to the assistant switch. Identity
   alone, a missing plan entitlement or a running MCP server cannot enable scoring.
   In the local review (D-HOSTED-40532), Continue with Claude always asks
   the installed client for its own browser login. Do not adopt a previously
   signed-in account on a click or after a failure. Only the active returning panel
   can complete the choice. Show the actual result and allow cancellation.
   With current enabled approval, select the account's previous supported
   model or Sonnet for all online steps. The user can select Opus or Haiku
   in Models. As with ChatGPT, show the disclosure for first or stale approval,
   keep paused work paused and retain separate confirmation for a deeper read.
   Keep normal local steps local. Disconnect from Kestrel without signing out of
   Claude Code. Do not send users through a sample workflow or assistant setup.
   D-HOSTED-40532 keeps both subscriptions under the existing online approval.
   Use the owner-approved private introduction and provider details, including
   Claude Code's operating system and temporary folder disclosure. Explain
   resume-based title suggestions and writing alongside matching. On return
   to the active ChatGPT form, focus, polling and Check sign-in can continue
   the same attempt. Outside that form a status check is read-only. Append
   only a fixed stage reference to the local browser failure response.
   D-HOSTED-40533 shows the verified account during ChatGPT discovery. After
   leaving and returning to a pending Claude panel, show refreshed local status
   and require an explicit action to resume. Clear everything and cancellation
   invalidate any unconsumed Claude result, including a delayed Apply form.
   D-HOSTED-40535 covers a hard reload or reopening a waiting panel in Models
   or setup. Refresh the visible panel from local status on window focus and
   while waiting. Stop when the browser login ends. Do not discover models,
   inspect Claude Code credentials, bind an account or select a plan on that read.
   Preserve explicit continuation controls for the returning user.
   For plan approval, group the short disclosure by step in Models and setup.
   Keep the full wording accessible in the Full disclosure fold. Presentation does
   not change the acceptance record or the data permitted to leave the machine
   (D-HOSTED-40543).
   For first approval, Accept and turn on online models records the current
   disclosure and enables online models in one explicit action. The existing
   confirmation for individual requests still applies (D-HOSTED-40545).
3. **About you**: first name (required, so Kestrel can greet by it), last name, email and city
   (these fill the top of the resume and stay on this computer), and "What are you looking for?":
   Employment, Consulting and contract work, or both (at least one). Headline, phone and
   LinkedIn link sit behind "Add more details" (the LinkedIn link is a real field, section 2.1b).
   The phone field and the Profile About you phone
   field follow the phone rules in section 2.1a below. Choosing one track leaves the other's questions
   out of step 5 and out of the count. Saved for every track in use.
4. **Your resume**: the Documents import (read, check what Kestrel read, accept) embedded. Word,
   PDF, plain text or pasted text. A line that does not match the file is flagged; the operator
   uses the original or leaves it out, and Next is blocked until flagged lines are resolved. It
   is skippable ("Skip for now: no tailored resumes until you add one"); Kestrel still finds and
   scores roles without it. The proposal carries the approval and the save (D-UI-65).
5. **What you want**: a short section per track in use, then where. Employment: target titles
   (with Suggest titles), pay minimum, "Keep roles a little under your minimum" with how far
   under (Exact, 2, 5, 10 or 15 percent, default 5; the same control as Profile, §2.1 `/profile`), work mode
   (remote, hybrid, on-site). Consulting: work offered, project length in weeks, day-rate floor.
   Where: places by name plus nearby towns, or remote only (matching is by name, not distance).
   Level, deal-breakers, sectors to skip and similar sit behind "Add more details". Next needs at
   least one title for a track in use and a place or remote on; example values never become
   searches.
6. **Your searches**: a plain list of what Kestrel will search, from the generated-source dry run
   ("Operations jobs in Columbus, posted in the last 45 days"), where it will look ("public
   listings only", about 60 companies to start, LinkedIn is never searched but a posting can be
   pasted), with Edit on each line. "Nothing is searching yet" until **Start searching**, which
   switches the generated searches on, commits, queues the first scan (the tray's Run scan now
   path) and is the only control in the wizard that turns scraping on. It then opens the real Today
   (first-search state) and starts the walkthrough.

Each step has one primary button ("Save and continue", "Save resume and continue", "Start
searching") and, where the step can wait, a quiet "Skip for now"; there is no second Save. A
primary that needs something first is disabled with a hint ("Add your first name first", "Choose
how Kestrel should think first", "Connect your key first", "Add a place or turn on remote
first"). Every save inside the wizard returns the whole step, so no indicator is ever stale; the
local model box polls itself while an action runs and reloads the step when it finishes.
`/setup` redirects to `/onboarding` until onboarding is complete, then to `/settings`.

**First-run notice.** The first time onboarding completes, and only then, Today opens with a short notice before the walkthrough (D-UI-249): "Good time to grab a drink", saying the first search is the biggest job Kestrel does and takes a while, longer on a local model, with the three things it is doing (finding openings, reading and scoring them, a closer look at the strongest). "Got it, show me around" or Esc dismisses it for good and the walkthrough starts. Restarting onboarding never shows it again. When the build will really be queued (Tier 2 runs on this computer), a fourth step, "Drafting interview stories from your best matches", and a second note clause ("and your stories appear in Interview prep when they are ready") show; with Tier 2 online the three-step version shows, because the build would need a confirmed online send and is not queued (D-STORY-700, D-STORY-701). Above the heading sits an illustration (static/js/first-run-art.js, token colors only): a person in an armchair by a window sipping coffee, with a floating status card, in an isometric view with rounded forms. It loops gently and is a still pose under either reduced-motion setting.

**Walkthrough.** After Start searching a spotlight tour runs over the real Today, never over a
second copy of it (D-UI-116). Six stops and a closing card, each a short title and two sentences,
with a dot per stop, Skip tour, Back, Next, Esc and the arrow keys: Today is the daily start;
Pipeline holds every role found; Your top matches; See why a role fits (Review opens the reasons,
tailoring uses only the operator's own lines, and the operator applies themselves); Teach Kestrel
your taste in Calibrate ("too few to tell until you rate 5"); Track what you applied to in
Applications; and "That's it". The tour is replayable from Help ("Replay the walkthrough"). The
first-run Today shown under it has no retry note and no problems from earlier runs. The old
Welcome-to-Done ten-step list is retired: the consulting-terms and Location steps are folded into
step 5, and Done is replaced by the tour. Restarting onboarding is Settings > Your data >
Restart setup (§2.6).

**`/opportunities` Pipeline** (D-UI-96)
The main working surface for decisions. Server-side pagination and filtering over several thousand
rows. Under the title sit a search field, a saved-view dropdown and a sort control; below it a row
of chips with counts: All, My shortlist, Your call (roles that need a decision, the one definition under Decisions waiting in §2.1), Scored,
New today, Saved (roles bookmarked with Save for later), Failed scoring (which opens Needs another
try), Hidden, and More filters. Sort is a Best fit | Newest toggle plus a menu (Date posted, First
seen, Oldest first, Company A to Z, Quick-screen score, Ghost posting risk); it sits on the chip row,
right-aligned.

- **More filters** slides open: fit score, pay against the floor and target, work type, posted,
  company, source, warnings, trigger type (Consulting), liveness, legitimacy and the rest of the
  earlier filter set (track, stage, verdict, score range, org, remote type, comp range, date
  posted, has-blocker, ghost score, needs-review), and "Save as a view". Saved views are backed by
  `saved_view`, with a default per track.
- **Rows** show the company monogram, title, fit pill, a shortlist tag, org · location · pay, the
  score, and how long ago the role was found ("Found 3h ago", in the brand color under six hours;
  hover shows found and posted age, from `first_seen_at` and `date_posted`). One warning icon
  with a tooltip appears only when something is wrong (ghost score, legitimacy, needs-review
  divergence, liveness, an older score as SPEC-MODULES 5.7 defines it, D-SCORE-4); a healthy row
  carries no badges. The panel and the role page's score card say the same older-score line.
- **The detail panel slides over the list** from the right (§2.4), top-aligned with the list and
  as tall as its content. It does not push or narrow the list. Switching roles slides the old
  content out and the new in. It holds the score ring, the five dimension bars (§2.1 detail), the
  pay and level boxes, why it fits, gaps with how to handle each, the model-written summary
  (labeled), and a footer of three buttons: Shortlist (Add to leads in Consulting), Not for me,
  Open full role. Each panel has its own URL (a link icon copies it) so back and deep links work;
  Close is always the rightmost control.
- **Not for me** swaps the footer in place to "Not for me because…" with four one-click reasons
  (Not my kind of role, Pay or location, Wrong level, Just not now; Consulting: Not my kind of
  work, Rate too low, Can't deliver it, Just not now). One click hides the role and records the
  reason as a label (`label.dimensions` for role fit, comp and logistics, or career direction;
  none for "just not now"); the hidden role stays recoverable under the Hidden chip. The detailed
  rating lives on the full role page and Calibrate. Pipeline is for decisions, and Kestrel learns
  from them implicitly (shortlisting a low score reads as "too low", hiding a high score for a
  fit reason as "too high").
- **Bulk actions**: a hover checkbox (or Shift or Ctrl click, or the x key) selects; a dark bar
  slides up under the list with Shortlist, Not for me, Score again, Deeper read (which says it
  needs a per-role OK because data leaves the machine) and Mark reviewed. Esc clears. Actions
  slide the rows out and show an Undo toast.
  - **Select all in a group** (issue #116, D-PIPE-116). A group header's Select all ticks the rows
    drawn (25 a group). When the group holds more, the bar adds a second step beside the count:
    "25 selected. Select all 40 in Maybe." Pressing it selects the whole group, not only the
    drawn rows, and the bar then says 40. Nothing is applied until the person presses a bar
    action; selecting changes nothing. It is a button in the bar, so the keyboard reaches it, and
    Esc clears the whole selection.
  - **The server resolves the group at action time.** A whole-group request names the group key
    and the same filters the page was drawn with (the page's effective query, track included),
    never a list of role ids, so a role that left the group since the page loaded is not touched.
    The request also carries the count the bar showed; when the group now holds a different
    number, the server changes nothing, says so, and the page refreshes, so the count in the bar
    and the number of roles changed are always the same.
  - **The cap.** One bulk action changes at most 200 roles, because its Undo link names the roles
    it changed. The cap is never applied silently: a group larger than 200 offers "Select the
    first 200 of 340 in Maybe" (the first 200 in the order the list shows), the bar and the
    toast say "200 of 340", and a request that names more than 200 roles by id is refused whole,
    never cut.
  - **Counts.** Each bar action carries the count: "Shortlist, 40 roles", "Not for me, 40 roles",
    "Mark reviewed, 40 roles". The toast names the same number and its Undo reads "Undo Not for me,
    40 roles". One Undo reverses the whole bulk action and nothing else.
  - **Per-role consent actions.** Deeper read is never applied in bulk (it sends role and profile
    text to an online model): it stays per role, with or without a group selection. Score again
    works on ticked roles; it is disabled, with the reason, while a whole group is selected.
  - **Learning.** Bulk decisions are excluded from learning (D-PIPE-116, owner 2026-11-05): a bulk
    Shortlist, Not for me or Mark reviewed still applies to every selected role, but only
    decisions made one role at a time feed calibration, few-shot examples and the reranker.
    SPEC-MODULES.md section 5.1 states the storage rule.
- **Consulting** shows two tabs under the title, Opportunities and Signals (a gliding
  underline; the list swaps with a slide). Opportunities show the type (contract posting, RFP,
  referral), day rate, engagement value, "Seen twice", "In my leads". Signals are trigger events
  grouped This week and Earlier, with type chips (Leadership change, Acquisition, Expansion,
  Funding) and Not relevant. A signal's panel shows what happened (with its source link), why it
  may need outside help, who to approach, the opening move, and the AI-written note ("Kestrel
  never contacts anyone"); its footer is Add to leads, Not relevant, Research company. Add to
  leads on a signal opens an inline form (next step, prefilled "Research the company"; due Today,
  This week or Next week) and creates a pursuit from existing fields only (status, `next_action`,
  `next_action_at`); there are no contacts, stages or amounts, and Kestrel is not a CRM.
- Fit groups in order (D-UI-198): Worth a look, Maybe, Applied, Not a fit, Being scored, Won't be
  scored unless you act, Scoring failed. All but Not a fit page together, 25 rows per group with "Show 25 more" and state kept in the URL. **Applied**
  (D-UI-51 amended, #37) holds a role with an open pursuit at `applied` or
  later (`APPLIED_OR_LATER`): it leaves Worth a look, Today's Decisions waiting and the Pipeline badge,
  and its row shows the pursuit status as a pill ("applied", "interviewing") instead of "on my
  shortlist". A merely shortlisted role stays in Worth a look. An unscored row's chip says why
  (D-UI-81, #34, issue #90, D-UI-236), one chip per reason and none of them says rejected or
  failed: **Waiting** (not queued yet or queued; "N ahead" when known; muted, dashed), **Paused**
  (its track is off, or it waits for a free slot in the background lane; action Turn track on),
  **Scoring** (a model is reading it), **No description**, **Hidden: applied** and **Taken off
  retry list**. The first three sit in **Being scored**. The last three sit in a second group,
  **Won't be scored unless you act** (it was "Not scored", which read as "not scored yet"), because
  nothing scores them until the operator acts: **Paste the description** (stores the text on the
  role, sends it back to Tier 0 and scores it through the normal pipeline) and **Open posting**
  for an empty posting, **Put it back** for a hidden-applied role, **Undo** for a retry removal.
  Hidden-applied roles are listed only in the hidden view. A role that stopped is a **Stopped** chip
  (muted, dashed, in Being scored) with Score again. A pasted description is capped at 50,000
  characters, is refused for a hidden role ("Unhide it first"), and the role page offers the same
  Paste the description for an empty posting. Chips fade when their state changes; reduced motion turns it off. Under the Being scored header a
  note counts legacy background roles and links to Sources to recheck and score current matches
  locally. When either scoring tier uses an online model, they wait for local models instead
  (D-SRC-13). The
  list refreshes every 10 seconds while a run is in flight (not while the search box has focus);
  a new role from a scan drops into its group with the fading ring. **Not a fit is its own
  section between Applied and Being scored** (D-UI-62, D-UI-198): a short line "Not a fit · 49 · Show" with the note over the
  whole filter set ("49 set aside by your rules before any model ran (location 31, title 18); 0
  scored low by the model."), and a Show button that expands its rows inside their own scroll box
  (about 300 px, "Showing 12 of 49 · Load more", paged by `/opportunities/not-fit?nf_page=`),
  each with "Keep it anyway" (moves the role to Being scored). Its panel says the AI never scored
  it, shows the rule that set it aside and the posting as posted, with Keep it anyway, Review your
  rules and Open full role. It never takes a page slot from the groups around it.
- Failed scoring also appears as the chip and the Scoring failed group; a failed role is kept
  (hard rule 4) and the group links to Needs another try.
- Empty list: "Select a role to see why it fits", with the j / k / Enter keyboard hint.

**`/opportunities/{id}` Role page** (D-UI-97)
**I applied on the Role page (D-UI-251, issue #129).** The decision panel's Application block works on a
shortlisted role and on one never shortlisted (the pursuit is made as Shortlist makes it, then the
existing Applications verb runs; nothing is sent). Fields: Applied on (today by default, quick picks
Today and Yesterday) and Follow up on (a week after the applied date by default). The server refuses
a malformed date and an applied date after today with a plain sentence and records nothing, whatever
the date input allowed. A follow-up already past (a backdated application) is kept and shown as
"Follow-up overdue", the same words on the board card. A saved application reads "Applied on May 4.
Follow up May 11" with Undo (status, dates and follow-up come back exactly; a role never shortlisted
goes back to not being on the shortlist) and Edit date (dates only, no status change; Undo still goes
back to before it was applied). The interview-question task keeps its ask-first rule for an online
model. **Resume used** (D-UI-253) lists the documents made for this role (never a cover letter),
labeled by master and date only; the one picked is stored on the application
(`pursuit.document_id`), the saved block says "Resume used: ...", and Applications lists it under
the documents used. A saved application also says "Re-posts of a role you applied to are hidden."
with the existing switch (Show new listings of this role, `POST /pursuits/{id}/reposts`, a short
confirmation on change; SPEC.md 5.6). The **Pipeline side panel** shows the same block (owner,
2026-11-03): the same form, route, Undo and Edit date, answered with the panel when the request
targets `#pl-panel`. Undo and Save dates disable each other while either request is open, and the
Undo of a fresh application cancels its still-waiting interview-question task (D-UI-252).
**Generate tailored resume** (issue #242, SPEC-MODULES 1.7): the actions offer it on any role; a
Shortlist queues the same work by itself. The role shows "Drafting a tailored resume." while it
runs, "Your tailored resume is ready." with Open when it is done, and, on an online model,
"Your tailored resume is ready to draft. Confirm what is sent first." with the button to the
ask-first dialog (list headings "Story sentences" and "From the posting"); nothing is sent until
it is confirmed. Routes: `/opportunities/{id}/role/tailored-resume/start` (GET, the dialog),
`.../generate` (POST) and `.../status` (GET), as the cover letter's are. The run summary's busy line reads "Drafting your tailored resume".
The full page for one role. Breadcrumb, Previous and Next beside it ("3 of 11", the content
slides), the title with no fit pill beside it, a facts row (company, location, pay, type, posted,
live), and an "Open original posting" primary button that opens the posting in the system browser.
Tabs, each with its own URL and a gliding underline: **Evaluation**, **Posting** (the text as
posted, "Also posted on" the dedup-group members with source links), **Organization** (public
company facts, blank when unknown and never model-guessed, hard rule 7; the company page link),
**Documents** (count), and **History** (found, quick screen, scored with model and prompt version,
shortlisted, the operator's rating).

**Posting text formatting (issue #210, D-UI-720 to D-UI-723).** The stored description is
Markdown converted from the boards' HTML, and it is hostile input. It is parsed by one shared
renderer (`kestrel/web/posting_format.py`) into Kestrel's own node types and printed by one macro
(`partials/posting_macros.html`) with autoescaping; no posting text is ever marked safe. The
allowlist: headings (`#` to `######`, at three sizes), paragraphs and line breaks, `**bold**`,
`*italic*` and `***both***` (paired, non-empty, not touching a space inside), bullet lists (`*`,
`-`, `+`, a bullet sign, one indented level) and numbered lists (the posting's own numbers are
kept as text). A link or image is shown as its words and its address in brackets, as plain text,
never a link. Known HTML tags a source stored are dropped (line-ending tags become line breaks),
entities are read once, and nothing else is converted: unpaired or escaped marks, tables, quotes
and code stay literal. Nothing from the posting reaches an attribute. The work is bounded (every
pattern has a fixed span, a line over 10,000 characters is plain text, and past 4,000 nodes the
rest is one plain run), and the stored description is never changed, because scoring reads it.
The same renderer is used for the Posting tab, the quick round's full text and the calibration
card's full posting; the quick round excerpt, the calibration excerpt and the Not a fit panel
excerpt use its plain-text form (words only, no marks). The Tailor view's posting column keeps
its own line rows, because each row is matched to a requirement, and already removes the marks.

The Evaluation tab never shows less than the side panel does:

- **Score card**: the ring (colored by fit), the one fit word, the five dimension bars, and a
  model-written, labeled explanation of why it is a strong (or weak) match that names its
  evidence. The dimensions are role fit, domain match, company context, comp and logistics, and
  **career direction** (the label for the `trajectory` dimension, D-UI-98; the key is unchanged);
  Consulting shows engagement fit, buyer access, economics, delivery feasibility and strategic
  value.
- **Pay**: a band showing the floor and target, the similar-roles bracket with its count, and the
  role's marker, with "Above your target" and the similar-roles sentence. Fewer than five similar
  roles shows "Too few (n)" and no bracket (hard rule 6); an estimate is labeled. **Level**: a
  ladder (below, your level, above) with the role and the operator marked, plus reports to and
  team size where known. **Lead with** (`e_angle.lead_with`).
- **Match wheel**: one ring segment per thing the posting asks for, colored Met, Partly met, Not
  met, with "3 of 6" at the center; segments and legend chips are clickable to focus the
  matching rows below and dim the rest, and a click elsewhere clears it. Beside it, **In your
  favor** (green) and **Gaps** (amber), each gap with how to handle it (`b_fit.gaps`) and a plain
  link "I've done this" (D-UI-290). Only a `strong` match is Met. A match the profile neither
  shows nor rules out (`strength` `unverified`, PROMPTS.md P2) is Partly met and listed under
  Gaps with "Your profile does not show this yet, so Kestrel can't tell"; it never counts in
  the role's favor and never reaches Evidence (hard rule 4, O20).
- **Basis and corrections on each row** (D-UI-290). A Met or Partly met row that has model
  evidence but no matching stored resume bullet or story carries one small "Inferred" tag (the
  matcher compares normalized text against every story and every active resume bullet on the
  track, not only canonical stories; an `unverified` row is never Inferred, it keeps "Your profile
  does not show this yet"); clicking it shows Kestrel's reasoning. Rows that rest on the operator's own words
  carry no tag. A Met row has a pencil at its right edge, always visible and muted until hover or
  focus, with the tooltip "Correct this" and the accessible name "Correct: <requirement>". It opens
  in the row: It's overstated, Not true of me, They mean something else. A Partly met or Not met
  row has "I've done this": I have all of it, Some of it, None of it (It's a fair gap on a Not met
  row), They mean something else; all of it and some of it ask for a story (pick one, or write one
  in the Add a story sheet), with "Kestrel can only credit what you've written down." Unverified
  rows answer in one click instead: I've done this (asks for a story), Some of it, Not yet. One line under
  the choices states the effect before Save ("Moves to Not met on this role. The score changes only
  when you score again."). Not true of me offers the fix that matches the source: Fix the story for
  a story Kestrel drafted that the operator never edited, Open the story for one they wrote, Open
  the line in Documents for a resume bullet, nothing for an inferred row. A saved row moves to its
  new list, is tinted, shows "You: <state>" with Kestrel's state struck through, and has Undo (also
  in the toast). A correction made on another role that applies here shows the same way, marked "From your
  corrections", with the pencil leading to Profile › Corrections instead of Undo. Your view then
  shows how many corrections apply, "Score again with my changes" and "See all in Profile"; the score never changes until the operator scores again, and an online model goes
  through the confirm dialog (D-SEC-7). After a story is added or a correction saved, Kestrel
  offers to rescore the other roles that ask for something similar, listing them first. A
  correction never archives or rejects a role (hard rule 4).
- **Evidence**: collapsed by default, its header counting the sources ("Evidence · 4 from your
  resume and stories · 2 inferred"). Open, one line per Met or Partly met item that has model
  evidence (unverified rows never reach Evidence, as above): the requirement,
  the operator's matching line quoted exactly with its source link, or Kestrel's reasoning marked
  Inferred. Read only; corrections happen on the row. "+ Add a story for something else they ask
  for" sits at the foot of the Gaps card.
- **What the role is**: the model-written summary, labeled as AI-written, with tags and a "Read
  the full posting" link to the Posting tab.
- **Your view** (bottom): "Kestrel says 4.6, strong fit. Agree?" with Yes or Adjust. Adjust opens
  the Calibrate-style 1 to 5 picker ("Good match?"), optional nudges per dimension and an
  optional note, and saves a label (`label.source` `manual`). A compact company card sits
  beside it. This replaces the old always-visible override control; the primary label-capture
  surfaces are now Calibrate and this card.
- **Add a story** sheet (from "I've done this" or the foot of Gaps): it flies up from the bottom without
  leaving the page, with a one-line reason, the "For" chip, and three labeled boxes (What was the
  situation? What did you do? What changed?) because the story model stores situation, action and
  result separately. Copy: "Kestrel only knows what you write down." Buttons: Save, and Save and
  re-score this role, which queues a single-role re-score task (a resumable task row) using the
  new story. Kestrel does not rewrite the operator's words.

**Your decision** (right column): Shortlist (a toggle; a second click removes it, with Undo, and
drafts stay in Documents) and Not for me (the four reasons of Pipeline, inline, then "Next
role"). **Prepare**: Tailor resume, Cover letter (Consulting: Capability statement and
Engagement outline, §1.6 of `SPEC-MODULES.md`, and Discovery call prep), and Prep pack. These are
greyed until the role is shortlisted, with a tooltip and "Why?" that opens an in-app help card:
Kestrel runs the AI for these only on shortlisted roles, to keep AI use low (minutes of computer
time and slowdown on a local model; cost and data sent on an online one). **Research**: Company
and Contacts, always on; each queues a research task and fills the Organization tab. That tab
shows each task's progress and Cancel, keeps earlier results visible, and resumes unfinished
work after a restart (D-UI-162). **More**:
Deeper read (asks first, naming what is sent and the cost), Archive, Copy link. A Documents mini
card sits under the decision.

The **Documents** tab lists the resume and cover letter (Consulting: capability statement,
engagement outline). A row opens a paper-style preview that slides up (the resume is the
operator's own bullets; the cover letter marks each claim and shows its source on hover), with
Edit and Download PDF. Download uses the computer's Save dialog (D-UI-12). The engagement
outline is "an outline for a conversation, not a priced proposal". Nothing here is ever sent.

A role a Tier 0 rule set aside says why in one sentence, on the decision panel and the
Evaluation tab: the rule, the concrete detail computed from the role and the current profile, and
a link to where that rule is changed ("Set aside by your level rule: the title reads as Director,
and your lowest level is Vice President. Change it in Profile > Employment."). Destinations:
pay, excluded titles and level go to Profile > Employment; sponsorship to Profile > About you;
location to Profile > Location; the consulting rate, engagement length and sector to Profile >
Consulting; posting and event age to Settings > Which roles you see; the built-in clearance rule,
and any rule id Kestrel does not know, to Settings > Which roles you see (D-UI-73). A role set
aside only by the near-floor margin reads "Just under your pay floor" (§2.1 `/profile`). The Score
again dialog says the same for each selected role so set aside, and offers **Score this role
anyway**: Tier 0 is skipped for that role only, Tier 1 then Tier 2 run on the picked model as an
operator request (never held by the track switch), and when Tier 1 runs it the choice is stored
(`tier0_override.<id>` setting row, written in Tier 1's own commit, so a task that dies stores
nothing) so a later Tier 0 pass keeps the role, and the role says "You asked to score this despite
your rule on seniority". The operator's rules never change. Unticked, the submit is refused with
the same sentence and link (D-UI-74).

**`/calibrate` Calibrate** (D-UI-99; the active learning queue). Two tabs, **Quick** (the default) and
**Detailed** (issue 171, D-UI-272). Quick explains the round, has the "Start sorting" button, the
progress meter toward the next unlock (the same words as the Today strip), a note pointing to
Detailed, and the offer settings. The round (`/calibrate/quick`) is one card at a time: Left Not for
me, Right Yes, Up Top pick, Down Not sure, or drag the card; Ctrl or Cmd+Z undoes the last saved
answer; Finish early keeps what is saved; the done screen counts the answers and shows the unlocks
and "Keep going: 10 more". Detailed is the page described next, unchanged, and its history labels
Quick answers "Quick".
Ten highest-information unlabeled items, one at a time, keyboard-driven. The page asks "Good
match?" and the operator answers first: five text-only choices of equal width, **Poor, Weak,
Maybe, Good, Great** (keys 1 to 5, scores 1 to 5). **Kestrel's score is hidden until the operator
answers** (the picker starts empty, to limit anchoring); then it is revealed as "You said X.
Kestrel said Y." with Close or Different. The posting is on the left (More details shows the full
text as the employer wrote it, scrolling inside, and Open original posting), Kestrel's reading
on the right after the answer. After rating, "Tell Kestrel why" is optional and opens reason
chips and score nudges per dimension; Save reads "Save" (or "Save with reasons"). Skip is
available and has Undo. A rating stores a `label` (`source` `manual` or `active_learning`; `score`
1 to 5, `rationale`, optional `dimensions`); its verdict is derived from the score with the
operator's cutoffs (§2.6). The queue shows why a role was chosen when Kestrel is unsure (near
the Strong match cutoff, model and weighted scores disagree, unlike anything rated, recent).
Three short strips: This session; Scoring tune-up (progress toward 30 ratings, §5.2 of
`SPEC-MODULES.md`); and what Kestrel has learned about the operator's taste (progress toward 200;
after that, "In use (gets 7 of 10 right vs usual 6)" or "Learned, not in use yet; Kestrel retries
every 50 ratings"). At 30 ratings the weight suggestion appears here too, with "Use the new
weights" and "Keep current", never applied silently. Learning history (one line per rated role:
when, role, you said, Kestrel, Close, Different or Changed; 8 per page; header "You and Kestrel
were close on 78 of 212", with the count shown as n only when under 5) has a Change link that
loads the role into the main rating card in place (the page scrolls only if the card is out of
view, and returns afterward only if it moved). The end of the queue shows a summary and "Keep
going" while Kestrel is still unsure about roles, and "Kestrel is not unsure about anything right
now. It finds more after the next run." when it is not. A "How it works" button opens a flyover
with a link to the full Help article. Both tracks (the Consulting dimensions apply).

**`/profile` Profile** (D-UI-21, D-UI-119; `/documents` opens its Documents tab)
Who the operator is, what they want, and the documents that say it, as tabs in this order: About
you, Documents, Employment, Consulting (only while that track is on), Location, Stories, Corrections. **Stories**
is the same story bank as `/stories` and the Story bank tab of Interview prep, shown in both
places. **Corrections** (D-UI-291): every requirement correction about the operator, wherever it
was made, under "Where you changed what Kestrel concluded about you. Each one counts for every
role." Each item shows the requirement, Kestrel's state struck through, the operator's state, why
Kestrel thought so (with Fix the story or Add a story where it applies), the note, and "Added from
<role> · date · Counts on N roles"; the role link opens the role even when archived. "Kestrel
agrees now" marks one a later rescore agrees with. The pencil opens What's true now? (Met, Partly
met, Not met), the note, one effect line and Remove correction; Save and Remove have Undo, and Save
offers to rescore the roles that use it. A search box covers requirement, reason, note and role.
Notes about one posting (They mean something else) stay on that role. Fix the story opens the
story in the story editor; Kestrel changes nothing itself, and saving marks the story
`operator_edited`. **Documents**:
per track and doc kind, section and slot tree, inline variant editing, tag editor, add and
remove variants and slots, add and remove roles and bullets in the operator's own words (slot and
variant keys are tooltips, never visible text; D-UI-29), a Look card, the default for every render of the document (layout, font from the fixed
list, header alignment and accent color from presets or a custom color picker, D-DOC-1; Tailor
resume can override layout, font size and margins per application; the accent
is a document color, so it is a literal color value and not a UI token), a live preview that is
one true-size page scaled with a transform and never re-flowed (so it matches the Enlarge view line
for line, D-UI-126), test render, "Assess this resume" (P13, advisory and displayed
only; D-DOC-2), and the import flow with its reviewable proposal and verbatim flagging. **About you**, **Employment**, **Consulting**
and **Location** edit the matching blocks of `profile.yml` (the personal block and the lists,
`employment_terms`, `consulting_terms`, `geo_rules`), which the Tier 0 rules and the Tier 2
context read. The Employment and Consulting tabs, and the track picker on About you and Location, are the
track switch: they write the same remembered tab (localStorage and the `kestrel-track` cookie)
as the nav switch, and the page always names its track, so the nav and the page never disagree
(D-UI-66). Saves are per tab and per track, atomic, with the previous file kept as
`profile.yml.bak` and the result confirmed through the real loader. The operator never edits
`profile.yml` by hand; the file stays the storage format so backup and restore are unchanged.
Under the Employment tab, **Other ways your titles are searched** lists the near-title variants
the generated searches also ask for (D-TTL-2, D-TTL-4: up to 3 per target title, 9 in all, abbreviation and expansion swaps ranked first and filled
round-robin across titles, at most half again
the searches without them and never past the generated-search cap; each chip names its source title, and a note
names target titles with no searched variant), states that each variant is searched on every board, and lets each one be
removed or searched again (`GET /profile/title-variants`, `POST /title-variants/remove|restore`;
removals are the `sources.title_variants_removed` setting row).
Above it, **Suggested titles** (P15, D-TTL-3, #31; also under the Employment step of onboarding)
is an expandable list of titles the model proposes from the resume, each with a one-line reason
and the operator's own bullets it rests on. **Accept** adds the title to the target titles through
the same profile edit as the form (the generated searches and the Tier 0 re-check follow);
**Dismiss** keeps it from ever being suggested again; **Suggest again** queues a pass. Nothing is
added without an Accept (`GET /profile/title-suggestions`, `POST /title-suggestions/{id}/accept|
dismiss|refresh`). With no active resume the card shows "Import a resume first." and ignores any
leftover rows (D-UI-250, issue #118). Deleting a resume removes its waiting suggestions; a
dismissed or accepted title stays as a bare title (evidence and reason blanked) so it is never
suggested again; rows from before the resume link existed are cleaned the same way when their
stored evidence quotes a bullet of the deleted resume that no remaining active resume also has
(D-UI-254), and all of them once no active resume remains.

**Names, photo and pay margin (D-UI-117, D-RULES-2).** About you has a required first name and a
last name in place of one full-name field; Kestrel greets by the first name and the resume header
uses both (`SPEC.md` §4.1). The photo uploader (Add, Change, Remove) feeds the avatar; the photo
stays on this computer and never reaches a resume.
Confidential mode and its "Shown as" label are set on this tab. The Employment tab has the pay
floor and target drawn as a band, a work-mode choice, a level list that suits any job seeker (not
tied to one field), and **Keep near-floor roles**: a margin chosen from Exact, 2, 5, 10 and 15
percent (default 5; the same stops in onboarding). With a margin set, a role whose posted pay tops out below the floor but within the
margin is kept and labeled "Just under your pay floor" on cards, in the pay box and on the role
page. With it off the floor is exact. A role with no posted pay is always kept. The Consulting tab
has the same control for the day-rate floor. This is the only place the margin lives; Settings
links here. Currency follows Region (§2.6) until more countries exist. Switching tabs with
unsaved changes is blocked with a nudge, not a modal; a save toast offers Undo (it restores the
`.bak`). Documents autosave each edit (each variant is its own row), so that tab has no save bar.

**`/renders/{id}` Tailor resume** (D-UI-120; the render review)
The operator's own lines, picked per role. A header with the fit ring, role, organization and
facts, "From your <master name>", **Use for this application** (attaches the render to the
pursuit; a second click detaches it) and **Download PDF** (Save dialog). A proof strip states:
"Every line is your own text, word for word. Kestrel picked which of your wordings fits this
role. It did not write or change any of them." with the model (behind Show details), the time and
Pick again (which keeps the operator's swaps). Left: one card per slot (summary, each bullet,
skills groups) showing the picked wording with a badge (Picked, Your choice, Left out, Needs
your pick) and the model's reason; "Other wordings" lists the operator's own alternatives as
radio rows, an optional slot has "Leave this line out", and a swap is instant, flashes the line in
the preview, writes a `selection_override` and offers Undo. There is no free editing of the
person's lines here (edits happen in Profile > Documents), no "AI suggestion" summary, no keyword
chip that adds text. The one exception is a suggested line drafted from a story, below, which is
not on the resume until the person uses it. Center:
the live preview (one true-size page, scaled; zoom and Enlarge), a page-count guard ("Fits on 1
page" or "2 pages, your limit is 1" with every optional shown slot to leave out, in catalog
order), and a "What Kestrel chose" tab listing each choice as AI, You or Out with reasons. A
**Look** control offers per-application overrides of layout, font size and margins, with a note and
"Make this my default"; the document's own Look (layout, font, alignment, accent) is set in Profile >
Documents and is the default for every render of that document. Right: "What they ask for" (covered, partly, not in your documents; hovering
highlights the line in the preview and the slot card), "Words from the posting" (green when the
operator's text already holds them; Kestrel never adds a word), and Privacy (hide the current
employer; no company names in file details). **View posting** opens a slide-over of the posting
with requirement highlights linked to resume lines. A hallucinated pick (hard rule 2) is never
defaulted away: a red strip says one pick failed a check, the slot turns red as "Needs your
pick", the explanation says the model named a wording the operator never wrote and nothing was
invented, and the default shows until the operator chooses. While any slot is "Needs your pick",
**Download PDF** and **Use for this application** open a confirm: "1 line still needs your pick.
Kestrel used your first wording there. Download anyway?" (N lines when more), with **Choose now**
(the default) and **Download anyway**. The choice is recorded on the render, so a document with
an unresolved pick never leaves silently; the wording used is still the operator's own text (hard
rule 2). Consulting renders the capability statement with its own sections.
**Suggested lines from your stories** (issue #242, SPEC-MODULES 1.7, D-DOC-961 to D-DOC-967): a
panel under the preview lists each pending draft: 'Drafted from your story "<title>"', the sentences
it came from, the suggested line (with the story check's suggestion mark on any sentence the
person's own text does not support), "Not on your resume until you use it.", and **Use this
line**, **Edit** (an inline text box, then save) and **Not this**. Use adds the line ("Added to
your resume lines.") and the preview and PDF update; Not this removes the draft ("Kestrel won't
suggest this line again."). A pending draft is never in the preview, the PDF, the What Kestrel
chose tab or any export, and the proof strip stays true: every line on the resume is the person's
own. With no draft left the panel says "No story adds a new line for this role."

**`/pursuits` Applications (Leads in consulting mode)** (D-UI-100)
The route keeps its name; the page and the nav label read Applications in employment mode and
Leads in consulting mode (D-UI-46). The page has no lede line: the promise that Kestrel never
applies or contacts anyone lives in Help and About, and in the product's behavior.
Four columns per track over the fine statuses, with a **Closed** group folded inside the last
column. Employment: To apply (shortlisted, preparing), Applied (applied, screening), Interviewing
(interviewing, final), Offer (offer, accepted), and Closed (rejected, withdrawn, ghosted).
Consulting: To contact (shortlisted, researching), In conversation (outreach_sent, conversation),
Proposal (scoping, proposal_sent, negotiating), Won (won), and Closed (lost, no_response). The
four columns are fixed: custom columns are not offered, because they would make analytics
incomparable. Each card shows a lettered monogram badge, the fit, a "High priority" tag
(`pursuit.priority`), an amber "N days quiet" (it sorts first in its column), a Next step line, a
Stage label that opens a menu of the fine statuses (the keyboard alternative to dragging), one
next-step button and a menu. Every change, by menu, button or drag (a drop sets the column's first
status), writes a `status_event` and shows a toast with Undo. A card has no location or pay line
(they are in the panel).
Buttons record what the operator did and move the card: To apply has Tailor resume (a link) and
I applied (which resume was sent, an applied date defaulting to today behind a disclosure arrow,
a follow-up date defaulting to 7 days out; it sets `applied_at`, the "Follow up" next action and
`document_id`); Applied has Heard back, No reply (follow up again, +7 days) and Interview scheduled
(date and time become the next action; a named step such as Portfolio review is deferred, see
the private decision log); Interviewing has Offer received, Rejected and Withdrew ("What happened?": Offer, Not
selected, I withdrew); Offer and Closed have outcome capture (result, furthest stage, reason, days
to first reply) on the existing outcome fields. Consulting uses the equivalent verbs (Reached
out, They replied, Proposal sent, and "What happened?": Won, Lost, No reply). A follow-up is
only ever **drafted** (text the operator copies), never sent: the verb is "Draft follow-up",
never "Send" (hard rule 1). A due follow-up opens a draft dialog using P17 (`follow_up/v1`).
The operator sees the exact pursuit facts, confirms any online model send with the existing
Tier 3 disclosure, then queues a restart-safe `follow_up` task. Progress and the saved draft
appear in place; the operator edits and copies the text. Drafting leaves the reminder and stage
unchanged. "Add a role I found elsewhere" is a sheet that takes a link (fetched
once, politely, robots.txt respected; a failure is reported and pasted text is kept) and/or
pasted text, ingests it through the manual path so it is scored through the normal queue, and
puts the card in the first column at once with the arrival glow and a New tag. A Board and Table
toggle, a search field, column chips and More filters sit above the board; the Table view lists
every pursuit. Its Role, Stage, Due, Date applied and Fit headers are buttons that sort (D-APP-1):
a first press sorts the most useful end first, a second reverses, a third returns to the default
order; Stage sorts in pipeline order, and rows with no value (no due step, not yet applied, not
scored) stay last in both directions. Date applied shows in the person's Region date format and its
column hides when the table is too narrow to show it without overlap. The Board or Table choice
and the sort are remembered together and restored on a revisit (an explicit `?view=` wins), each
in a cookie the server reads so the first paint is already in order; filters are not. The sort runs
on the server over every row before the table is paged (D-UI-280), so page 2 continues page 1's
order, and the rows glide to their new places (none under reduced motion). "Import past applications" links to Settings > Your data (§2.6) and appears in
the empty state. Interview debrief capture stays on the role page.
An "Export work search log" button (employment track) opens a sheet with a date range and the count
the file will hold; "Save CSV" downloads it locally (SPEC-MODULES §5 Work search log, D-EXPORT-1).

*The right rail* has two cards. **Upcoming interviews** (calls, in Consulting) with Prepare,
which opens Interview prep for that role. **Follow-ups** is a checklist of what is due now
(overdue, today, tomorrow) with "N more later this week" to expand; each item can be ticked (with
Undo) and "+ Add a reminder" sets the pursuit's `next_action` and `next_action_at`. There is no
separate tasks feature: the per-pursuit next action and its date are the reminders. At narrow
widths the rail moves below the board and the board scrolls sideways inside its own area.

*The panel.* Clicking a card opens the same slide-over panel as Pipeline (§2.4) at every width: it
slides over the board, never pushes it, closes on an outside click, and holds the stage, the next
step, the record buttons with their inline forms, documents, notes, a history timeline, Remove
(with Undo) and Open full role. Every saved application opens, however old, and an action in its
panel keeps it open (D-UI-39786).

*Limits for a long list (#30).* An "Updated" control hides cards whose last activity (falling back
to the applied date) is older than 7, 14, 30 or 90 days; All time is the default and a card with
no date is never hidden. The Closed group is collapsed by default behind "Closed (N)" with its
count (a search or stage chip that is looking for closed cards opens it), and opens and closes
with a fold animation. A
"Per column" control (5, 10, 25, 50 or All) shows the first N cards of each column with a
"Show all N" button. The choices live in the URL (`range`, `cap`, `open=closed`) and the last
range and cap chosen are saved in the `ui.board_range` and `ui.board_cap` setting rows, so the
next visit starts there; the URL wins. A card waiting on a reply that has been quiet for more than
`pursuits.ghosting_days` (21) shows "No reply in N days." with a Mark as ghosted (consulting: no
response) button. It is the ordinary stage move through `move_to_status`, only on the user's click;
there is no new status and no archive flag. Nothing in these attributes carries the employer's name
in confidential mode.

**`/orgs/{id}` Company page** (D-UI-123; the Organization page)
One page per company, reached from a role, the command palette or Pipeline. A header with the
name, industry, size band, headquarters and website (public data only; a blank when unknown,
never model-guessed, hard rule 7), and a **Hide this company** button. Below,
in order:

- **Your open roles from this company**: each with its fit, place and stage, and a liveness
  chip: "Kestrel checked the company's careers page today and this role is still listed" or
  "Possibly stale: posted N days ago, still listed" (listed that long often means filled or
  forgotten; Kestrel cannot tell which). Your applications here show their outcomes, with "Reply
  rate: Too few to tell (n). A rate needs at least 5 applications." under five (hard rule 6).
- **The summary** (P16, §2.1 of `SPEC-MODULES.md`): a short model-written account of what the
  company does, who it serves, where it is heading and how it hires, labeled "Written by the AI
  on this computer" (or the online model's name when that is what ran) and "can be wrong, so
  check the sources". Each sentence ends in small numbered **source markers** that open the fact
  it rests on. A **Refresh** control queues a new pass. With fewer than two public sources it
  shows "Not enough public information to write a summary yet. Kestrel found N sources." and
  makes no model call.
- **What Kestrel knows**: public facts, each with its source and the date Kestrel last saw it
  ("About 2,400 people work here · Annual report, page 12 · Mar 5"), grouped as facts and
  recent signals (a new hub, a careers page that grew, a filing). Facts are rechecked about once
  a week. Sources are the company's own website, careers page and news page, and public filings
  such as SEC EDGAR. Kestrel follows each site's robots.txt, identifies itself politely, waits
  between requests and never signs in anywhere.
- **Pay here**: built only from postings that list pay, "Based on N similar roles that list
  their pay. These are the company's posted ranges, not what people were offered." with the
  middle half and the full spread. Under five similar roles it shows "Kestrel has seen pay on
  only N similar roles here. It needs at least 5 before it shows a range." and no range.
- **People you know here**: only from the operator's own imported connections file (§2.6, Your
  data): people who work here now, and people who used to work here according to an earlier
  import. Each shows when it was imported. The section carries this exact line (hard rule 7
  exception, D-UI-131): "Because you imported these connections from LinkedIn, their details may not be public. Kestrel keeps them on this computer only and never shares them." With no import it says "Import your LinkedIn
  connections to see people you know at this company" and links to the import. Nobody is
  contacted.
- **Publicly listed business contacts**: names, titles and business contact details the company
  made public (for example a team page), each with the page it came from and the date seen. A
  note "Kestrel never sends anything. A draft is text you copy and send yourself" sits beside the
  draft-a-note action. The operator writes and sends it from their own email (hard rule 1).
- A help column with cards for public pages and filings only, how to tell what to trust, the
  summary, why some facts are missing, Hide and contacts.

**Hide this company** keeps its roles out of Pipeline and Today without deleting what Kestrel
found, with Undo and a "Show this company here" control; the company also appears in the Pipeline
Hidden chip and in the **Hidden companies** list under Settings > Which roles you see (§2.6, one
Unhide per company). There is no Follow button: watching a company's pages on a schedule is
deferred (it would need a periodic public-page check under hard rule 7; the private decision log, Deferred).
The earlier research (P5), signals accumulated on the organization, and the
drafted outreach of `SPEC-MODULES.md` §2 remain available from this page; the role page's Company
and Contacts actions queue them.

**`/stories` Story bank**
Canonical stories with theme coverage and gap analysis. Consolidation proposals awaiting review.
Usage counts. Editor. It opens the **Story bank** tab of Interview prep, and the same bank is the
Stories tab of Profile; there is one bank, shown in both places.

**`/prep/{opportunity_id}` Interview prep** (D-UI-121; the prep pack) and
**`/mock/{opportunity_id}` Mock interview**
The nav entry is Interview prep. A header with the breadcrumb (Applications, Interview prep), the
title ("Discovery call prep" in Consulting), a role picker over roles with an interview booked,
the interview date with a countdown and, when set, the step name (from the pursuit's next
action). On the tabs row, right-aligned: How it works, and Download PDF, which first opens a
preview modal of the prep pack (paper colors fixed white and ink by design) and then the Save
dialog. Tabs: **Prep pack**, **Practice**, **Story bank**.

- *Prep pack*: a readiness ring ("4 of 6 questions have a story", counted as questions with a
  mapped story) with tiles (questions needing a story, questions to ask, days left). "What they
  will likely ask": each question shows where it comes from (a requirement or a gap), its mapped
  story chip (opens the story in the operator's own words), Swap story, and Practice; a question
  with no story says "No story yet" and offers "I have a story for this", which opens the same
  story sheet as the role page and updates the ring on save. Gaps and how to handle them (the
  same items as the role page). Right column: the role in one line; Questions to ask them (each
  can be ticked to include in the PDF, and the operator can add their own); Who you may meet (a
  public listing only, unknown panelists shown dashed); Your notes (saved as the operator
  types, with an indicator).
- *Practice* (the mock interview, §3.3 of `SPEC-MODULES.md`): the mode picker (Behavioral,
  Leadership, Executive panel; Consulting: Discovery call), a line saying where it runs (this
  computer by default), and "Use an online model instead", which opens a consent dialog that
  lists exactly what would be sent, the cost and the provider; nothing is sent until the
  operator confirms, and they can switch back. Questions appear one at a time; the answer is typed
  (voice is not part of the spec); feedback shows rubric bars (structure, specific numbers,
  answered the question, length) and flags any claim that is not in the operator's own proof
  points, with "Add it as a story" and "Got it". A typed answer is stored before the model is asked
  and stays in the box, with the reason, until its feedback arrives (D-UI-39961); a session ended
  before that keeps the text in its review. Text belongs to the question it was typed for: Skip
  keeps it with the skipped question, unscored and uncounted, and empties the box (D-UI-39964).
  Skip waits while an answer is being judged. The practice history chart says "Not enough
  sessions yet to show a trend" under five sessions.
- *Story bank*: eight theme tiles (strong, one story, no story yet), a merge proposal card
  (Review and merge opens the story in the sheet; Keep separate offers Undo for ten minutes,
  restoring the exact proposal and its links while leaving later changes alone), and story cards whose edit
  opens the sheet prefilled with the operator's words (saving keeps them unchanged). A draft the
  model wrote can carry small inline marks in that sheet (issue #93, D-UI-232): under a field,
  a stock phrase the plain-writing check found or a number no sketch or proof point
  states ("Check ...: not in your sketches or proof points"); under the fields, questions for the
  person. The note "Kestrel will not rewrite your story" stays beside them. Marks show on drafts
  only, never on the person's own words, and clear when they save. Marks are on stories only: the
  other generated-prose surfaces record their flags (cover, mock critique, negotiation,
  analytics, questions, company summary, follow-up) and showing them is a follow-up.
  Debrief capture stays on the role page. An empty state offers Build prep pack with a
  local-time estimate.

**`/offers` Offers** (D-UI-122; Negotiation)
A header ("Engagement offers" in Consulting) with "N open", a single one-line lede (Kestrel lays
out the trade-offs, never advises, never sends; stated once), and Record an offer. Tabs:
**Compare**, **Negotiate**, **History**.

- *Compare*: a card per offer with the first-year total (stacked bar of base, bonus, signing and
  equity per year) and a deadline pill (amber at seven days or fewer), the Role page pay band
  (floor, target, similar-roles bracket, marker at base), the posted-range check, a benchmark line
  from the comp corpus ("Not enough data yet" under five observations, with the bracket hidden,
  `SPEC-MODULES.md` §4.2), and a facts grid (level, reports to, where, time off, start, equity).
  The card menu has Edit details, Draft a reply, I accepted, I declined, It expired (each with
  Undo; they close the pursuit with that outcome) and Reopen. With two or more open offers a
  comparison matrix follows the rows of §4.4 (first-year total, four-year value, level and scope,
  reporting line, location and travel, company risk from research, fit), each with a live weight
  (Ignore to Most). Money rows show bars with the best highlighted; judgment rows are the
  operator's own star ratings beside the source fact. The matrix states how each money row is
  computed (first-year total is base, target bonus, signing and one fourth of the equity
  estimate; four-year value assumes no raises). The result reads "Ahead on ..." with "This
  reflects your weights and ratings, not advice." There is no winner badge.
- *Negotiate*: pick an offer, set the **walk-away** first (required; the draft panel stays
  locked until it is set, and the operator, never the model, picks it), enter the ask (refused if
  below the walk-away), pick a situation (§4.3 scripts; Consulting adds rate versus scope, payment
  terms, renewal, exclusivity). The draft is written on the operator's computer, proof-point
  phrases are highlighted with their source, and the operator can Draft again, edit inline, and
  **Copy draft** ("Paste it into your own email. Kestrel never sends it.").
- *Negotiate, before an offer arrives*: a preparation page, not a copy of Compare. It shows the
  floor and target from Profile, what to ask for beyond pay, and a card for each situation
  Kestrel can draft. Only "Deflecting the first-number question" can be drafted now; the rest say
  "Record an offer to draft this". No market chart. Nothing is sent.
- *History*: past offers, with "Too few to show a pattern" under five.
- *Before an offer arrives* (the empty state of Compare only): "What roles like yours pay" (ranges against the
  floor and target, sample sizes in words, Too few under five) and a "Before an offer arrives"
  preparation list. The Record an offer sheet groups fields (offer, pay, dates and terms;
  Consulting: engagement, money, terms) and says "Leave unknown amounts blank. Zero means zero."
  once. A number it cannot read is refused: the sheet stays open with everything typed and names
  the field. Currency follows Region.

**`/sources`** (D-UI-102)
CRUD, health, last run, counts, errors, run-now, cadence. JobSpy parameter-conflict validation
before save. Slug validation for ATS sources (a Lever 404 is caught here, not silently later).
The page is rows, not a table, grouped by what a source holds, in collapsible groups of uniform
rows: Job board searches; Company career pages (the hiring platform is shown per company, so one
"Greenhouse" row never hides which companies it covers); Feeds; and, in Consulting, Public bids
(SAM.gov) and Company signals (SEC filings, company news). Paused sources sit together in one
collapsed Paused group. Each row has an on or off switch, a health pill, the last check, open
and new counts, a ten-check sparkline and, when not healthy, one plain reason line. An **origin
tag** says where the source came from: shipped, built from your profile (rebuilt on every save,
with title variants), found by Kestrel (discovered company boards from search-result links,
daily, at most 40 per track, a turned-off one is never re-added), or added by you; an origin
filter and a "Where sources come from" card explain it. The toolbar row (not the scene) holds
Check all now and Add a source; three health tiles (Healthy, Slowed down, Needs you) count only
sources that are on and filter the list when clicked. A rate limit (HTTP 429) is "Slowed down"
in amber, "Site asked us to slow down. Retrying later.", never red and never a failed run
(D-SRC-5 note); the raw status is behind Show details. Switching a source off slides the switch,
folds the row out and lets it arrive in the Paused group with a glow (and back, with Undo); it
is paused, never deleted, and persists safely to config (no half-written file). A row opens an
overlay drawer (health history, settings, cadence, the robots.txt note, Show details, Check now,
Edit, Remove with Undo). **Add a source** is a sheet with a tile per type and the steps for each:
a job-board search (Indeed's one-filter rule is a radio group with a plain message), a company
career page link (checked before Add is enabled, with hiring-system detection), a company by name,
a feed, a public bid search. LinkedIn is not in the picker; it is explained under "Good to know"
(§5.1 of `SPEC.md`, D-SRC-5). **Suggested companies** (from the operator's shortlist and
applications) offer Add and Dismiss with Undo. Building the list reads local data only. Whether a
company can be added is decided in the background (D-SRC-19): a queued `suggestion_check` task per
company reads the board from the pursued role's link or its duplicate copies first (no request),
and only then runs the name lookup (the plain name, then each name inside parentheses) with public
lookups only: the shared rate-limited client, the descriptive User-Agent, robots.txt, the
existing per-company request ceiling and at most three companies a pass. A definite answer is
remembered for 30 days; a lookup that got no answer (network down, timeout, 429, 5xx) is never
remembered as "not found". Each row updates by itself: Checking, Found on a platform (Add), No
board Kestrel can read (Add by hand, Check again), or Could not check (Try again). Nothing is
added until Add is pressed. A company is treated as covered when a source matches it after
parentheses and legal suffixes (Inc, LLC, Ltd, Corp, Co, GmbH and similar) are removed. The helper column has How sources work, What to
add, What the colors mean and Good to know (why some sites cannot be added or always come back
empty, and how to tell which case applies), each with a "More about this" flyout that adds
detail and links to Help. The sources the page may name as "Limited" (Dice, ZipRecruiter, Google
Jobs) are shown with the honest reason. New source types are listed only once an adapter has been
verified live (`REFERENCES.md`); the roadmap is under Deferred in the private decision log.

**`/settings`** (D-UI-106)
Six sections, listed on the left under two headings (§2.6 has what each holds). Changes save as
the operator makes them, and most show a message with Undo for a few seconds. Commands and
addresses sit behind Show details, so the operator sees them only if they want to. Settings are
searchable from the search field (the command palette, §2); every control has plain synonyms.
Online model keys have their full manager on Models; Settings holds a quick entry that uses the
same store. The earlier ten tabs (Filters, Weights, Core, Models, Hosted (BYOK), Applied, LAN and
backup, Learning, Appearance, System) are retired and folded in as §2.6 lists; no setting was
removed. The **Models** tab of #36 is the Models page (§2.1 `/models`).

**`/runs` and `/runs/{id}`** (D-UI-103)
Batch history, the live run, the schedule and the failed-scoring card. The header follows the
run state: while a run is going it shows a status chip and no Run now; paused shows Resume and
Stop; idle or finished shows Run now and "This run only" (a one-time choice of Local, Online or
Both for this run; online asks first and shows what is sent and the cost). Buttons cross-fade.
Stop confirms inline. When a run finishes the live card turns into Latest run with a glow.

- *Live run* (D-UI-58): the current step in words ("Searching 3 of 5 searches: Operations
  Analyst on Indeed · 42 found so far", "Quick screen 18 of 42", "Rating 3 of 12 · 1 failed",
  where done is rated plus failed), five stage tiles with bars (Searching, Your rules, Quick
  screen, Rating, Deeper read; the last always reads "Only when you ask"), the last ten events
  newest first, and "Last activity N seconds ago", which becomes "No activity for N minutes" with
  a Diagnostics link after 10 minutes while the run is active (never while paused). Live updates
  never re-mount: new events are prepended, the oldest fold out, and counts and bars update in
  place. A partial search (a 429, a server error) reads amber, "was rate-limited; it is retried
  next run", never red; a search the app stopped mid-way reads "cut off". When an online model is
  in use the card shows the provider and model, an "Online" tag on the steps that ran online,
  and the spend so far and the estimate. The status rail's worker line prints the same step
  words. The toast at the end of the search step says "Search done: 43 new, 1 source had a
  problem. Still scoring 4."; only the run panel says a run finished, when it closes (D-UI-63).
- *Latest run* (idle): status, Found, Rated, Failed and Waiting tiles, and small Duration, Model
  and Sources cards (with Online cost and credit left when online ran).
- *History*: a timeline of the last 10 runs with "Show more" (every run is in the Analytics
  export). Colored nodes with text labels: Finished (green), Partial (amber, rate-limited),
  Stopped by you (grey), Did not run (red, rare). Columns include mode, failed, duration and
  cost for online runs. A run opens a drawer: the summary, roles per minute by step, per-source
  results and a Show details log.
- *Schedule* (SPEC.md §6.5): off, daily at a time, or weekly on a weekday at a time, in local
  time, with the next firing shown and a note that it fires only while Kestrel is running; a
  "Runs use" line shows the saved run mode read-only with a link to Models (the mode is changed
  in one place), a note that online runs ask before sending data, and an amber low-credit note.
  "Keep this computer awake during runs" is the switch described under Settings > This computer.
- *Needs another try*: a card with the count and a link to the page (§2.1 `/quarantine`). Failed
  roles also stay in Pipeline under Scoring failed.
- A helper column (What a run does; Pause, Stop and picking up; When something fails), each card
  with a "More about this" flyout that adds detail.

**`/quarantine` Needs another try** (D-UI-104; the quarantine list, with D-UI-70 and D-UI-71
unchanged in behavior)
Roles that could not be scored. The page says "Nothing was dropped; they wait here." Each row shows
the role, the step that failed, the reason in plain words ("The AI's answer couldn't be read",
"No answer after 120 seconds", "Online service refused the key") and, behind Show details, the
raw response and model. Kestrel always tries once more on its own first (hard rule 3). Actions
per row: **Try again** (same model), **Try with a different model...** (a menu: on this computer
and free, labeled quicker or more careful; online, uses your credit, and asks before sending),
**Score it anyway** (skips the rules check, with a sentence that a role normally set aside may
get a score, D-UI-74), and **Remove** (takes it off this list only; the role stays in Pipeline
marked "Taken off retry list" in the group Won't be scored unless you act; Undo brings it back). Rows can be selected for "Try all again". An online
retry shows a dialog first: the provider, the posting text and the short profile summary that
would be sent, what is not sent (name, contact details, the resume file), the approximate cost
and the credit left, and waits for a yes. A refused key points to Models. A failure that did not come
from scoring a role (job title ideas, company research and the like) reads "No role attached"
with its own step name; it has no Try again and no checkbox, says where that step runs again
(job title ideas: Profile, Suggest again), and Remove takes it off this list, with Undo
(D-UI-224). A row leaves the list
when it gets a score, or on Remove; a quarantine row is resolved once a later evaluation of the
same role at the same or a higher tier exists, and stays as history (D-UI-70). Retry on a scored
tier opens the Score again dialog on the model that failed (D-UI-71). Results appear in place:
"Scored: Strong fit at 4.2 of 5" or "Still couldn't score it. Try a different model, or score it
anyway." The empty state says nothing needs another try. A helper column explains why this happens
and what Try again does. The page is reached from the Today retry note, the sidebar problem line,
the Runs card and the Pipeline Failed scoring chip; it has no nav entry.

*Roles that failed the same way* (D-UI-550 to D-UI-556, issue 206). When three or more open roles
in one step, with one model, failed with the same stored kind inside the last day, one banner sits
above the list: "5 roles failed the same way in Fit score", the cause in plain words, the model,
and one fix that is a choice. The kind is typed: the schema guard chooses it where it quarantines a
reply (the answer never fit the schema, a reply cut at its cap, a generation loop) and it is stored
on the row's own last line, so nothing is grouped by the wording of an error, and a failure with no
kind, including every row stored before this existed, stays on its own. Grouping never hides a
role: every role stays in the list, **Show these N** narrows the list to exactly the group's N
roles (**Show all roles** returns), and N is the number of roles in it. Below three there is no
banner. The fix is the model menu a row has (this computer first, then online) applied to the whole
group: unreadable answers offer "Try these with a more careful model", a reply that ran out of room
"Try these with a model that has more room", a loop "Try these with a different model". An online
pick shows the same ask-first dialog as one role, with the count and the cost per role, and goes
through the same approval check; nothing switches a model, raises a limit or goes online by
itself. **Hide** closes the banner until the group is bigger than when it was hidden, with Undo;
the roles stay. Today names the same group once, with the same count, until it is hidden.

**`/analytics`** (D-UI-101)
Is the search working, and where is the leak. One date range for the whole page (30 days, 90
days, all time) and a Table view that swaps charts for tables (accessibility). Charts are inline
server-rendered SVG or HTML with theme-token colors, hover tooltips and a table fallback; none
loads from a network. Order: **Summary** (the generated narrative of `SPEC-MODULES.md` §7, P12:
Working, Not working, Worth changing, with the track and range named, every number with its
count, "Updated today, 8:02 AM", a Rewrite summary button, and "It can be wrong, so check the
numbers"; with too little data it says nothing is reliable yet); count tiles (a tile whose base
is under five is dashed and reads "Not enough data yet (n)", hard rule 6); **Where your
applications stand** (one bar that adds up to everything applied: Offer, Interviewing, Waiting
for a reply, Turned down, No reply after 14 days, You withdrew; Consulting: Won, In conversation,
Waiting, Lost, No reply, You stepped back; each segment has a count and a label, and the
palette is validated for color-vision differences); **How Kestrel narrows the field** (the
funnel in two groups with their own scales: found, passed rules, quick check, fully read; and
shortlisted, applied, first reply, screening, interview, final, offer, each with the percent of
the step before; steps under five are hatched and say "too few"); **Replies by fit score** (a
table, not stacked bars, because stages overlap and do not add up; cells under five read "Too
few (n)" with one footnote per card; "Too early to compare" until each band holds five); **Where
roles come from** with tabs for source, work type, level, company size, ownership, remote type
(Consulting adds trigger type); **Reply timing** (median days to first reply with its count,
unanswered excluded and said so; still waiting by age; the oldest with no reply, linking to
Applications); and pace (per-week bars, shortlist to applied). A reply means any answer from a
person, including a no; automatic acknowledgments do not count. KPI tiles compare counts with
the previous period, not percentages. An **Export** menu offers the summary and charts (PDF),
all numbers (CSV), and every application with its history (CSV); files are saved locally
through the Save dialog and nothing is sent. Scoring quality and Speed and cost moved to Models;
a pointer card remains. The summary's claim floor (P12 uses 10 as "not meaningful") and the
UI's floor for showing a rate (5) both stay (hard rule 6).

**`/models`** (D-UI-105)
Which model does each step, where it runs, and whether it is working. Layout:

- A data note with an icon and color that says what leaves the computer (nothing for local; for
  online, the role text and profile lines a step needs, asked first), and a "Kestrel uses" line.
- *This computer*: detected hardware as chips and the recommendation drawn from it (a CPU-only
  machine turns amber and offers to set up an online model). *Health check* (the preflight of
  §1.2 in plain words): the AI engine, the models, room to read (the hidden-word test), thinking
  off, and structured answers, each pass or fail, then the Local AI check rows of §1.2 (backend
  address, bind address, cloud tags, cloud features, connections, digests, each with its
  "unverified" state); Run check animates them and a failure offers
  **Fix it** (rebuild with progress, then re-test). Commands sit behind Show details, with the
  firewall tip. **Under the Online choice (D-115-ONLINE-CARDS)** the Health check and Models on this
  computer cards are greyed (`mo-disabled`) and show one line, "Not needed while Kestrel runs
  online."; the rows of an earlier local check are hidden, not shown as current; there is no Run
  check, no Fix it and no Download button, and the server refuses `/models/health/run`,
  `/models/health/fix` and the download routes under that choice without calling Ollama.
  Switching back to On this computer or Both queues one new check (a persisted flag the idle task
  loop consumes), so the rows are current again. Under Both the check says it covers the local
  steps and the matching model only. *Where the
  AI runs*: On this computer, Online model, Both (the saved choice and OpenRouter credit; the
  mode is changed in Settings, one place).
- *On your network* (D-LLM-15): a card for model servers on another computer at home or the
  office. **Add a server** opens a drawer: the server's IP address (a host name counts as online), the server type (Ollama, oMLX, vLLM,
  llama.cpp or other, which sets the JSON and thinking presets), an optional key (stored only on
  this computer, never in backups), **Test connection** (asks the server for its model list and
  sends nothing about the person) and **Save server**; then a model picker for Quick screen and
  Fit rating on that server, Use the default again, and Remove. An address on the internet is
  refused there and points to Online model. A step on such a server reads "on another computer on
  your network (<host>)" in the steps table, the status rail, Today and the ask-first panels, and
  needs no consent dialog or Hosted mode. Download and Tune are Ollama-only: for another server
  type the Models on this computer card says "Load models in <server type> on that computer".
  Every change is this computer only.
- *Scoring steps*: a color-coded table of Rules (no AI model), Quick screen, Scoring (Rating),
  Resume picking, Deep read, with plain names leading and tier codes as small captions. Each row
  shows what the step does, the model, where it runs (Default or Override), **Can read** in
  plain units (pages, about 500 words a page: "Reads a whole posting", "Reads the start of each
  posting", or in red "Too small: cuts long postings short" with Fix it, whose result appears beside the
  click; a step that runs online never shows that label (it is a local-model test) and reads "Set by the
  online model" in muted text, because Kestrel does not test an online model's reading room; the need-versus-capacity
  numbers sit in a tooltip, per tier from SPEC.md §8.2), and how well it matches the operator's
  calls, with its count; under five ratings it reads "Too few ratings yet (n)" (hard rule 6).
  Under Both only Deep read shows online; under Online every AI step does; the embedding model
  always stays local. The hosted per-tier panel of D-UI-42 is the **Change model** drawer: an On
  this computer or Online switch, local models with a fit tag from the hardware, a Free only
  filter, a model whose context is below the tier's budget disabled with the reason, Save, Undo
  and Reset to default; choosing a model that is not downloaded starts the download. Overrides
  per tier follow D-UI-42 (stored apart from defaults). Tier 3 hosted escalation stays opt-in per
  opportunity (D-UI-44).
- *Models on this computer*: per-model status, Download with MB progress, Pause and Resume,
  "resumes if interrupted", then an automatic tuning step that builds the derived `num_ctx`
  model; the `ollama pull` lines are behind Show details. "Speed: roles scored at once" (the
  Tier 1 and Tier 2 concurrency, D-UI-105) lives here behind Show details because it is a
  model and computer performance setting. Each accepts a whole number from 1 to 16; both
  save together or neither changes. Explain the memory tradeoff, the next-pass effective
  time, tier-by-tier draining even with a shared model, and setting `OLLAMA_NUM_PARALLEL`
  to at least the largest configured concurrency (including embedding) in Ollama's own
  environment, then restarting Ollama; on a computer with a recorded limit, name the value
  Settings offers instead, flag a chosen count above it (D-LLM-38206), and say when a count chosen for a step that runs elsewhere also applies to a local model picked by Score again or, for Rating, for one run (D-LLM-39402). Show `OLLAMA_KEEP_ALIVE=2h` guidance here too.
  Settings > This computer also offers to set both for the person (#181, D-SETUP-650 to D-SETUP-656):
  when `OLLAMA_NUM_PARALLEL` is below that concurrency or `OLLAMA_KEEP_ALIVE` is unset, unreadable
  or under an hour, or `OLLAMA_NUM_PARALLEL` is above what this computer's models fit at once
  (D-LLM-38203; the value offered is never above that), a button opens a confirm that names each variable, its value, where it is set
  (Windows: the user environment variables; macOS: `launchctl setenv`, with a note that it lasts
  until the Mac restarts; Linux: a drop-in for a user `ollama.service`, else a marked block in
  `~/.profile`; a system `ollama.service` gets the administrator commands only) and how to undo
  it. Nothing changes until its Set them button; Undo restores what was there before Kestrel's
  first change, for each value Kestrel set that is unchanged since. Restart Ollama is a button only where Kestrel can do it safely (a user systemd
  service, the macOS Ollama app) and never while Kestrel's own work is running. The commands and
  their sources sit behind Show details.
- *Online model*: provider keys (OpenRouter, OpenModel, Anthropic, OpenAI, any compatible
  service), key fields sized so provider names never wrap, Test and Save, Get a key, "Stored only
  on this computer. Never in backups." Brand logos are not used until the brand rules are checked;
  lettered monogram badges stand in.
  Other is configured in Settings > This computer: service address, key with Show, Test
  connection and Save. Test sends only the key to the service's model-list endpoint and saves
  nothing. Both values stay in `.env`; the existing model selection and online consent apply.
- *Scoring quality* and *Speed and cost* (moved from Analytics): readable first time, repaired,
  set aside, you disagree, interview questions predicted; run time, rates, online spend, reranker
  savings ("not in use yet" until promotion).
- A helper column of at most three cards (What each step does; On this computer or online; When
  to check your models / What room to read means), each with an adding flyout.
- A suggestion banner and the **Check my models** button lead to Model check.

**`/bench` Model check** (D-UI-105, D-DRIFT-11; was Bench)
A section of Models, not a nav entry; the route keeps its name. It answers "is a different model
better for me?" against the operator's own ratings (the gold set regenerated from labels,
`SPEC-MODULES.md` §5.5). One button, **Check my models**, tests every step against alternatives
that fit the computer: Quick screen and Rating, and optionally Deeper read ("Deeper read sends
the whole posting, so a paid model uses more credit here than in other steps"). It does not
point to the command line. **The run is a queued background task** (task type `bench`, a row in
`task`, resumable, progress shown in place, "runs in the background; picks up after a restart",
Cancel), so a real comparison never blocks the web and worker loop and never needs `kestrel
bench`; the CLI command stays as a debugging entrance to the same code.

- *Result*: a summary line ("Kestrel recommends one change. Everything else stays as it is." or
  "No changes recommended."), then a card per step that has a change: the current model against
  the best alternative tested, a verdict that leads with the decision and names both models
  ("Switch to gemma3:12b. It matches your calls more often than qwen3:14b, and it is a little
  slower."), trade-off chips, the difference in plain relative points ("matches your calls on 6
  more roles in every 100, from 37 rated roles"; the number of rated roles it rests on always
  appears beside the figure, and under five it says too few), the time difference, where it runs and what it costs or Free. The
  main button is named by its action ("Switch Rating", "Make 2 changes") with per-step buttons
  when there are two or more changes, and **Undo** after. Unchanged steps are one quiet line. The
  best local option is always named so the operator can stay private; Kestrel prefers a local model
  unless an online one is clearly better (5 or more points); an online switch states what is
  sent and what it costs and asks first. Numbers are never shown side by side when they measure
  different things (a Quick screen keep-or-skip agreement and a Rating verdict agreement are not
  compared); raw numbers sit behind **See the numbers**, one table per step with its own caption.
  Under five ratings (or for a track with fewer than the gold set needs) it says there is not
  enough data and disables the check.
- *Advanced* (collapsed): choose the steps and models, and "Kestrel's instructions to the AI":
  Current (came with the latest update) or the version before it, never a bare version number.
  Promoting a hosted model saves it as that tier's hosted override, validated as on Models.
- States: recommends a change, no changes, online only (no local model fits; online candidates
  are compared on cost), and too few ratings. Earlier checks are listed with their date in
  words. A check is suggested (a notification and a line on Today) after a new model is added,
  after every 30 new ratings, and after a model update. Helper cards: Why this exists, What it
  measures, How long it takes.

**`/about`**
Version, data folder and logs folder with Copy and Open, license, an Updates row ("Check for
updates", "You have the latest version", or a link to kestrelapp.co when one exists; Kestrel
never installs on its own), release notes for the running version and "See every change" (the
full CHANGELOG; D-UPD-11), a source link and a support link (GitHub, Ko-fi,
kestrelapp.co), the five public promises as tiles (Free; You are not the product; Never applies
for you; Asks before going online; Source is public), "Built with" (the AI models listed in
`CLAUDE.md`), Built on JobSpy, ideas from career-ops and parametric-resume-builder (linked to
their repositories, URLs from `REFERENCES.md`), and collapsible component versions with "Copy
versions for a bug report" and the third-party notices. The long product description is
not repeated here, and the version shown comes from the single `__version__` source (§1.4).
**Install ID** (D-INST-1, D-INST-2): on this computer only, the top card shows "Install ID" with
the short form (`K-XXXX-XXXX`, SPEC.md §4 `setting`), a Copy button that says "Copied" (also to a screen reader)
with a short pulse that reduced motion turns off, and the full value with its own Copy under Show details. A browser on
another device sees "Shown on this computer only." The ID is never in a request Kestrel makes
(update check, model calls local or online, source fetches, SEC EDGAR, alerts), never in a log
line above debug, a PDF, a generated document, an export other than the backup the person saves
(part 2 records it there through the importer allowlist), `/api`, MCP or the backup's file name,
and confidential mode leaves it as it is because it says nothing about the person or the employer
(D-INST-3). It is not `ids.salt`, which is never shown, copied or reused.
An "About this install" link under the ID opens `/about/install` (#204 part 2, D-INST-33): the
title "About this install", "Made on {date} by Kestrel {version}.", the short ID with Copy and the
two sentences on what it is and how to put it in a bug report, then History, newest first:
"Install ID made on ...", "Restored on {date} from {short}, a backup made on {backup date} by
Kestrel {version}." (or "from a backup of this install", "from a backup with no install ID";
unknown parts read "an unknown date" and "an unknown version") with "Restored: your data, {n}
settings files and {m} documents." under it, "Backup made on {date}: {file name}." and "New
install ID made on {date}. The previous one was {short}.", dates in the person's date format, and
"Details of a restored backup are shown as the backup gives them." when a restore is listed. Show
details holds the full ID and, only here (Q1), "New install ID", which asks "Make a new install
ID?" ("Reports you already sent will show the old ID.", Make a new ID, Cancel), then says "New
install ID made." (D-INST-35). Another device sees "Shown on this computer only." and no history.
The public bug report form has an optional "Install ID (optional)" field.

**`/help`** (D-UI-124)
In-app help, offline. A search field (`/` focuses it) that filters articles live, topic chips
(Getting started, How scoring works, Your data and privacy, Local and online models,
Troubleshooting), "The four steps" visual (Rules check, Quick screen, Full review, Deeper read,
each with its cost) and 21 short articles in a reader card; the longer ones run 250 to 330 words
and are written in plain language. Every "Read the full article" or "More about this" link opens
the article in the app, never an external site. Includes a Health check article that runs the
same checks as Models and a "Why is this greyed out?" article, plus "Replay the walkthrough"
(§2.1 `/onboarding`). Each page's "How it works" button is that page's help; there are no
per-page guide strips (D-UI-146).

### 2.1a Phone numbers (D-PHONE-1 to D-PHONE-5)

One shared formatter, `kestrel/phone.py`, reads and formats every phone number the person types
or pastes: the onboarding About you step, Profile > About you, and the contacts shown on the
pursuit panel and company page. It uses the `phonenumbers` package (a Python port of Google's
libphonenumber); the rules ship inside the package, so a number is never sent to a lookup,
validation or carrier service.

- **Nothing is rejected.** A number the formatter cannot read is kept exactly as typed, saving is
  never blocked, and a quiet note says so: "Kestrel could not read this as a phone number; it is
  kept as you typed it." Possible, not "valid": a number with the right shape but an unassigned
  area code (every 555 number) formats normally. Only digits, separators, a leading `tel:` and
  one trailing extension are read: text with words or letters (`1-800-FLOWERS`, `call 555 0123`)
  is kept exactly as typed, never turned into digits or stripped of its words.
- **Separators only.** Formatting adds, removes and moves spaces, dashes, dots and parentheses.
  The canonical form (E.164) is the source of truth and is stored beside the text as typed. The
  digits shown equal the E.164 digits exactly, with one exception that applies only to a number
  from the person's own country: the country calling code is dropped from the national form
  (`+1 555 555 0123` shows as `555-555-0123`) and that country's own national trunk prefix is
  added where its numbering plan has one (UK `020 7946 0000`, Germany `030 123456`; the
  United States and Canada have none). A number from any other country is never shortened or
  prefixed: `+44 20 7946 0000` on a United States home stays exactly that. An extension is not
  part of E.164: it is stored in `phone_ext`, printed ` x42` after the number, and its digits are
  the digits the person typed, appended after the number's digits.
- **Display.** The person's home country (the selector) decides. A number whose country calling
  code equals the home country's shows in that country's national format (the comparison is of
  calling codes, so a shared numbering plan counts as one country: Canada on a United States
  home, Guernsey on a United Kingdom home) (United States and
  Canada `555-555-0123`); any other number shows in international format. An extension is kept
  and printed `x42`.
- **The selector.** It is the home country. It sets the default country for a number typed
  WITHOUT a plus sign and decides the display; it never rewrites a number that has a plus sign,
  and typing a foreign number never changes it. Changing it reformats the stored number and never
  re-reads it: the number is pinned as its E.164, and a number saved before E.164 was kept is
  resolved once, on first display, under the home country it was saved with, then pinned.
- **The server decides.** A save uses the server's own record and region, never ones the page
  sent. One rule covers every E.164, stored or hinted: it is used only when the text reads as
  that number. The region the text is read under is the server's: the selector for new text, the
  stored home country for the stored text (a number saved before E.164 was kept is resolved once
  under that stored home, then pinned). A stored E.164 that is not the number its own text reads
  as (an imported, restored or edited file) is rebuilt from the text, never adopted. A hint never
  chooses the country the text is read under, and a stale, invalid or mismatched hint is ignored
  without making the entry unreadable. The extension is always the text's own and is never
  compared with a hint. `phone_entered` (the spelling before the field was reformatted) is
  kept only when it is a short spelling of the same number; any other value the page sends is
  replaced by the text itself, and unchanged text keeps the server's own stored spelling.
- **When.** The field is formatted when the person leaves it and when they paste into it, by a
  small server call (`POST /api/phone/format`, which holds no state and calls nothing outside this
  computer). Never while typing, so the caret never moves. The form also formats on save, so a
  number that never lost focus is stored the same way. The change fades in over a short
  transition; the OS reduced-motion setting turns it off.
- **Contacts** (people found by research, stored in the database) are shown formatted but the
  stored text is never rewritten.

### 2.1b LinkedIn profile link (D-REL-26, D-PHONE-6, D-PHONE-7)

The person's own LinkedIn profile address is a contact field, stored and shown like their email.
It sits under Phone in onboarding (Add more details) and in Profile > About you, and it prints in
the contact line of the resume, capability statement and cover letter.

- **Shape only.** `https://www.linkedin.com/in/<handle>` and `linkedin.com/in/<handle>` (also
  `http://`, `www.`, a trailing slash, any capitals in the host) are read; the query and fragment
  (tracking) are dropped and the stored form is `https://www.linkedin.com/in/<handle>`. Anything
  else is kept exactly as typed, saving is never blocked, and the note reads "Kestrel could not
  read this as a LinkedIn profile address; it is kept as you typed it." Only the shape is
  checked: there is no lookup, so a handle that does not exist is not noticed.
- **Never touched over the network.** Kestrel never fetches, previews, unfurls or validates the
  address, and never opens it in the background (D-SRC-5 forbids automated LinkedIn access; this
  is the person's own text, like their email). It opens only when the person clicks it. Links
  carry `rel="noopener noreferrer"`. Only a normalized address becomes a link; text kept as typed
  prints as plain text.
- **Never sent to a model.** The model-facing profile (`load_profile`) leaves out the address and the stored forms of the phone number, so no prompt can name them; the documents read them from the profile editor's own block. If a future send ever
  includes contact details, its consent dialog must list it first.
- **Per document.** Documents > Look has "Show my LinkedIn link" (on by default when the field is
  set); it is saved in the document's look. Off leaves it out of that document's contact line
  only. A document whose own contact line was typed by hand keeps that line as typed.

### 2.2 Responsive and PWA

Every page is responsive. A web manifest and a service worker caching the vendored static assets
make it installable from a browser on the LAN, which gives a usable phone view for reviewing the
shortlist and updating pursuit status. **Read and light-write only on mobile**; document editing
and settings are desktop surfaces.

Today, Settings and Help also fit 400 px and 1000 px windows without horizontal page scroll
(D-UI-171). They use the existing bottom navigation at 700 px and under and icon rail at 1100 px
and under. On a phone, page headings and adjacent actions stack, Settings controls stay inside
their cards, and Help's steps stack so their labels remain readable. Wide reference tables scroll
inside their own container; they never widen the page. Desktop layouts retain their existing
1280 px and 1680 px arrangement.

### 2.3 Access

Binds `127.0.0.1` by default.

A setting allows binding `0.0.0.0`. When it is on, a shared secret is **generated automatically**
and required on every request via an `X-Kestrel-Key` header, checked by FastAPI middleware that
exempts only `/health`. Browser access uses a cookie set by a one-time
`/auth?key=...` link the settings page renders as a QR code, which is how the phone gets in
without typing a secret. The browser extension sends the header.

The settings page states plainly that there is no real authorization model, that the secret is a
single shared credential, and that this should not be exposed beyond a trusted LAN or VPN.

**Turning it on from Settings (#27, D-SEC-3, D-UI-113).** Settings > Privacy and access > Access from
other devices has a switch for `server.bind_all`, and shows the QR code of the one-time `/auth?key=`
link (dark on white, "Scan with your phone's camera", "Only works on your own network") with Copy
address and Turn off; the address and "The code includes a private key. Turn access off to make it
stop working." sit behind Show details. The old name for this place was LAN & backup; backup is
now under Your data.
The bind address and both browser guards (the Host allowlist and the Origin check) read `bind_all`
from the settings file plus environment, never from the database, so the switch writes the user's
own `settings.yml` (an atomic temp-file write with fsync that edits only that one key and keeps every
comment) and says **it takes effect after Kestrel restarts**. The addresses those guards allow are
this computer's own as they are now, on the web app and the MCP port alike: read again, off the
event loop, when they are 30 seconds old, or when a request names one that is not known (at most
once in 2 seconds), so a phone still gets in after sleep or on a new network (D-SEC-39991). Rules: it enables only after a shared
secret exists and the user ticks the acknowledgement of the warning; only a request from this machine
(loopback) may change it, even one carrying the shared key; turning it off writes the file too and
needs no tick. The control shows the file's value, what the running process started with, and, when
`KESTREL_SERVER__BIND_ALL` is set, that the environment variable wins. `POST /settings/lan/bind`.

**Three tiers of access (#155, D-SEC-9).** The shared key is one credential and it does not open
everything. A request is this computer only when its peer is loopback, its Host is `localhost`,
`127.0.0.1` or `::1`, and no proxy header is present; any other Host (a tunnel, a quick tunnel, a
trailing dot) or any forwarding header makes it remote. A forged header can only make a request
look remote, never local. A key holder browses and does ordinary work with the configured setup.

| Tier | Who | What |
|---|---|---|
| Browse and work | Anyone with the key, and this computer | Read roles, documents and your profile; score, apply, track and keep notes; Score again, Run now and Scan now with the configured models; per-role document downloads (resume, cover letter, prep pack PDF); Your data list edits; turning confidential mode on. |
| Take the data away or wipe it | **This computer only** | Restore a backup, Clear everything and Restart setup, reset learning, forget ratings, import a profile, and every download of your data: the backup, the profile export, the diagnostics file, the ratings and decisions exports, and the Analytics exports. |
| Change keys, routes and the host | **This computer only** | Paste, replace, remove, Test or check the balance of an online model key; connect, switch run mode, assign tiers and models; source keys; Check my models apply, undo and promote; a model or mode other than the configured one for one run; the LAN switch, shared key and MCP; Quit; setup, model download, health fix, open folder and diagnostics save; turning confidential mode off; the settings Undo for any of these keys. |

A restored backup is hostile input (D-SEC-10). Restore keeps this computer's own value for every
setting only this computer may change (`settings_io.needs_local`: the model route and keys, hosted,
MCP, server, updates, keep awake, autostart; confidential mode may be turned on by a backup, never
off), both in the database and in `settings.yml`, restores the rest, and says how many were kept
as a count. Restore is an import (D-SEC-20): the backup's database is only read, a new database
is built from Kestrel's own migrations and the rows of Kestrel's own tables are copied into it, so
the backup's views, triggers, unknown tables and queued work (the task queue, one-run model and
rebuild markers, Undo tokens) never come back; the result says how many items were left out. The
worker and the online lane are stopped first and started again after. Config files are restored
only under the names Kestrel uses (settings.yml in any spelling through the local-only merge). A
restore that is stopped (a crash, a kill) is finished by the next start when its database was
written, and removed when it was not; a file that cannot be replaced waits for the start after, and
a config file it replaces is saved beside it (D-DATA-40111). Only a file the restore itself prepared
is ever put in place later, and one that cannot be finished ends and says so (D-DATA-40115). It
writes only generated PDFs into the documents and prep packs folders, never the models, and a
model backend whose address is on the internet shows the ask-first dialog (an address on
this computer or the local network does not, D-LLM-15), except that regular work can go online
again without asking when the box below is ticked and online models are already approved on this
computer (D-DATA-39109). On the confirmation the person may tick
**Also restore this backup's AI and connection settings** (unticked by default, D-SEC-11): the
dialog first lists the values the backup would set (each model server's address and whether it is
this computer, the local network or the internet, which model each step uses, notice, search and
update destinations, MCP, autostart), read without applying or sending anything. Ticked, those
settings come from the backup too; Hosted mode and its accepted disclosure and the server switches
stay as they are here, and no queued task is restored.

One dependency, `require_local` (`kestrel/web/auth.py`), enforces the second and third tiers, and
`settings_io.needs_local` is the one table the generic writers (Undo, the settings form) consult.
A refusal is a 403 with one plain sentence ("Only this computer can change this." or, for a file,
"Only this computer can download this."); the handler never runs, so a refused request changes
nothing, reads nothing and opens no connection. Pages stay visible to a key holder: a key screen
shows "Key saved" and the provider and model names, and the controls are drawn disabled with the
same sentence (`partials/local_only.html`). A key holder's page views show no balance or spend
line, no provider model list fetched with the saved key, no folder path and no terminal command.
The route table is walked by `tests/test_local_only_routes.py`, with a runtime check that no
unguarded GET route hands a key holder a file.

### 2.4 Shared interface rules

These rules apply to every page. They were fixed in the locked mockups (kept privately) and
each has a guard test in the build.

**Fonts, color and surfaces (D-UI-127).** The typeface is Manrope (SIL OFL), vendored as font
files so the app works offline and listed in the third-party notices. The brand is Paper and
Indigo (D-UI-53). Settings > Preferences offers three more schemes (Paper and Teal, Paper and Plum, Paper and Graphite);
each passes the same readability test in light and dark, and all colors are theme tokens. The page
background is a shared sky gradient expressed as a token pair, lighter at the top and fading to
the page background; dark mode is bluer and darker toward the bottom, and the sidebar darkens top
to bottom. Secondary text meets at least 4.5:1 against its background, verified programmatically
on every tinted surface in both themes; status color always has a text label. Cards use small
colored icon badges (tinted by meaning: good, caution, info, role) rather than large tinted
panels. Charts use a validated palette, direct labels and a table fallback.

**Overlays (D-UI-126).** Anything that opens on the right side of the window (slide-over
panels, flyouts, the scene and touch managers) opens vertically centered in the visible area on
the right, never pinned to the top; a flyout may instead align to the card that opened it when
that is lower, and an overlay taller than the view is top-aligned with internal scrolling. A
slide-over slides over the content (it never pushes or narrows it), is top-aligned with the list
only on Pipeline and Applications, is only as tall as its content, closes on Esc, the X or an
outside click, and Close is always the rightmost control. Overlays reach their position before
the first paint; they never move after appearing. Dialogs ask in plain words, list exactly what
would be sent when anything leaves the computer, and name the cost.

**Help cards (D-UI-126).** A complex page has a helper column, level with the first main card and
never inside the scene band: at most three or four cards, each with a token accent and icon and
two or three useful lines, and a "More about this" flyout that adds information (what to do, how
to tell which case applies) rather than repeating the card, with a link to the full Help article.
A "How it works" button beside the title replaces explanatory ledes. A link that opens an
article opens it in the app.

**Motion (D-UI-126).** Transform and opacity only, about 200 ms for panels. Live updates never
re-mount a list: insert, update in place, fold out. Anything that moves between lists animates
out, folds and arrives with a glow, and the destination header pulses; nothing vanishes
instantly. Bars and rings fill from their last value. Reduced motion (the OS setting or
Settings > Preferences) removes the movement and keeps the state changes. The page never
auto-scrolls to something already visible; when it must scroll it moves only as far as needed
and returns afterward only if it moved.

**Page changes (D-UI-210, D-UI-220).** A link to another page in the app changes the page in
place: the window, sidebar, top row and scene art stay, and only the content under them is
swapped, with the same cross-fade a page load has. The old page stays on screen until the new
one and its styles are ready, so the window never shows a blank or grey frame. Back and Forward
move through the pages shown this way; a page with unsaved changes holds a link, the command
palette and Back alike. *Classic page loads* (Settings > Preferences > Appearance,
`ui.classic_nav`, off by default) loads a new document for every page change instead.

**Layout (D-UI-126).** Nothing sits on the scene art; header actions go beside the title. Paired
cards are equal height; titles, buttons, tags and chips never wrap, and tables aim for one line per
cell. `scrollbar-gutter: stable` on scrolling areas so collapsing never resizes the page; scroll
bars are themed with tokens, never the native default; an animated arrow cue shows when more
content exists above or below a scrolling area. There is no dead space. The window is fixed
(§1.7) and the page scrolls inside it.

**Previews are scaled, never re-flowed (D-UI-126).** A document preview (resume, cover letter,
prep-pack PDF) is one true-size page scaled with a transform, so the small preview and the
Enlarge view show the same line breaks. The page keeps its real margins (1 inch) inside the
page, in the preview as in the PDF, and the draft sheet's action bar stays visible at the bottom
of the sheet in every tab (D-UI-241).

**Accessibility (D-UI-128).** Settings > Preferences > Appearance has a text size (Small,
Default, Large) that scales the whole interface; cards grow or the carousel shows fewer, taller
cards rather than clipping. The High contrast color scheme in Settings > Preferences uses
full-ink text, stronger borders, plain surfaces and thicker keyboard focus rings. Its text
meets WCAG AAA (7:1) in light and dark, including Match computer. It is stored as
`ui.scheme=contrast`, not a separate flag. Other schemes meet 4.5:1. Reduced motion follows the OS and has its own switch.
Every screen is checked in both text sizes before it ships.

**Copy (D-UI-129).** American English, no em dashes, plain words. A comparative names what it
compares ("matches your calls on 6 more roles in every 100"), a verdict leads with the decision,
and numbers that measure different things are never shown side by side. No jargon or bare
version numbers in the interface (no 16K, tokens or prompt v14; use pages, minutes, dollars).
A figure from fewer than five observations is "Too few (n)" with one footnote per card (hard rule
6). Online use states what is sent and the cost before it happens. **No operator-facing text
requires or shows a command line**: commands, addresses and file names sit behind Show details at
most. A template that names a `kestrel ` command outside a Show details block fails a guard test.
Shipped samples and screenshots use fictional people and companies. Company and job-board logos
are not used; a company is a lettered monogram.

### 2.5 Scenes and seasonal touches

**Scenes (D-UI-110).** A scene is the artwork behind the page title: large on Today, a slim band
on every other page, and the same scene everywhere. When the operator opens another page from
Today the band settles from hero size into the slim band in about half a second while the content
rises in. There are 14 scenes (Mountains, Coast, Desert, Prairie, Forest, City, Lake, Farmland,
Winter, Canyon, Island, Aurora, Rain, Savanna) and **None**, which shows no artwork. The art is
high-detail vector SVG drawn for the app (never the placeholder shapes of the mockup), built only
from scene tokens (the sky, three mountain or skyline depths, snow, tree, sun and moon, glow, mist,
water, sand, leaf and aurora tokens) so it follows light and dark (a sun in light, a moon and
stars or lit windows in dark) and the chosen scheme. Art sits in the right two thirds of a
620 by 118 band; the left third stays empty for the title. Each scene has one or two slow ambient
motions (loops of 4 to 30 seconds, nothing blinking faster than once every two seconds, at most
24 repeating particles) and is complete when still. No text, no flags, no people with faces.
**Animate the scene** is a switch separate from Reduce motion; with either off the art is still.

*Choosing.* Settings > Preferences > Appearance has a Scene row with **Manage scenes**, which opens
a slide-over manager (about 1160 px wide when the window allows, vertically centered): a list with
a checkbox per scene, a large live preview with the scene's name and a line saying what moves,
"Choose one scene" (Change daily off) or "Checkboxes include. Names preview." (on), and the line
"Previewing does not change your choices." **Change daily is on by default**: Kestrel then shows
one of the checked scenes each day, chosen by local date so the choice is stable all day and
changes at local midnight, cycling through the checked set; Today's scene is shown in the manager
and the Scene row reads "Changes daily. Today: Lake." With Change daily off, one scene shows all
the time. At least one scene must stay checked. The choices are stored as settings rows
(`ui.scene`, `ui.scene_daily`, `ui.scene_rotation`, `ui.scene_animate`).

**Seasonal touches (D-UI-111).** A touch is a small animated overlay drawn over the chosen scene
(or over the page top when the scene is None) only during its dates. There are 16, all on by
default, each showing only in its own window:

| Group | Touches (dates) |
|---|---|
| Seasons and nature | Spring (around March 20), Earth Day (around April 22), Longest day (around June 21), Shooting stars (around August 12), Autumn (around September 22), Harvest (Thanksgiving week), Longest night (around December 21) |
| Civic | New Year (December 31 to January 1: fireworks and a glowing ball drop), Fourth of July (around July 4), Halloween (around October 31: bats, a low moon, two pumpkins), Lunar New Year (late January to February, varies), Labor Day (the first Monday of September) |
| Lights and lanterns | Colors of spring (March, dates vary), Crescent evenings (a month, dates vary), Lantern night (autumn, dates vary), Winter lights (December 10 to January 2) |

The neutral rule: **no religious symbols or names, no flags and no text in any touch, and the
same rule holds for every visible string, including date labels** ("March, dates vary", not a
festival's name). A touch never covers the sun or moon area with solid shapes, never hides the
scene, and must look right over all 14 scenes and None in both themes. Dates that move each year
(the lunar and lunisolar ones) come from a table bundled in the app, one entry per year; Labor Day
follows the region (the first Monday of September for the US, the only region for now, §2.6).
Under reduced motion or with Animate the scene off, a touch is drawn still.

*Choosing.* Preferences > Appearance has a summary row, "16 of 16 enabled · Manage touches", and
a master switch. Manage touches is a slide-over like Manage scenes: category tabs with counts,
a checkbox list where the checkbox enables a touch and the name previews it, a large preview with
the name and dates, "Preview only" and Replay. A preview never changes the operator's choices.
Stored as `ui.touches_off` (the ids turned off; empty means all on) and `ui.touches_enabled`
(the master switch).

### 2.6 Settings sections

`/settings` (D-UI-106) opens a left list with two headings: SET UP (This computer, Which roles you
see, Scoring and learning) and YOU (Privacy and access, Your data, Preferences). At 1300 px and
below the list becomes a top bar so the help cards stay on the right. Each section ends with
**Restore defaults** where defaults exist. The section ids are `computer`, `roles`, `scoring`,
`privacy`, `data`, `preferences` (so `/settings#system` from older links opens This computer).

1. **This computer** (D-UI-106). *How should Kestrel run?*: three cards, On this computer (free,
   private, needs a capable computer), Online model (fast, you pay the service per use, asks
   before sending), Both (local for most roles, online for the deep read, asks before going
   online), with one line of detected hardware and "Recommended" moved by it. Choosing Online or
   Both reveals the signed-in Claude and ChatGPT accounts above Online model (BYOK).
   When both accounts are signed in, a separate Online subscription control selects
   which plan serves all online steps. Opening an account panel only changes the view.
   Models also offers an all-steps choice for each plan and a Use both action that
   opens per-step model choices for the two accounts. Keep both sign-ins and each
   plan's last model (D-HOSTED-40544). The BYOK section starts
   collapsed when a subscription is selected and opens on request. It offers
   OpenRouter, OpenModel, Anthropic, OpenAI, OpenCode Go, or a compatible service,
   a key with Show, and Test key. It uses the same key store as Models
   ("Keys stay on this computer. Manage more on Models."). The earlier Local, Hosted or Both
   System tab content is here, in plain words. *Setup checklist* (shown only for On this
   computer and Both, D-HOSTED-40542): four buttons in order, Install the engine, Download models (resumable, with
   progress and "Pause now and resume on a faster network"), Tune them for Kestrel (builds the
   derived `num_ctx` models, SPEC.md §8.2), Check everything works; a hardware profile choice in
   plain words (never `cpu_8gb` or raw model tags, which appear only behind Show details with the
   commands). *Everyday options*: Keep this computer awake during runs (Windows now; the control
   carries a "Windows only" tag until macOS and Linux have an equivalent), Start Kestrel when my
   computer starts (opens in the tray), Keep running when I close the window (`ui.close_to_tray`;
   on macOS it stays in the menu bar), Online model keys (opens Models), Check for updates
   automatically with Check now (§1.5).
2. **Which roles you see** (track-aware: one set per track in use). *Rules that hide roles*: the
   Tier 0 hard blockers of SPEC.md §6.1 in plain words, each with a switch, a count "would hide N
   of your last 200 roles" (the "test against the last 200" preview, updated after each run), and
   **See them**, which lists those roles with **Show it anyway** (it puts the role into
   Pipeline). Employment: pay below your minimum, needs visa sponsorship, needs a security
   clearance, excluded titles, below your level, outside your locations, and days old before a
   role is hidden (1 to 365). Consulting: rate below your minimum, weeks before a project counts
   as too short (1 to 52, the same value as Profile > Consulting's engagement length), excluded
   sectors, outside your locations, days old before a posting is hidden (1 to 365). The pay,
   titles, level and places themselves are edited in Profile, not here. Switching a rule off
   queues a `t0_recheck` so the roles it had set aside come back to Pipeline (the text says "Those
   roles will show again."). Nothing hidden is deleted, and a role with no posted pay, place or
   clearance statement is kept because the rule has nothing to check (hard rule 4). Pay a little
   under the minimum is not this rule's job: the near-floor margin is in Profile (§2.1). *Hidden companies*: the companies the operator has hidden from a Company page, each
   with Unhide; hiding deletes nothing. *Score
   cutoffs* (D-UI-107): **Strong match** (default 4.0) and **Worth a look** (default 3.0), each a
   number from 0.0 to 5.0 in steps of 0.1, with Worth a look required to be lower than Strong
   match, plain error text, and Restore defaults. They are the `apply` (`pursue`) and `consider`
   thresholds of SPEC.md §7.3 and are now editable (`thresholds.apply`, `thresholds.consider`).
   The "New roles worth a look" alert covers Your call and better; it does not use the cutoffs.
3. **Scoring and learning** (D-UI-108). *What matters most*: the five weights per track as bars
   with plain names (role fit, domain match, company context, comp and logistics, career
   direction; Consulting: engagement fit, buyer access, economics, delivery feasibility,
   strategic value). **The bars are read only: there are no sliders.** Kestrel can suggest a
   change (SPEC-MODULES.md §5.2): "Kestrel suggests a change. Based on 42 of your ratings, scores
   would match your calls more closely." with the proposed weights, **Accept** and **Not now**;
   it tests the change first by replaying past ratings with the new weights and suggests only if
   they match the operator's calls better. An accepted change shows Undo, and **Restore original
   weights** puts everything back; an applied change reads "Weights updated. Scores use them from
   your next run." Kestrel also learns from outcomes (replies, interviews) once there are at
   least five (SPEC-MODULES.md §5.6). *What Kestrel has learned*: three switches and a compact
   progress line each: use your ratings as examples (from `settings.learning.min_labels_for_few_shot`, default 15 ratings), tune the weights to your
   taste (from 30), build your own sorting model (from 200; "Once ready, Kestrel only uses it if
   it beats the built-in scoring on roles you've rated, and stops using it if it starts to
   slip", then "In use since <date>" with how often it is checked), and "Agrees with your calls:
   81% of the time (N ratings)" or "Too few to tell (n)" under five. All learning uses only the
   operator's ratings and stays on this computer. *Your ratings*: **Export my ratings** (a JSON
   file through the Save dialog; the employer name is included unless Confidential mode is on,
   so the export is redacted like every other output) and **Forget my ratings**, a confirm that
   lets the operator choose what to forget (their ratings, their own sorting model, suggested
   weight changes), is permanent, needs RESET typed, and never touches roles, scores,
   applications or documents. The scoring prompt version is not a user setting (owner,
   D-SCORE-32): Version 4, which also reads lines from the current resume, is the default.
   `scoring.evaluate_version` stays as an internal, local-only setting for the bench and
   support; no page or route writes it. Online sends stop while the accepted disclosure differs
   from what is sent now; the only way to accept it again is the online model's own consent form
   (Connect with "I understand what gets sent"). There is no re-approve banner or Approve step
   (owner, D-SCORE-60).
4. **Privacy and access**. *Confidential mode*: a switch, "Hide <current employer> as <label>"
   (the employer is the one marked "This is my current employer" on Documents, D-PRIV-1; the
   label is the operator's, used consistently), a preview, and what it applies to (resumes, lists,
   exports). Backups keep the real data so a restore is complete. *Access from other devices*
   (§2.3): a switch; when on, a QR code that carries the one-time key link, "Scan with your
   phone's camera", "Only works on your own network", Copy address and Turn off, with the address
   and "The code includes a private key. Turn access off to make it stop working." behind Show
   details; it states that the change takes effect after Kestrel restarts (D-SEC-3). The QR code is
   drawn dark on white regardless of theme, the one color exception besides the window controls,
   because scanners need it. It is an SVG with a `viewBox` and no fixed width or height, with the
   four-module quiet zone the standard asks for, so CSS scales the whole code to its box (#133).
   *Connect an AI assistant (MCP)* (§4): see there.
5. **Your data**. *Backups*: where the data lives (the folder path, its size, Open folder),
   **Download a backup** (a timestamped zip through the Save dialog, with progress; "Last backup:
   ..."), **Restore from a file** (a confirm sheet that says Kestrel first saves a backup of
   what is there and replaces everything now in Kestrel except the settings only this computer
   may change (unless the person ticks the box that also restores the backup's AI and connection
   settings, after the sheet lists their values, D-SEC-11); afterwards "Restored from ...; earlier data saved as ..." with a count of any
   settings kept, files skipped or confirmations removed), and the Included (profile, roles and scores, applications, documents,
   settings) and Never included (online model keys, logs) lists. Beside the backup buttons, on this
   computer only, *Install ID*: the short form and Copy, the full value under Show details, as on
   About (D-INST-1). A restore keeps this computer's install ID, never the backup's. *Import past applications*
   (SPEC.md §5.6): choose a CSV, spreadsheet or Markdown file; columns named Company, Role, Date
   and Status match by themselves and others can be matched by hand; a review table with
   untickable rows; Add, then Undo removes just those rows; a sample file; nothing is added until
   the operator presses Add. *Your contacts*: the LinkedIn connections import (below).
   *Diagnostics* (D-UI-114): **Download a diagnostics file** (a zip through the Save dialog) made
   only when asked, containing the app version, the install ID (full value, in `summary.json`; D-INST-4), recent
   logs, settings (with no keys; keys are never in settings), health check results and the newest
   500 roles (title, organization, location, stage, the posting's site and scores, D-UI-205; titles
   and organizations withheld when confidential mode cannot be honored), and never the profile or
   resumes, online model keys, posting descriptions, full posting links or applications; Kestrel
   never sends it, and the text says to attach it to a
   message to support if the operator chooses. *Show details for support* (#214, D-PRIV-953 to
   D-PRIV-959): a switch, off by default (`ui.support_details`), that only this computer can
   change; it is left out of backups and the diagnostics file, and a restore keeps this
   computer's value. When on, a closed **Details for support** fold appears on a role's
   Evaluation tab and in the Runs page's run drawer. The fold shows IDs and states from a fixed
   list of fields, with **Copy** for exactly the lines shown: never posting, resume or profile
   text, prompts, model replies, error messages or keys. A value that fails its field's check
   reads "hidden", and Confidential mode applies. Its rows are served to this computer only
   (another device reads "Shown on this computer only."), and nothing is sent. A run's tasks and
   quarantine rows are matched to it by time, which the fold says; when run times cannot be
   trusted they read "hidden". *Danger zone*: **Restart setup** (walks through
   first-run setup again, keeping the profile, documents and roles: it reopens step 1 of
   onboarding with every form prefilled) and **Clear everything** (needs RESET typed, offers "keep
   my API keys" on by default, writes a backup zip beside the data home first and never deletes
   it, then with the app running pauses the worker, empties every table except
   `alembic_version` in one transaction, removes `profile.yml` and the seeded config, clears
   renders, prep packs, the reranker and the in-process caches, re-seeds the config, shipped
   sources and layouts, resumes the worker and lands on step 1; the model setup is kept because
   the models are still in Ollama).
6. **Preferences**. *What you're looking for* (D-UI-106): switches for Employment and for
   Consulting and contract work, at least one on; turning one off hides it everywhere and deletes
   nothing; with only one on the sidebar track switcher is hidden (D-UI-57). *Appearance*: Theme
   (Light, Dark, Match computer), Color scheme (§2.4), Your picture (D-UI-112), Scene with Manage
   scenes, Animate the scene, Seasonal touches with Manage touches (§2.5), Text size, Reduce
   motion (§2.4), Classic page loads (D-UI-220). *Region* (D-UI-109): country is United States and locked
   ("Kestrel supports the US only for now. More countries are coming."), currency US dollars,
   **Date format** (MM/DD/YYYY, MM/DD/YY, DD/MM/YYYY, DD/MM/YY, YYYY-MM-DD, or "Oct 23, 2026")
   and **Time** (12-hour or 24-hour), each with a live preview (`region.date_format`,
   `region.time_format`); every date and time the interface prints uses the shared display
   helper. Default choices preserve each screen's existing wording; nondefault choices replace
   absolute date and clock labels app-wide, including HTMX fragments. Relative ages remain words.
   Stored timestamps, form values, exports, filenames, and the operator's own resume text keep
   their original formats. *Notifications*
   (§6): "Tell me about" New roles worth a look, Follow-ups due, Run finished, Something needs
   attention; "Where": the bell (always on), Computer notifications, Play a sound (D-UI-95) with
   the sound choice (Chime, Soft click, Bell), a volume and a Play button, and Quiet hours
   (start and end; no pop-ups and no sounds, the bell still collects them, a night such as 9:00
   PM to 7:00 AM counts as one). The sound plays from the app with each delivered pop-up, never
   from the window, and the pop-ups are silent.

**Your avatar (D-UI-112).** Preferences > Appearance > Your picture offers a lettered initial
(the first name's first letter, the default), six drawn marks (bird, leaf, star, sun, mountain,
compass) and Upload a photo. It shows in the top right of every page and links to Profile. The
photo stays on this computer, is resized when stored, and never reaches a resume or any export.

**Connecting contacts (D-UI-115).** Settings > Your data > Your contacts is where the operator
imports their own LinkedIn connections file. It takes three steps shown as a strip, Choose file,
Review and Done, and works in two phases:

- *Phase 1, import and diff.* "How to get the file" explains the four steps (sign in to LinkedIn
  in a browser, Data privacy, Get a copy of your data, Connections; LinkedIn usually takes about
  10 minutes). Kestrel never signs in there and never scrapes. The operator chooses the file (or
  a sample file). Review shows the counts ("512 people"), the line "Email addresses in the file
  are not kept." (the email column is dropped at import and never stored), and company matches:
  each company name in the file matched to a company in Kestrel with a **Sure** or **Possible
  match** pill; a possible match has a Change select (similar companies, or Not a match). The
  people at companies Kestrel does not track are kept for later, and people with no company are
  counted. Nothing is stored until **Apply changes**. The stored fields are name, company, title
  and connected date. After import the card reads "512 contacts, imported Oct 12 · 61 at
  companies in your Pipeline" with **Import a newer file** and **Remove all contacts** (a confirm
  that deletes only the rows the connections import created, marked `contact.source` =
`linkedin_import`; public research contacts, roles and applications are untouched). Everything stays on this
  computer. After an import the card shows this exact line (D-UI-131): "Because you imported these connections from LinkedIn, their details may not be public. Kestrel keeps them on this computer only and never shares them."
- *Phase 2, re-import diff and history.* Importing a newer file compares it with the last one and
  shows "23 new", "4 changed jobs" and "2 not in this file", a Changed jobs table (name, before,
  now, "Kestrel will remember Sam used to work at Larkspur"), and for the people missing from the
  file a choice, **Keep them** or **Remove them**. Applying records each earlier employer so the
  person can be shown as someone who used to work there. The first import says there is nothing
  to compare yet.
- *Where it appears.* The company page's "People you know here" lists two kinds only, **works
  here now** and **used to work here** (from earlier imports), each with the import date. The
  warm-path finder of `SPEC-MODULES.md` §2.3 is limited to these. Paths through a shared investor
  and through a former employer shared with a decision maker are **deferred** (the private decision log,
  Deferred); the public wording says Kestrel reads only a file the operator downloads.

### 2.7 Error codes

Every error a person can see carries a short, stable code, such as `STA-006`, so a screenshot, a
log line and a help entry all point at the same thing (D-ERR-1).

- **One registry.** `kestrel/error_codes.py` is the only place a code is defined. Each entry has
  `code`, `area`, `title` (a short plain name for the table), `meaning` (one plain sentence: what
  happened), `fix` (one or two plain sentences: what the person can do) and `since` (the version
  it first appeared in). `get(code)` returns an entry and raises `KeyError` for an unknown code,
  so a code in use that is not registered fails loudly instead of showing a blank.
- **Format.** `AREA-NNN`: three upper-case letters, a hyphen, three digits. The areas are fixed:

  | Area | Covers |
  |---|---|
  | `STA` | Starting Kestrel |
  | `DAT` | Your data, backup and restore |
  | `MDL` | AI models |
  | `ONL` | Online models and consent |
  | `SRC` | Job sources and searches |
  | `RUN` | Runs and scoring |
  | `IMP` | Importing files |
  | `DOC` | Documents and PDFs |
  | `NET` | Other devices and access |
  | `MCP` | The MCP server |
  | `UPD` | Updates |
  | `CHK` | Health checks |
  | `APP` | Anything else |

- **Codes are permanent.** A code is never renumbered, reused or deleted. A code no longer used
  moves whole, with the date it was retired, from `_ALL` to `_RETIRED_ALL`
  (`_retired(_code(...), "YYYY-MM-DD")`), so an old stored row can still show it. Entries are
  listed one block per area, in the areas' order, and a branch appends only to the blocks of the
  areas it owns (D-ERR-4). An error that fits none of a branch's areas is listed in its report and
  coded by the orchestrator after the merge, never taken from another branch's area (D-ERR-8). Two guards hold this:
  - `tests/test_error_codes.py`, on one branch: the frozen `ISSUED` list (every code ever issued),
    `FROZEN_TITLES` (a code keeps its title, live or retired), `EVER_RETIRED`, and no code defined
    twice.
  - `scripts/error_code_base.py`, run by `scripts/check.py` with the static checks on every tier,
    across branches: it reads the registry and `ISSUED` at the branch's merge base with main (with
    `ast`, never by importing them) and fails if a code issued there is gone, has a new title or
    was un-retired, or if main's `ISSUED` is no longer, area by area, a prefix of the branch's
    (D-ERR-6). It needs the same base as the other diff guards, never skips, and fails when it
    cannot read the base commit. The branch's registry is checked by equality (D-ERR-9): with the
    entries of `_ALL` and `_RETIRED_ALL` emptied and docstrings dropped, the file must match the
    reviewed form held in the checker (`CANONICAL`, compared as `ast.dump`), and every entry must
    be a literal `_code(...)` with plain strings. Any other change to the registry's code fails;
    changing that code means changing `CANONICAL` too, and the checker is a protected path, so
    that needs a recorded decision (D-ERR-13). `ISSUED`, `FROZEN_TITLES` and `EVER_RETIRED` are
    each bound exactly once, never reached indirectly, and compared with the base. Both files are
    read as bytes and must be plain UTF-8 (no other encoding cookie, no BOM); nothing else in
    `kestrel/` may be named `error_codes` or `error_codes.<ext>`; and every code is ASCII
    `[A-Z]{3}-[0-9]{3}` with a known area (D-ERR-11). The base is the merge base with the 0.7.7
    integration branch when that ref exists, else with main (D-ERR-12). The check stops accidents,
    not deliberate edits that pass review (D-ERR-10).
- **Looking a code up.** `get(code)` is for a code in use: it returns a live entry and raises
  `KeyError` for anything else, so an unregistered code in new code fails loudly instead of
  showing a blank. `lookup(code)` is for a code read back from storage: it returns the live or
  retired entry, or None. A retired code renders exactly like a live one ("Code STA-003") and links
  to its row under "Retired codes" in the table, which keeps its title, meaning and retired date.
  Anything that is not a registered code renders no code line at all.
- **How a code shows.** Task B and later tasks add it to each surface. Small and plain under the
  main sentence ("Code STA-006"), and first in Show details. The main sentence stays a plain
  sentence and never gets shorter or vaguer because a code exists; technical detail stays under
  Show details (D-UI-130, D-DESK-3, D-SEC-1, D-SEC-7). A code is not a technical name, so it may
  sit outside Show details. On the startup card the "Code STA-006" line sits above the cause and
  does not count toward D-DESK-3's three cause lines, which keep their limit.
- **JSON, logs and diagnostics.** Task F adds a `"code"` field next to `error` or `detail` in
  JSON replies (the REST API, MCP, the local-only 403 and the LAN 401). Logs carry the code as a
  structured field, `error_code=`. Task F's diagnostics bundle lists in `summary.json` the codes
  seen recently, with counts. It reads only structured fields (the `[code]` line of a stored
  failure and the `error_code` field of a log record) and counts only registered codes; a
  code-shaped string anywhere in free text (a message, a hash such as SHA-256) is never counted.
  As built (D-ERR-981 to D-ERR-984): the field is added by one helper (`web.errors.json_error`,
  `coded`) where the sentence is chosen, so the sentence, status and headers are unchanged; the
  extension's API keeps its `error` word and `message` and gains `code`; the local-only 403 is
  plain text, so its code rides in the `X-Error-Code` header; the `/auth` page for a wrong key
  shows "Code NET-003" under its sentence; the update check's "Couldn't reach" answer shows
  "Code UPD-001". Each coded refusal writes one `coded_refusal` log line holding only the code and
  the matched route's template, at most once a minute per code and route. `summary.json`
  `codes_seen` covers 14 days and lists up to 50 codes with a count and the last time seen,
  from log records, stored task failures and source runs.
- **Stored failures.** A stored failure keeps the sentence, then an optional code line, then the
  detail: `sentence`, `\n[code] MDL-003`, `\n[detail] ...`. Task C makes `failure_record` write
  the code line, and makes sure the sentence it writes never contains a line break, so text inside
  a sentence (an authored message that quotes a name) can never form a code line. Reading is part
  of the contract and is in place now: `shown_failure` returns
  only the sentence, and `shown_code` returns the code only when it sits before `[detail]` and is
  registered (`lookup`), so a `[code]` line inside an exception's text can never pose as one. A
  row with no code line shows no code, never a guessed one. Task D gives `UserFacingError` a
  `code: str | None`, set by each subclass.
- **Text rules.** Every title, meaning and fix is plain American English with no em dash, and
  never holds a file path or file name, a key, a web, email or network address (a fix names the
  page or button to use, never a URL), an organization name, exception text, a Python class name
  or Markdown and HTML markup (D-SEC-4, D-UI-263, D-UI-268).
- **Generated tables, never hand-copied.** `scripts/error_codes_table.py` writes
  `docs/guide/error-codes.md`: one table per area (Code, What happened, What to do) and a
  "Retired codes" table, with one anchor per code from `anchor(code)`, the code in lower case
  (`<a id="sta-006"></a>`). A test regenerates it in memory and fails if the committed file
  differs. Task G adds an "Error codes" article to the in-app Help page, built from the registry
  with the same `anchor(code)`, and links each shown code to its entry. The help site publishes
  the same Markdown.

Rollout (0.7.7, #174): task A lands the registry, the guard tests, the table, the reading side of
stored codes (`shown_failure`, `shown_code`) and this section, seeded with the six startup codes
(`STA-001` to `STA-006`). Tasks B to G each wire their own surfaces; until a surface is wired it
shows no code, never a wrong one.

Authored error classes (#174 slice 20, D-ERR-992): every `UserFacingError` subclass sets its own
`code`; the online-mode refusal is ONL-007, the out-of-credit hold ONL-002 and the key-write
refusal ONL-009 (D-ERR-38101). `tests/test_user_facing_codes.py` holds it. The sentence stays
Kestrel's own fixed words; a class that names an action or a file in its message is a bug (the
busy setup step says "Another setup step is still running" and logs the name).

---

## 3. REST API

Everything the UI does is available under `/api`. JSON in, JSON out. The generated API pages
(`/docs`, `/redoc`, `/openapi.json`) are not served (D-SEC-10). The UI is a consumer of this API,
not a privileged path, so the CLI, MCP server, and
extension all have full capability.

Two endpoints that are easy to miss because they serve other components rather than the UI:

- **`POST /api/opportunities/lookup`** — body `{"urls": [...]}`, returns for each known URL its
  id, score, verdict, pursuit status, and ghost score. This is what powers the browser
  extension's seen-badge.
- **`POST /api/focus`** — brings the existing window forward. Called by a second launch that
  found the mutex already held.

Resource groups: `/api/opportunities`, `/api/evaluations`, `/api/pursuits`, `/api/orgs`,
`/api/contacts`, `/api/documents`, `/api/renders`, `/api/stories`, `/api/offers`,
`/api/sources`, `/api/runs`, `/api/tasks`, `/api/settings`, `/api/learning`, `/api/analytics`,
`/api/stats`, `/api/notifications`, `/api/diagnostics`, `/health`. The overhaul adds no operation
that is UI-only: the contacts import and its diff, the model check task, the near-floor margin,
the scene and touch settings, and the diagnostics download are all reachable here as well
(D-UI-129).

**`GET /api/pursuits`** (D-IMPORT-10) lists the person's applications, read only, so a script
can bring an outside tracker (a spreadsheet, an Obsidian table) up to date by ID. Each row:
`id` (the Kestrel ID of `SPEC.md` 5.6, the same value the applications export carries), `track`,
`role`, `company`, `source` (the board an applied-history import recorded, else the source name),
`applied_at` (a date), `status` and `last_change` (the latest of the last activity, the applied
date and the newest status event). Query parameters: `track`, `status`, `since` (an ISO date or
time, kept when the last change is at or after it; anything else is a 400 naming the parameter),
`limit` (default 100, at most 500) and `cursor` (the previous page's `next_cursor`, null on the
last page). The shared key is required off this computer, as for every `/api` route.
Confidential mode redacts the current employer as `/api/opportunities` does, and an application on
a source whose terms forbid passing postings on is read from the same role's copy on another board
or left out, as in the applications export. It sends nothing anywhere and has no write method; the
only write a first call can make is the install's ID salt.

Conventions: cursor pagination on collections; filters as query parameters mirroring the UI;
`POST /api/opportunities/ingest` accepting either a URL or raw text plus metadata; long
operations return a task id and a poll URL rather than blocking; every mutating endpoint is
idempotent where it reasonably can be.

---

## 4. MCP server

Exposes the pipeline to the operator's existing Claude and Cowork sessions, mirroring the
`copilot-mcp` pattern already running on their Mac Mini.

**Transport:** `fastmcp` over SSE, on a **distinct, configurable port** (default 9110).
The operator has been bitten before by two MCP servers sharing a port and one silently serving
the other's tools; the port must be unique and preflight must verify it is free.

**Construction:** `FastMCP(name, transport_security=TransportSecuritySettings(
enable_dns_rebinding_protection=False))` when exposed beyond loopback. FastMCP fixes its
allowed-hosts list at construction time, so setting `host` afterward does not widen it and a
forwarded Host header returns `421 Invalid host header` from uvicorn, not from any proxy.

**Lifecycle:** starts with the app, stops with it, toggleable in settings. Disabled by default.
The switch is on Settings > Privacy and access, in the card titled **Connect an AI assistant (MCP)**
(D-MCP-1, D-UI-113): on or off, the port, the address to paste
into an MCP client (`http://127.0.0.1:<port>/sse`, plus the LAN address under `bind_all`), and,
with `bind_all` on, the note that another device needs the shared secret. It writes the
`mcp.enabled` setting row and starts or stops the server at once in the running app, with the
same Host/Origin pinning and shared-secret rule; a busy port is refused with a reason. A server
that stopped on its own, or could not start at all, reads "On, stopped: <reason>" with Start
again. **Kestrel always starts, whatever happens to MCP (#130):** a saved switch plus a server that
cannot load (a missing package, a bad install, any exception) never stops the app from
opening. The start is guarded at the lifespan call site and inside `kestrel.mcp.runtime.start`; the
failure is logged with context (`mcp_start_failed`), the panel gives a plain reason with no
exception class name, and the technical text sits under Show details (D-UI-242). **Self-heal
(D-MCP-4):** when the start at launch fails, Kestrel turns the saved switch off and the card says
"MCP was turned off because it could not start: <plain reason>. Turn it on again to retry." until
the person turns it on again, so the next launch is clean. The loopback
address is labeled "this computer only". With LAN access off, the card says "To connect from
another device, turn on LAN access in Settings" with a link. With LAN access on, both addresses
show in the card, each labeled and with its own Copy button; the network address is the real
(Wi-Fi or Ethernet) adapter, chosen by `kestrel.web.auth.lan_host_ip`: the default-route adapter
when it is real, else the one real adapter, never a VPN, tunnel, WSL, Hyper-V, Docker or VirtualBox
adapter or a link-local address; when it cannot tell, the card says "Could not tell which network
address to use." and shows no guess. A process
that cannot host it says "Restart Kestrel to apply".

**The card's wording (D-UI-113).** Title "Connect an AI assistant (MCP)", with an On pill and the
switch, and the line "Lets an AI app on this computer, such as Claude Desktop, read your roles and
applications." When on, it shows "Address to paste into the assistant" with Copy, and two short
lists. "It can": read roles, applications, stories and companies; add a role from a link; run a search
or score a role; move an application to a new stage; add a note.
"Through Kestrel, it can't": apply for you; send email; message anyone. Beneath them, always
visible and with a warning icon, exactly this text: **"The assistant is a separate app with its
own rules. What it reads from Kestrel may go to its online service, and it may be able to send
email or messages on its own. Kestrel can't control that."** Helper lines: "The assistant may use
the cloud." and "Turn it on, copy the address, and paste it into the assistant's MCP settings.
Then restart the assistant." and "It never applies, emails or messages anyone for you. Turn it
off to cut the connection." Behind Show details: Change port (1024 to 65535, "Use a number from
1024 to 65535." otherwise). The "It can" list matches the tool set below and must be kept in step with it.

**Claude Code (local review, D-MCP-40518 amended by D-HOSTED-40521).** The optional
assistant connection lives in Privacy and access. Show the notice before the switch.
Only on this computer and for a running, enabled server at its configured port, show
how to connect from the user's own Claude Code session using local scope and SSE.
Check the tool list there. The user chooses what to ask Claude Code and can remove
the connection. Kestrel does not run the commands or collect credentials.

**Read tools**

| Tool | Purpose |
|---|---|
| `list_opportunities` | Filter by track, stage, verdict, score, date. Returns summaries. |
| `get_opportunity` | Full record with its latest evaluation. |
| `search_opportunities` | Semantic search over descriptions using the embedding index. |
| `get_shortlist` | Everything at `apply`/`pursue` awaiting action, ranked. |
| `get_pursuits` | Pipeline with statuses and next actions. |
| `get_org` | Organization with accumulated signals, research, and contacts. |
| `get_story_bank` | Canonical stories with themes and coverage gaps. |
| `get_comp_intel` | Comp corpus query by title, geography, size, **with sample size**. |
| `get_analytics` | Funnel and conversion summary. |
| `get_run_status` | Live progress of the active run. |

**Action tools** (deliberately few, and none of them external)

| Tool | Purpose |
|---|---|
| `ingest_opportunity` | Add a URL or pasted text to the pipeline. |
| `trigger_scan` | Run a named source now. |
| `trigger_evaluation` | Force re-evaluation of an opportunity. |
| `set_pursuit_status` | Move a pursuit, writing a `status_event`. |
| `add_note` | Append to a pursuit's notes. |

**No MCP tool sends anything externally, submits anything, or generates a final document
without the operator seeing it.** The boundary in `SPEC.md` §0.6 applies identically here.

Verification, learned from the operator's prior experience: an SSE endpoint returning 200 is
**not** proof it is the right server. Confirm via an MCP `tools/list` that the expected tool
names come back.

---

## 5. Browser extension

Manifest V3, Chrome and Edge. Talks to the local API at the port from `runtime.json`, falling
back to a port configured in the extension options.

**Capture.** A toolbar button and a right-click context item send the current page URL plus its
extracted readable text to `POST /api/opportunities/ingest`. Works on any site, including ones
with no API adapter and ones behind a login the operator is already viewing. **The extension
reads the page the operator is already looking at; it does not crawl, does not navigate, and
does not act.**

**Seen-badge.** On supported job boards, the content script collects the visible posting URLs
and asks `POST /api/opportunities/lookup` which are already known. Each known posting gets a
small inline badge showing its score and status: already evaluated 4.2, already applied, passed
because comp below floor, flagged as a likely ghost job.

This is quietly the most useful feature in the whole application. It puts the system's judgment
directly into the moment of browsing, which is where the operator actually loses time.

**Open in Kestrel (owner, item 74: "Always open in the app; never a tab").** Every button in the
extension that opens one of Kestrel's pages (the popup's Open in Kestrel and Open Kestrel, the
options page's Help) asks the running app to show its own window on that page, with
`POST /api/extension/open {"path": "/x"}` under the same connection key as every other extension
route. The path is Kestrel's own, `/x` only, never `//host`. The desktop shell shows the window
(unhiding the app on macOS) and loads the page in it. The extension never opens a browser tab for
these. With no app window to show (Kestrel not running, or the headless `kestrel serve`), it says
"Open Kestrel on this computer, then try again." and opens nothing.

**Options page:** API port and shared secret, which boards to badge, badge style.

**Privacy:** the extension talks only to `127.0.0.1` (or the configured LAN host). It sends
nothing anywhere else. It requests the narrowest host permissions that work, and the README says
exactly what it transmits and to where.

---

## 6. Notifications

Multi-hour runs mean the operator is not watching. Notification quality determines whether the
system is useful or ignored.

**Channels:** a desktop pop-up (default on): Windows toast via `win11toast`, macOS banner posted
as Kestrel.app through `UNUserNotificationCenter` in the packaged app (the `osascript` path from
source, or when the native call fails; D-NOTIFY-630), Linux `notify-send`. Optional `ntfy` topic
webhook for phone push, optional generic webhook. A Mac banner is local only, silent, and carries
exactly the title and body of the notification. If the person turns Kestrel's notifications off
in System Settings, nothing is shown and the osascript path is not used in its place.

**Events, each individually toggleable:**

| Event | Default |
|---|---|
| Run finished, with a summary count (one per run) | on |
| A run finished with roles that need another try: one warning, "Run finished: N roles need another try", that opens Needs another try; a role that fails again on a later run is not announced again (#110) | on |
| New roles worth a look: one alert per run for the roles that were new in that run and rated Your call, Good fit or Strong ("Not a fit" never counts): "1 new role worth a look: <title> at <company>" or "N new roles worth a look (K strong)", opening the role or the Pipeline's New today filter; a role rated again later is not announced again (#111) | on |
| A shortlisted opportunity went `closed` | on |
| A pursuit next-action is due today | on |
| A pursuit has had no response past the ghosting threshold | on |
| A source auto-disabled after three failures | on |
| Quarantine count crossed a threshold | on |
| Reranker met its promotion criteria and is awaiting approval | on |
| Calibration is available with enough new labels | on |
| Drift detected, reranker demoted | on |
| A newer Kestrel version exists (once per version, §1.5) | on |
| Online model credit is low (the amber status, §2) | on |
| A model check is suggested (after a new model, every 30 ratings, a model update) | on |
| Every individual scored item | off, and it must stay off by default |

**Settings groups (D-UI-94).** Settings > Preferences > Notifications shows four groups, each a
set of the kinds above: *New roles worth a look* (a new role rated Your call or better; the stored
keys are unchanged from when it was named New strong matches),
*Follow-ups due* (next action due today, no response past the ghosting threshold),
*Run finished*, and *Something needs attention* (a source auto-disabled, roles that need another
try after a run, quarantine count, a
shortlisted role closed, the reranker awaiting approval or demoted, calibration available, low
credit, a newer version, a suggested model check). Individual kinds stay individually
toggleable: the bell's menu has "Turn off this kind" (below).

**The bell and its panel (D-UI-94).** The bell opens a panel that drops and scales in from the
bell (nothing appears without motion). The bell shows the count of **unread** items only and
wiggles when a new one arrives; the new item drops into the list. Tabs: **All**, **Needs
attention** (with a count) and **Dismissed**. Items are grouped Today, Yesterday and Earlier, each
with an unread dot, a track label whenever both tracks are enabled (every kind appears for both
tracks), a plain relative time (not a raw timestamp), a human severity (never a raw severity
word; an info item shows a small round "i" named Info and a success item a small round check named Complete, each instead of a word), and one context action chosen by kind (for example Go to results or View run details for a
finished scan, Go to job detail for a recorded application, Draft follow-up for a due follow-up,
opening its draft dialog on Applications).
A problem that is not yet fixed carries an **Unresolved** badge and stays in Needs attention until
it is resolved; resolving is automatic when the underlying condition clears (a source healthy
again, a quarantine row scored, credit restored). The overflow menu is context-aware per kind and
always includes Mark as read or unread, Dismiss (the item slides to Dismissed, and Restore
returns it) and Turn off this kind. **Dismissed items are deleted after 30 days.** The panel's
footer says so. Notification rows gain `dismissed_at`, `resolved_at` and `track` columns for this
(`SPEC.md` §4.6 area; the private decision log D-UI-94); a dismissal never deletes the underlying event.

**Sound (D-UI-95, D-REL-7).** The sound is Kestrel's own and never the operating system's. It
is **on by default with Chime**; the operator can turn it off, pick another sound (Chime, Soft
click, Bell), set a volume and press Play to hear it. Kestrel synthesizes the three sounds itself
(a small WAV rendered once per sound and volume and kept in its cache folder, so they work
offline) and the **app process** plays it, not the window: it plays exactly when the delivery
cycle delivers a notification, once, with its pop-up (the sound does not depend on the Computer
notifications switch), so it is never more than once a minute (the batching rule below), never
for a kind the operator turned off, and it plays just the same with the window closed to the
tray or hidden by a quiet start. Play in Settings goes through the same path, so a preview
and an alert are the same sound; it works only on the computer running Kestrel (a phone using
LAN access is told so), and a press while a sound is still playing is ignored. **The pop-ups themselves are silent** (the Windows toast carries
`audio silent`, the Linux `notify-send` call carries the freedesktop hint
`suppress-sound=true`, and the macOS notification names no sound), so on this computer the
only sound is Kestrel's, and turning Play a sound off silences an alert there. Limits: a phone
push (ntfy) uses the phone's own notification settings, and some Linux notification services
may ignore the request for silence. **Quiet hours** (a start and
an end, for example 9:00 PM to 7:00 AM, treated as one night) hold back pop-ups and sounds
together: the cycle delivers nothing inside the window, the held items stay pending, and the
first cycle after it sends them as the one usual summary with one sound. The bell still collects
every item, and scheduled runs still happen.

**Batching:** never more than one notification per minute. Overflow collapses into a single
summary. A tool that pings forty times during a run gets muted permanently, and then none of the
useful notifications land either.

---

## 7. CLI

`kestrel <command>` via typer. For debugging, automation, and the build agent's verification
gates. The application is the product; this is the service entrance.

| Command | Purpose |
|---|---|
| `doctor` | Full preflight as a text report. Non-zero exit on a blocking failure. |
| `models build` | Create the derived `num_ctx` models from the Modelfiles. |
| `scan [--source NAME] [--track T] [--all]` | Run ingestion. |
| `run [--tier N] [--track T] [--limit N]` | Process the queue. |
| `evaluate <id>` | Force a single evaluation. |
| `render <id>` | Produce a tailored document. |
| `research <org>` | Run company research. |
| `calibrate` | Recompute weight proposals from labels. |
| `train` | Train and evaluate the reranker, reporting promotion criteria. |
| `bench --models a,b [--prompt-version v]` | The benchmark harness, the same code the Model check page queues as a background task (§2.1 `/bench`). `--models` is required; `--prompt-version` is optional. |
| `export [--format csv\|json] [--track T]` | Dump the pipeline. |
| `backup [--out PATH]` | Timestamped zip of database, config, and documents. |
| `restore <PATH>` | Restore from a backup. |
| `serve [--headless]` | Start the API and worker without the desktop window. |
| `worker` | Start the worker alone. |
| `mcp` | Start the MCP server alone. |

Every command works against the same `%LOCALAPPDATA%\Kestrel` data directory the application
uses, so CLI and GUI are never looking at different databases.

**Nothing the operator needs may be reachable only from here (D-UI-129).** Every command above has
a button in the app or exists only for debugging and the build gates. A feature that exists only as
a CLI command is a bug in the app, never a reason to rewrite this spec to say the app does not do
it (that is how D-DRIFT-6 let the benchmark Run button stay a no-op; D-DRIFT-11 reverses it). The
interface carries no command text outside Show details, and a guard test enforces it (§2.4).
