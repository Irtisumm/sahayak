# Phase 7A Browser Runtime Integration

Date: 2026-12-19
Workstream: 3 — Browser Automation
Exclusive files: `apps/browser_runtime.py`, `tests/test_browser_runtime.py`,
this document. No shared file, package, browser or production/Railway resource
was touched.

## 1. Current status: disabled by default, no driver present

`apps/browser_runtime.py` is a detection and adapter layer only. It does not
install packages, launch a browser, open a socket or spawn a subprocess.

- `BrowserRuntimeStatus` has exactly three values: `native_hermes`,
  `browser_use`, `none`.
- `detect_runtime()` / `probe_runtime()` inspect the environment, the current
  interpreter's importability (`importlib.util.find_spec`, never importing the
  driver) and browser binaries (`shutil.which` or an explicit
  `SAHAYAK_BROWSER_BINARY` file path).
- The module stays `none` unless **both** `SAHAYAK_BROWSER_ENABLED=true` and
  `SAHAYAK_BROWSER_RUNTIME=native_hermes|browser_use` are explicitly set.
- If the selected driver module or browser binary is missing, the status is
  `none` with an honest reason; it never claims a driver exists when absent.
- In the current Sahayak venv (Python 3.12.16) the measured probe is:
  `browser_use` absent, `browser_harness` absent, `playwright` absent,
  `selenium` absent, and no `chromium`/`chrome`/`msedge`/`browser-use`
  binary on `PATH`. `detect_runtime()` therefore returns `none`.

### Adapter contract

`BrowserRuntime` protocol (`apps/browser_runtime.py`):

```python
status: BrowserRuntimeStatus
async start() -> None
async stop() -> None
async navigate(url: str) -> BrowserPage
async snapshot() -> str
async click(ref: str) -> None
async fill(ref: str, text: str) -> None
async extract(instruction: str) -> dict[str, Any]
async screenshot() -> bytes
```

- `validate_start_stop_contract()` and `validate_runtime_protocol()` reject
  missing/non-async lifecycle and operation methods and a non-enum status.
- `RuntimeLifecycle` enforces "start before use"; `GuardedBrowserRuntime` makes
  `start()`/`stop()` idempotent, keeps `started` false when the driver's start
  fails, and requires an explicit retry when `stop()` fails.
- `GuardedBrowserRuntime` reuses `apps/browser_contract.py`:
  `validate_browser_url()` on navigation, `prepare_action()` for read-only fill
  preview validation, and `authorize_action()`/`prepare_action()` before
  `submit()` (raising `ApprovalRequired` before the driver is called).
  `screenshot`, `click`, `fill`, `extract` and `snapshot` are read-only and
  approval-free, matching the existing contract.
- `UnavailableBrowserRuntime` fails closed with `BrowserUnavailable` on every
  operation; `stop()` is a safe no-op. It validates URLs before reporting
  unavailability, so unsafe destinations are still rejected.
- `create_runtime()` returns `UnavailableBrowserRuntime` when disabled/absent.
  If a driver is detected but no execution adapter is supplied, it raises
  `BrowserUnavailable` rather than pretending execution is wired.

## 2. Hermes pinned native browser toolset (inspected)

Pin from `docs/HERMES_INTEGRATION.md` and the local checkout at
`C:\Users\ASUS OLED\projects\hermes-dev\hermes-agent`:

| Item | Evidence |
| --- | --- |
| Commit | `d569a99e186763c0fd318250a5d73068d910e828` (reported `vgit.d569a99 (2026.9.24)`) |
| License | MIT, Copyright (c) 2025 Nous Research (plus a Google OAuth credential fork notice) |
| Native browser toolset | `tools/toolsets.py` `browser` = `browser_exec`, `browser_cdp`, `browser_dialog`, `browser_vault`; separate `computer_use` toolset |
| Engine | `tools/browser_use_cli.py`: `browser_exec` drives a real browser through the Browser Use CLI engine (`browser-harness`), Python over CDP |
| Pinned dependency | `browser-harness==0.1.13` (core dependency, Python `>=3.14`); local Hermes venv has `browser_harness-0.1.13` |
| Dependency conflict | Hermes pins `Pillow==13.0.0` while `browser-harness 0.1.13` pins `pillow==12.3.0`; resolved only via `[tool.uv] override-dependencies` and `uv sync --frozen`, not `pip install .` |
| Browser binary | Hermes `Dockerfile` stages a pinned Chromium under `/opt/hermes/tools` (`PLAYWRIGHT_BROWSERS_PATH=/opt/hermes/tools`); no Chromium binary exists on the current Windows dev host |
| Hermes URL policy | `tools/browser_url_policy.py` blocks metadata/IMDS, private addresses unless explicitly local, and secret-bearing URLs |
| Sahayak worker allow-list | `deploy/phase05-acceptance/run_acceptance.py::DEFAULT_TOOLSETS = "file,terminal,skills"` — no `browser`; `core/hermes_adapter.py` default toolsets `("todo",)` |
| Current policy | `docs/phase07/BROWSER_GAP.md` and `apps/browser_contract.py`: Hermes `browser`/`computer_use` tools are forbidden by policy until a contained runtime is approved |

## 3. `browser-use/browser-use` (README/LICENSE/installation only)

Inspected public repository documentation on 2026-12-19; no package installed,
no code executed.

| Item | Finding |
| --- | --- |
| License | MIT (`LICENSE`: Copyright (c) 2024 Gregor Zunic) |
| Python requirement | Python 3.11 or newer (compatible with Sahayak's 3.12 interpreter) |
| Install | `uv add 'browser-use==1.0.12'` / `pip install 'browser-use==1.0.12'`; exact pin recommended; built on Pydantic AI, optional model extras (e.g. `pydantic-ai-slim[groq]`) |
| Local browser | `Browser('chromium')` starts a local Chrome/Chromium/Edge instance (temporary profile, headless when no display); requires a Chromium/Chrome binary to be present |
| Cloud/hosted | Default agent model `bu-4.0` via Browser Use gateway; `BROWSER_USE_API_KEY` covers model + cloud; hosted cloud browser listed at **$0.06 per browser-hour**, model inference billed separately; cloud advertises stealth, CAPTCHA solving and residential proxies |
| Telemetry/login | `ANONYMIZED_TELEMETRY=false` disables telemetry; `BROWSER_USE_AUTO_LOGIN=false` disables automatic login |

### Exact blockers

1. **License/cost:** the library is MIT and free to use, but the hosted cloud
   browser and hosted model are paid services. No `BROWSER_USE_API_KEY` or
   cloud spend is authorized, and the hosted CAPTCHA-solving/stealth features
   conflict with Sahayak's no-CAPTCHA-bypass rule and would bypass the
   contained egress proxy.
2. **Dependency:** `browser-use==1.0.12` is not installed in
   `sahayak-phase06/.venv`; adding it pulls Pydantic AI and transitive
   dependencies and requires an explicit dependency review/pin. Nothing was
   installed in this workstream.
3. **Browser binary/runtime:** no Chromium/Chrome/Edge binary or Playwright/
   Selenium package exists in the Sahayak venv, the local dev host PATH, or
   the current Sahayak worker image. A browser-use adapter cannot navigate,
   snapshot, click, fill, extract or screenshot without a browser process.
4. **Worker/version mismatch:** pinned Hermes runs on Python 3.14 and carries
   `browser-harness==0.1.13` with a Pillow override; Sahayak core runs on
   Python 3.12. Reusing the Hermes venv from Sahayak's interpreter would need
   a deliberate shared image, not `importlib` detection in the 3.12 process.
5. **Policy/containment:** Hermes browser and computer-use toolsets are
   currently forbidden, Sahayak's worker allow-list excludes `browser`, and
   the research proxy is HTTP egress only. A browser needs the contained proxy
   path (private/loopback/link-local blocked after DNS) and the existing
   approval gate before any external effect.

## 4. Minimal viable path

### Option A — native Hermes browser toolset (reuse pinned stack)

Enable the Hermes `browser` toolset only inside an isolated worker image that
already has the pinned Chromium staged and `browser-harness==0.1.13` in the
Hermes Python 3.14 venv. Wire the runner/allow-list to add `browser` only for
browser tasks (never `computer_use`), keep the Sahayak approval gate and URL
validation in front, route egress through the proxy, and expose a small
adapter implementing `BrowserRuntime`. This reuses the pinned engine and avoids
adding a second browser stack, but requires changing worker policy/allow-list
and proving the Chromium binary is actually present in the deployed image.

### Option B — separate Playwright browser-worker image (recommended minimal isolation)

Build a dedicated browser-worker image with a pinned Playwright + Chromium
(headless; `--no-sandbox` only inside the existing container isolation), run
it as a separate contained service, route all traffic through the egress proxy
with the same private-address guard as `validate_browser_url`, and implement
`BrowserRuntime` in that worker. Sahayak core calls it through an explicit,
disabled-by-default adapter (`GuardedBrowserRuntime`); no browser code or
Chromium ships in the Sahayak API image. This is the cleanest containment and
keeps Hermes's forbidden `browser`/`computer_use` policy intact. It costs a new
pinned image/build step and an internal worker endpoint.

Recommendation: start with **Option B** for reliable containment, or Option A
only if the pinned Hermes image is confirmed to include Chromium and the policy
change is explicitly approved. Either path must stay disabled by default and
keep `BROWSER_DRIVER_AVAILABLE = False` in `apps/browser_contract.py` until a
real driver is wired and verified.

## 5. Configuration and tests

Environment variables read by `detect_runtime()`:

- `SAHAYAK_BROWSER_ENABLED` — default unset/false; must be `true`/`1`/`yes`/`on`.
- `SAHAYAK_BROWSER_RUNTIME` — `native_hermes`, `browser_use` or `none` (unset).
- `SAHAYAK_BROWSER_BINARY` — optional explicit path to a Chromium/Chrome/
  Lightpanda binary; if set, it must exist or detection fails closed.

Run only the focused suite:

```bash
C:\Users\ASUS OLED\projects\sahayak-phase06\.venv\Scripts\python.exe -m pytest tests/test_browser_runtime.py -q
```

Tests cover: enum/status honesty, disabled-by-default with present drivers,
missing module/binary fail-closed behavior, explicit binary path handling,
protocol/lifecycle validation, start/stop idempotency and failure recovery,
URL and approval gating reuse through `browser_contract`, and a no-subprocess/
no-network guarantee for the unavailable runtime (plus an AST check that the
module imports no driver, subprocess or network libraries).
