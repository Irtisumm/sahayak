# Sahayak — final production-readiness report (2026-12-22)

Continuation of deployment `bfd9e0f8` (2026-12-20 closeout). Same architecture:
one Railway service `sahaya-prod`, SQLite on `/data/sahayak`, ephemeral Railway
Sandboxes, Token Harbor bridge, one Telegram identity. Authorized rolling
limits unchanged: 2,000 requests / 30,000,000 input / 1,500,000 output /
USD 2.00 per 86,400 s.

Background specialists stalled again this session (four read-only agents +
probe: zero model requests); the workstreams were executed directly by the
Main Agent.

## 1. Worker v12 and browser reliability

- **`sahaya-hermes-worker-v12` built and deployed** (checkpoint captured
  2026-12-22 01:09 UTC; `SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v12`).
  `sahaya-hermes-worker-v11` is untouched as the rollback target.
- Image `hermes-worker:zk4417-browser` = `b1aa13889e46` (v12) now contains:
  - Noto Sans Bengali Regular/Bold static TTF (141 KB each) + VF + OFL in
    `/usr/local/share/fonts/sahayak-bengali/`; build-time `fc-list | grep -qi
    bengali` assertion; 12 fontconfig matches verified in a fresh v12 Sandbox;
  - `browser-harness` 0.1.16 (`--no-deps`, dependency set already in the
    image; resolves 0.1.13's pillow metadata conflict). Hermes browser-harness
    tests: 5 passed / 3 failed — identical 3 failures on v11/0.1.13 (a
    pre-existing test-home I/O guard, not a regression). Live `browser_exec`
    smoke in a production-like container: `new_tab(example.com)`,
    `page_info` title/text, 98,369-byte screenshot;
  - `uharfbuzz` 0.57.0 in both worker interpreters. Verified: HarfBuzz shapes
    `ক্ষ` (3 codepoints) into 1 glyph; fpdf2 `set_text_shaping(True)` output
    embeds `NotoSansBengali` and renders non-blank (pypdfium2).
- **Research-proxy integration**:
  - app accepts the Railway-private research proxy on the bridge profile
    (`_valid_worker_configuration` + `validate_research_proxy_url`);
  - runner bootstraps `SAHAYAK_RESEARCH_PROXY_URL` (validated `.railway.internal:3128`);
  - the Sandbox checkpoint task passes `--research-proxy` to the acceptance
    runner, which sets `HTTP(S)_PROXY` with
    `NO_PROXY=127.0.0.1,localhost,host.docker.internal,railway.internal,registry.npmjs.org,registry.npmmirror.com`
    (bridge and npm stay direct) and writes `browser.chromium_args`
    (`--proxy-server`, bypass list) into the worker config;
  - **script shipping**: the runner now ships the current
    `deploy/railway/sandbox_checkpoint_task.py` and
    `deploy/phase05-acceptance/run_acceptance.py` into `/opt/sahayak` via
    chunked base64 exec on every run, so checkpoint-baked copies can never go
    stale again (the first v12 run exposed exactly that).
  - Live proof: manifest records `research_proxy=...:3128`; python urllib
    through the proxy reaches public sites from the worker container; Chromium
    with `--proxy-server` navigates successfully while a dead-proxy control
    fails; npm install succeeds once the registries bypass the proxy.
- **DNS reliability finding**: the hostnames that failed DNS in the earlier
  research run (`itasec.rwth-aachen.de`, `gsse.cns.kit.edu`) do not resolve
  anywhere (also fail from the local workstation); the real RWTH host is
  `itsec.rwth-aachen.de`. The research worker's "pervasive DNS failure" note
  was partly wrong URLs, partly no-proxy DNS; the proxy resolves public hosts
  server-side. A full research sweep through the proxy was not repeated
  (no expensive acceptance campaign).
- **npm/proxy interaction found and fixed**: Debian npm cannot fetch
  packuments through the research proxy (`Invalid response body ... aborted`),
  which broke the coding task's install/build. Registries now bypass via
  `NO_PROXY` (verified `npm install` works in a production-like container).

## 2. Intelligence, memory and recovery

- **Durable clarification hardened**:
  - `classify_reply` distinguishes `answer`, `cancel`, `correction`,
    `new_task`, `unrelated`; a new task clears the pending clarification and
    routes normally, small talk keeps it pending, corrections resume with a
    correction note;
  - Unicode whole-word matching replaces substring matching: `না` no longer
    matches inside `তুলনা`, `থাক` no longer matches inside `থাকবে`;
  - verified end-to-end through the real Telegram pipeline
    (`LifecycleHarness`: gateway.ingest → process_event → handler → outbox →
    captured sendMessage): clarify → answer resumes after a simulated restart
    (`tests/test_clarification_conversation.py`, 3 tests), plus 8 unit tests in
    `tests/test_clarifications.py` (classification, boundaries, restart, cancel,
    correction, new task, unrelated).
- **Natural-language pause/resume/cancel**: `natural_language.handle_owner_text`
  is called before `_chat_reply` for every owner text; existing unit tests cover
  single/multiple tasks and approval replies (`tests/test_natural_language.py`,
  gateway/worker tests green in the targeted run).
- **Skill promotion + reuse**:
  - candidate `bengali-pdf-report` (reviewed, from
    `task-finalize-c5e1c55ecae4`) promoted with
    `skill_promotion.promote_candidate(..., approved=True)` into
    `/data/sahayak/hermes-skills/bengali-pdf-report` (PROVENANCE.md written;
    repo 2,077,494 B < 2,097,152 B sync bound);
  - candidate capture ran automatically on completed tasks (four candidates
    listed).
  - reuse: the Bengali-margin follow-up task instructs the worker to read
    `/opt/data/skills/bengali-pdf-report/SKILL.md` and fix the clipped page
    accordingly.
- **Automatic continuation + context recovery**: during the corrected-report
  work, `task-fixreport-53d8a6e5ca2c` (context-exhausted partial) scheduled
  `task-ec487ee0886e34aa` automatically; the continuation ran in the same
  driver process and delivered corrections (`university_data.json`, updated
  xlsx). A seed-unchanged check was added afterwards so a seeded old file no
  longer counts as completed work (`custom:seed_updated:<file>`).
- **Task finalization**: validated-deliverables + context-reset → `succeeded`
  with note (task-finalize-c5e1c55ecae4: exit 0, all checks True); partial runs
  with unchanged seed deliverables now fail validation and cannot slip through.

## 3. Practical work quality

- **German university report corrected** (from existing artifacts, not a new
  research campaign):
  - HPI (Hasso Plattner School, Mannheim) row removed — private institution;
  - TU Berlin row corrected to the official programme `M.Sc. Computer Science
    (Informatik)` (TU Berlin's official master's list has 92 programmes; no
    "Computational Network Engineering");
  - unverified rows/URLs labelled `[unverified]`; no invented replacement
    university (none could be verified from official pages in this cycle);
  - deliverables: `report.pdf` 16 pages (new Bengali summary page + English
    report + English Corrections page), `university_comparison.xlsx` (15
    universities, HPI absent, TU Berlin fixed), `application_roadmap.md` with a
    Corrections note;
  - Bengali PDF produced in the **actual production worker** (v12): embedded
    NotoSansBengali subset, shaped text renders (visual check via pypdfium2).
    Defect found: the worker's first Bengali page used `cell()` so long lines
    were clipped at the right margin; fixed by a follow-up task using the
    promoted skill.
  - evidence: `docs/phase07/acceptance/evidence/task-finalize-c5e1c55ecae4/`.
- **Expense Management App in-place follow-up**:
  - run 1 (`task-expense-87d7a2b83f89`, 827 s) updated
    `src/service.ts`, `src/server.ts`, `public/index.html`, `public/app.js`,
    `test/expenses.test.ts` (monthly summary, export/import API, UI panel,
    tests) but could not finish build/test/preview because npm failed through
    the research proxy (see §1); the process was terminated (exit 143) before
    the shared outputs (CHANGELOG, PREVIEW, zip, preview.png) were updated.
  - fix deployed (`NO_PROXY` registries) and a finalize run seeded from those
    sources executed (result recorded in the final report).
- **Evidence and prompts** committed under `docs/phase07/acceptance/`.

## 4. Independent QA and final integration

- **Master Plan**: Phase 7 capability set remains as recorded in the 2026-12-20
  closeout; this session closes the open items "Bengali font checkpoint",
  "research-proxy sandbox bootstrap", "report inaccuracies", "context
  continuation in production". Hermes Mobile/Desktop/Web App integration remains
  deferred by owner decision.
- **Finalization based on requested deliverables and evidence**: unchanged
  rules + new seed-unchanged check; `[unverified]` labels are preserved in the
  corrected artifacts — a structurally valid PDF is not treated as proof of
  factual accuracy (research items still carry explicit verification labels).
- **Telegram delivery**: finalize task delivered 9 artifacts (`outbox` rows
  `agent-task:task-finalize-…:artifact:0..8` = `sent`); earlier runs delivered
  documents normally.
- **Real-usage incident observed (2026-12-21 21:52 UTC)**: the owner's message
  "আমার জন্য একটা মুভি সাজেক্ট করো তো" was answered by the Hermes chat
  classifier as `chat`, but the reply call itself invoked the
  `request_hermes_task` tool, so it became worker task
  `task-1365d871ed91a2d5`; the worker exited 1 after 150 s with 1 request and
  0 tokens (no model output). The owner received the failure notice. Earlier
  real messages ("তোমার নাম কি", movie-website suggestion, Hello, /help,
  /start) were answered normally. This misroute/worker-failure is recorded as an
  open limitation for daily usage.
- **Budget**: untouched — 2,000 / 30,000,000 / 1,500,000 / USD 2.00 per
  86,400 s. Live ledgers (2026-12-22 01:17 UTC, after the 24-hour rolling window
  aged out older usage; `auth_id`s 2855c470 / 070f6918 unchanged):
  bridge 79 requests, 2,800,293 input, 42,524 output, $0.0895; app 2 requests,
  4,969 input, 1,199 output, $0.0003.
- **Persistence/memory/learning/approvals/recovery**: unchanged from the
  2026-12-20 verification (persistence audit ok, startup_safe, FK 0); targeted
  regression: 291 passed across budget, agent-tasks, acceptance, continuation,
  Bengali assets, clarifications (unit + e2e), memory recall, skill promotion,
  proxy/bootstrap, runner, gateway/worker.

## 5. Open limitations (honest)

1. Movie-suggestion misroute + worker 150 s/1-request failure (2026-12-21):
   not reproduced afterwards; the failure mode (0 tokens, empty final) points
   to a first-call transport/provider failure — leave for real-usage
   monitoring; the routing classifier occasionally choosing a worker task for a
   conversational request is a model-decision risk.
2. A full research sweep through the research proxy has not been run after
   the proxy bootstrap fix (transport verified; no expensive campaign
   repeated).
3. Hermes context wall remains; one-shot auto-continuation mitigates it, and
   the continuation's seed only contains verified delivered artifacts (helper
   scripts from the failed session are not carried).
4. Existing worker image metadata still declares `browser-harness==0.1.13` in
   Hermes's `pyproject.toml` (image override to 0.1.16 is intentional and
   verified; Hermes does not enforce the pin at runtime).
5. One Sandbox task at a time (CLI single-active-sandbox lock); the research
   proxy stays deployed and is now wired for bridge-profile workers.
6. Expense app preview/zip verification depends on the finalize run outcome
   recorded in the handover message.
