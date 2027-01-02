# Every call Kestrel makes

The source for the website's outbound-calls page (D-REL-3, owner 2026-10-30: "I do not want a
potential hidden call that gets listed as a problem by the public"). From a code audit on
2026-10-30. `tests/test_outbound_inventory.py` keeps it true: every web address in the shipped
code (`kestrel/`) must be in the host index at the end of this file with its kind, and every
host listed there must still be in the code.

Kestrel has no account, no analytics, no telemetry and no crash reporting. Its own pages load
nothing from other sites: fonts, htmx and Alpine ship with the app, and every page script talks
only to Kestrel's own server on this computer.

## Calls Kestrel makes

### Job sources (all off until the person turns one on or presses Start searching)

| Purpose | Destination | Sent |
|---|---|---|
| Indeed and Glassdoor searches (through the JobSpy library) | `apis.indeed.com`, `www.glassdoor.com` | Search words, place and filters from the person's profile |
| ZipRecruiter and Google Jobs (only if the person ticks them) | `www.ziprecruiter.com`, `www.google.com` | The same |
| Company job boards: Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Rippling, ADP, Paylocity, Workable, Recruitee, Teamtailor, Personio, Breezy HR, Jobvite | Each system's public job board for that company | The board's name only |
| Find a board from a company name (on a click) | The board hosts above, up to 12 guesses | A name derived from what the person typed |
| Follow a Greenhouse short link found in a posting | `grnh.se`, one request, redirects off | Nothing but the request (at most 20 a run) |
| A careers page, job feed or portfolio page the person pastes | That site | Nothing but the request (private network addresses are refused) |
| USAJobs | `data.usajobs.gov` | Search words, place, the person's own key, and the email the person entered (USAJobs requires it) |
| Adzuna | `api.adzuna.com` | Search words, place, the person's own app ID and key |
| RemoteRocketship (the person's paid key) | `www.remoterocketship.com` | The key, target titles and on-site metro names; then the employer pages it returns |
| Himalayas | `himalayas.app` | Country (US) and a search word |
| We Work Remotely | `weworkremotely.com` | Nothing (a public feed) |
| Arbeitnow | `www.arbeitnow.com` | The page number |
| Jobicy | `jobicy.com` | The count and cursor (a public feed) |
| 4 Day Week (`fourdayweek`) | `4dayweek.io` | The page number and any filter or search word the person set (a public API) |
| Hacker News, Who is hiring? (`hn_hiring`) | `hacker-news.firebaseio.com` | Item numbers (a public API) |
| Remotive | `remotive.com` | The job count limit (a public feed); at most 4 fetches a local day, counted in the database |
| SAM.gov and SEC EDGAR (consulting track) | `api.sam.gov`, `efts.sec.gov`, `www.sec.gov` | Codes or search phrases; SEC requires a contact email in the request |

Every request Kestrel sends itself carries Kestrel's own User-Agent and is rate-limited per site.
robots.txt, stated plainly (owner, 2026-10-30: "We just need to be transparent"; corrected from a
code audit the same day, which found more than the two exceptions first written here):

- **Checked before reading:** Workable, Recruitee, Teamtailor, Personio, Breezy HR, Jobvite, Himalayas, We
  Work Remotely, Arbeitnow, Jobicy, 4 Day Week, USAJobs, a careers page or job feed the person pastes, a role
  added by its address, the "is it still open" re-check of saved roles, a company's own site read
  for research, and portfolio pages. A disallow stops the read.
- **Not checked:** the public job-board APIs of Greenhouse, Lever, Ashby, Workday, SmartRecruiters,
  Rippling, ADP and Paylocity (each company's own public board, read through the address the
  system publishes for it); the keyed APIs of Adzuna (its robots.txt disallows crawlers; Kestrel
  makes the keyed search its API terms allow for a personal job search, D-SRC-16),
  RemoteRocketship (its robots.txt disallows `/api`; the keyed call is what its paid plan sells,
  D-SRC-14), Remotive (its robots.txt disallows `/api/*` as a crawler rule, but Remotive publishes
  its API for scripts and its legal notice sets the terms, so this one documented API is read
  without a robots check and held to the 4-fetches-a-day it advises, counted in the database;
  never its pages; a named exception, D-SRC-15), the official Hacker News API (its robots.txt allows
  only `.json` addresses through a wildcard the in-client check cannot read, so Kestrel requests only
  `.json` addresses and never a news.ycombinator.com page) and SAM.gov; SEC EDGAR (its own fair-access rules: a contact in the
  User-Agent and at most 10 requests a second); RSS or Atom feeds the person adds; and a
  Greenhouse short link (`grnh.se`), followed one hop to learn which board it points at.
- **Indeed and Glassdoor** go through the JobSpy library, which sends its own headers (it presents
  itself as a web browser, and as Indeed's phone app) and does not check robots.txt.

### AI providers

Account actions send no job or resume. Sending work to an online model requires approval.

| Purpose | Destination | Sent |
|---|---|---|
| Continue with Claude | Installed Claude Code and the user's browser | Each new connection requests the installed client's browser login with Anthropic, even when the client already has a session. Kestrel checks subscription status and derives a local account identifier from the reported email and organization. No job or resume is sent during login. Kestrel does not read Claude credentials. |
| Claude plan online steps (private review) | Installed Claude Code, which communicates with Anthropic | Kestrel checks the account again and gives the client the approved messages and output schema over standard input. The model and fixed options are command arguments. Claude Code may add the operating system version and working directory path to requests. The independent reviewer observed both with version 2.1.358. Replacing the default system prompt does not establish that this metadata is absent. Login, status and inference each use private system scratch space outside the usual profile directories. The status check immediately before inference shares its directory. Kestrel refuses to fall back to user temp settings. No API key fallback. The normal online disclosure, privacy checks and deeper-read confirmation apply. Plan limits and charges may apply. |
| ChatGPT sign-in and sign-out | `auth.openai.com` | When you start sign-in, the browser sends a device identifier, requested permissions and authorization details. A deliberate retry after an identity-only grant asks the provider to show consent again. Kestrel checks identity, exchanges a one-time code, renews credentials when needed and requests revocation on sign-out. |
| ChatGPT model list | `api.openai.com` | Your plan access token when you finish sign-in, choose Load models or Reload models, or explicitly switch all online steps to ChatGPT. No job or resume content. |
| Online steps on a ChatGPT plan | `api.openai.com` | The plan access token and the approved information for each step. The same saved approval and online controls apply. Deeper reads require separate confirmation for this account. These requests use your Codex allowance and may use credits. |
| Model calls with a key | `openrouter.ai`, `api.openmodel.ai`, `api.anthropic.com`, `api.openai.com`, or a service address the person enters | What the approval screen lists for that step and the person's key. Only while online models are in use: switched on, the disclosure ticked as it reads now, and On this computer not chosen. Work already queued for an online model waits in the queue otherwise. A deeper read the person confirms for one role carries its own confirmation |
| Key check and model list | The same | The key only: the key check when it is saved; Settings > Online models' Test (the key check and model list) only while online models are in use; the model list when a picker opens, held about a day, only while online models are in use (switched on, the disclosure ticked, the run card not on Local) |
| OpenCode Go (local review) | `opencode.ai` | Go key and Kestrel version for access and model checks. A fresh model check precedes each score. Chat adds a random session ID for one conversation and the information approved for that step. A repair of that conversation uses the same ID. Retention varies by model. OpenCode can bill the workspace balance beyond plan limits if Use balance is on. |
| OpenRouter balance | `openrouter.ai` | The key only, about every 5 minutes, only while online models are in use with OpenRouter |

Embeddings never go online; they run inside Kestrel.

### Updates

| Purpose | Destination | When and what |
|---|---|---|
| Check for a new version | `kestrelapp.co/latest.json` | About a minute after launch, then daily; on by default, switch in Settings. Sends no ID, version or personal data; never downloads anything |

### Other

| Purpose | Destination | When and what |
|---|---|---|
| Re-check that saved roles are still open | Each role's own posting page | Every 3 days for shortlisted and applied roles; nothing but the request |
| Company research | The company's own site (up to 6 public pages), SEC EDGAR | When a company page is opened with a local model, then weekly; on research clicks |
| Add a role found elsewhere | The pasted address | On the click, one page |
| Phone notifications | `ntfy.sh` or a webhook the person sets | Only if set in the config file (off by default, no screen for it yet); notification text, redacted in Confidential mode |
| Setup check | The person's enabled job boards | On the Setup "verify" button |
| Name lookup for the Local AI connection check | `ollama.com`, `registry.ollama.ai`, `ollama.ai` (name lookup only) | Only when the health check sees Ollama connected to a public address, so it can tell Ollama's own services from anything else; sends no data and times out after 2 seconds |

## What stays on the computer

- The local AI: Ollama at `127.0.0.1:11434` (the address can be changed; then it is wherever the
  person points it).
- A model server on the person's own network (Models > On your network): Kestrel sends it the
  same prompts it would send the local AI, and Test connection asks it for its model list. The
  address is classified by where it points; an address on the internet is an online service and
  is refused there (D-LLM-15).
- Kestrel's own server on `127.0.0.1`, which the window, the browser extension and the page-timing
  record talk to.
- The MCP server and LAN access are off by default and accept incoming connections.
  If you connect Claude Code, that app may send what it reads to Anthropic and can change
  your lists. Kestrel's online scoring switch does not control the assistant connection.

## Local AI and Ollama

**What Kestrel does.** Kestrel runs the local AI through Ollama on this computer. It sends the model a prompt and reads text back. It gives the model no tools, no web access and no files. Every answer is checked against a fixed format.

**What Kestrel cannot control.** Ollama is a separate program. Its own settings decide whether it checks for updates, uses its cloud models, or listens beyond this computer. If you point Kestrel at an Ollama on another machine, or use a custom or cloud-hosted model, your text goes there. Models are files made by other people: Kestrel tests that they run and answer in the right format, but it cannot inspect how they were trained.

**How to keep it local.** Keep Ollama on this computer. Turn off Ollama's cloud models in its settings. For certainty, block Ollama's internet access in your firewall once your models are downloaded. Kestrel keeps working, because it talks to Ollama on this computer.

## Links that open only when clicked

Kestrel's site, the source repository and its changelog, the donation page, the projects Kestrel
builds on, the key sign-up pages (USAJobs, Adzuna, OpenRouter, OpenModel, Anthropic, OpenAI), the
providers' privacy pages, Ollama's download page, SAM.gov, the "Suggest a board" page, the
browser extension's Chrome Web Store and Firefox Add-ons listings, and each role's posting and
company site.

## Outside Kestrel's code

- The window engine: WebView2 on Windows, WKWebView on macOS, WebKitGTK on Linux. Kestrel loads only
  its own local address; the engine's own background traffic belongs to the operating system.
- PDF rendering drives the Edge or Chrome already installed, with the document set directly (no
  page is loaded from the web); the browser's own background traffic is outside Kestrel.
- Ollama downloads the models the person chooses from its own servers.
- JobSpy (Indeed, Glassdoor) sends its own request headers, not Kestrel's.

## Build time only (never from an installed app)

The installer build downloads the bundled embedding model (Hugging Face, hash-checked), packaging
tools, and a code-signing timestamp.

## Host index

Kinds: **call** (Kestrel connects to it), **link** (opens only when the person clicks), **local**
(stays on the computer or the person's own network), **reference** (text only: a comment, a
license, an example or an XML namespace; never contacted), **build** (used only when building the
installer). `{*}` stands for a part that comes from the person, a posting or a setting.

- `127.0.0.1`: local. Kestrel's own server.
- `127.0.0.1:11434`: local. Ollama, the local AI.
- `192.168.1.20:8000`: reference. An example address shown in the Models > On your network form.
- `addons.mozilla.org`: link. The Kestrel Capture listing on Firefox Add-ons, opened in the person's browser only when they click Get it for Firefox in Settings > Browser extension. Kestrel itself sends nothing and makes no request to it; the browser sends its normal page request.
- `aka.ms`: reference. A license notice.
- `alpinejs.dev`: reference. Text inside the bundled Alpine library.
- `api.adzuna.com`: call. Adzuna search, the person's own key.
- `api.anthropic.com`: call. Anthropic models, after approval.
- `api.ashbyhq.com`: call. Ashby company boards.
- `api.example.com`: reference. A placeholder shown in Settings.
- `api.lever.co`: call. Lever company boards.
- `api.openai.com`: call. ChatGPT plan catalog on request and OpenAI models after approval.
- `auth.openai.com`: call. ChatGPT account sign-in, signing keys, token exchange, renewal and revocation.
- `chatgpt.com`: link. ChatGPT usage settings.
- `opencode.ai`: call. Go membership, model list and chat. The key console and privacy links open in the browser only when clicked. Local review only.
- `api.openmodel.ai`: call. OpenModel models, after approval.
- `api.rippling.com`: call. Rippling company boards.
- `api.sam.gov`: call. SAM.gov, consulting track, the person's own key.
- `api.smartrecruiters.com`: call. SmartRecruiters company boards.
- `apply.workable.com`: call. Workable company boards.
- `boards-api.greenhouse.io`: call. Greenhouse company boards.
- `careers.example.com`: reference. An example address.
- `chromewebstore.google.com`: link. The Kestrel Capture listing on the Chrome Web Store, opened in the person's browser only when they click Get it for Chrome in Settings > Browser extension. Kestrel itself sends nothing and makes no request to it; the browser sends its normal page request.
- `console.openmodel.ai`: link. OpenModel key page.
- `data.usajobs.gov`: call. USAJobs search, the person's own key.
- `developer.adzuna.com`: link. Adzuna key sign-up.
- `developer.usajobs.gov`: link. USAJobs key sign-up.
- `docs.astral.sh`: reference. Help text in the setup check.
- `docs.ollama.com`: link. Ollama's FAQ, a source under Show details in Ollama speed settings.
- `docs.openmodel.ai`: reference. A code comment.
- `docs.python.org`: reference. A license notice.
- `efts.sec.gov`: call. SEC EDGAR search, consulting track and company research.
- `en.wikipedia.org`: reference. The source note of the country list.
- `example-capital.com`: reference. An example address.
- `example.com`: reference. Example addresses and the default contact placeholder.
- `github.com`: link. The source repository, the projects Kestrel builds on, "Suggest a board".
- `himalayas.app`: call. Himalayas remote jobs.
- `huggingface.co`: build. The bundled embedding model, fetched when the installer is built.
- `kestrelapp.co`: call. The daily update check (and links to the download page).
- `ko-fi.com`: link. The donation page.
- `learn.microsoft.com`: link. Microsoft's setx page, a source under Show details in Ollama speed settings.
- `ntfy.sh`: call. Phone notifications, only if set in the config file.
- `ollama.com`: link. Ollama's download page (the command-line setup can also run Ollama's install script, after asking).
- `openrouter.ai`: call. OpenRouter models and balance, after approval (and its key page link).
- `code.claude.com`: link. Official Claude Code setup instructions when the installed client cannot be found.
- `platform.claude.com`: link. Anthropic key page.
- `platform.openai.com`: link. OpenAI key page.
- `recruiting.paylocity.com`: call. Paylocity company boards.
- `sam.gov`: link. SAM.gov key sign-up.
- `schemas.openxmlformats.org`: reference. An XML namespace in the Excel reader.
- `scripts.sil.org`: reference. The font license.
- `ss64.com`: link. The launchctl reference, a source under Show details in Ollama speed settings.
- `teamtailor.com`: reference. An XML namespace in the Teamtailor reader.
- `weworkremotely.com`: call. We Work Remotely's public feed.
- `workforcenow.adp.com`: call. ADP company boards.
- `www.anthropic.com`: link. Anthropic's privacy policy.
- `www.apple.com`: reference. A macOS settings-file format name.
- `www.arbeitnow.com`: call. The Arbeitnow job board.
- `jobicy.com`: call. The Jobicy remote jobs feed.
- `4dayweek.io`: call. The 4 Day Week public jobs API.
- `hacker-news.firebaseio.com`: call. The official Hacker News API, for the monthly Who is hiring? thread.
- `news.ycombinator.com`: link. The thread comment's own page, shown as the role's link (never requested by Kestrel).
- `app.jobvite.com`: call. Jobvite company job feeds (XML).
- `jobs.jobvite.com`: call. Jobvite company board pages, read once for the feed's company id.
- `remotive.com`: call. The Remotive remote jobs API (a named robots.txt exception, 4 fetches a day).
- `www.freedesktop.org`: link. The systemd pages, sources under Show details in Ollama speed settings.
- `www.linkedin.com`: reference. A code comment (LinkedIn is never searched).
- `www.openmodel.ai`: link. OpenModel's privacy policy.
- `www.remoterocketship.com`: call. RemoteRocketship, the person's paid key.
- `www.sec.gov`: call. SEC EDGAR filings.
- `www.w3.org`: reference. An SVG namespace.
- `www2.census.gov`: reference. Text only, in the source note of the bundled places list: the public Census files that list was built from by a developer script. Kestrel never contacts it.
- `{*}`: call. A site the person or a posting supplies: a pasted careers page or feed, a role's posting page, a company's own site, another AI service the person sets up, a Teamtailor career site, or a LAN address Kestrel shows for its own server.
- `{*}.breezy.hr`: call. Breezy HR company boards.
- `{*}.jobs.personio.com`: call. Personio company boards.
- `{*}.jobs.personio.de`: call. Personio company boards.
- `{*}.jobs.personio.{*}`: call. Personio company boards in another country domain.
- `{*}.recruitee.com`: call. Recruitee company boards.
- `{*}.{*}.myworkdayjobs.com`: call. Workday company boards.
