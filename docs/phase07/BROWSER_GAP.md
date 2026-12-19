# Phase 7A Browser Automation Gap

## Current state (evidence, not capability claim)

There is **no real browser** available to Sahayak today:

- The Hermes worker image contains no browser binary or automation driver
  (no Chromium/Playwright/Selenium).
- The research proxy provides **HTTP egress only** (fetch/GET style retrieval);
  it cannot render pages, hold a DOM, or submit forms.
- Hermes `browser` / `computer_use` tools are **forbidden by policy** and must
  not be enabled or worked around.
- No supported MCP browser server is configured for the worker.

`apps/browser_contract.py` is therefore a **contract and dry-run layer only**.
It validates URLs, classifies actions that need owner approval, and returns a
preview (`dry_run: true`, `executed: false`, `driver_available: false`). It
opens no socket, launches no process, and never claims to have navigated,
filled or submitted anything. `prepare_action` always reports that nothing was
executed; a real driver must replace this stub before any browser workflow can
be demonstrated.

## Exact blocker

No contained browser runtime exists in the Hermes worker image, and no
approved MCP browser integration is wired in. Without one, navigation, page
inspection, structured extraction and form filling cannot execute; only the
request/approval contract can be enforced.

## Minimal next step to enable a contained browser

1. **Driver in an isolated worker image** — either install Playwright +
   Chromium in a dedicated browser-worker image (pinned version, headless,
   launched with `--no-sandbox` only inside the existing container isolation)
   or connect a **supported MCP browser server** that is explicitly allowed by
   policy. Keep it **disabled by default** behind an explicit config flag.
2. **Contained egress** — route all browser traffic through the existing proxy
   so private/loopback/link-local destinations and non-http(s) schemes stay
   blocked after DNS resolution (matching `validate_browser_url`).
3. **Approval gate** — reuse `requires_approval` / `ApprovalRequired` from
   `apps/browser_contract.py`: submit, account creation, publication, purchase
   and other external side effects must record an approval (action, URL,
   destination/content preview) before execution. Read-only navigate/snapshot/
   extract/fill stays approval-free.
4. **Owner-assisted login** — authenticated sites use owner-assisted
   login/verification with owner-scoped, isolated session storage; credentials
   never enter conversational memory or logs.
5. **No CAPTCHA bypass** — never bypass CAPTCHA, access controls or anti-abuse
   restrictions; stop and hand off to the owner when a site challenges.
6. **Acceptance demo** — extract data from a permitted public site, prepare a
   form (dry-run, no submit), then validate approval-controlled submission on
   an appropriate test surface, with honest partial/blocked reporting.

## Wiring note

Per `docs/phase07/INTERFACES.md` §5, the lead owns integration in
`apps/agent_tasks.py`, `apps/hermes_integration.py` and
`apps/worker/handlers.py`. This workstream only ships
`apps/browser_contract.py`, this gap note and `tests/test_browser_contract.py`.
