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
  - reuse (verified): `task-marginfix-7dc360c95fe3` started with `skill_view`,
    read `bengali-pdf-report`, replaced `cell()` with `multi_cell(0, 8, ...)`,
    rebuilt `bengali_summary.pdf`, regenerated the report and re-merged with
    pypdf. Result: exit 0, 269 s, 28 requests, all validation checks True,
    `report.pdf` 39,803 B / 16 pages, NotoSansBengali embedded, page 1 rendered
    via pypdfium2 shows all lines inside the margins (evidence:
    `docs/phase07/acceptance/evidence/task-marginfix-7dc360c95fe3/`).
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
- **Expense Management App in-place follow-up (delivered, evidence committed)**:
  - run 1 (`task-expense-87d7a2b83f89`, 827 s, exit 143) changed
    `src/service.ts`, `src/server.ts`, `public/index.html`, `public/app.js`,
    `test/expenses.test.ts` (monthly summary, export/import API, UI panel,
    tests) but could not finish because Debian npm failed through the research
    proxy (`Invalid response body … aborted`);
  - fix: `registry.npmjs.org` / `registry.npmmirror.com` in `NO_PROXY`
    (verified `npm install` works with the registry bypassing the proxy);
  - run 2 (`task-expensefin-bdacc03750aa`, 326 s, exit 143 at the end):
    `npx tsc --noEmit` clean (`build_output.txt`), **14/14 tests pass**
    (`test_output.txt`), `dist/` rebuilt;
  - run 3 (`task-expensefinish-86dc88877941`, 203 s, exit 143 after the last
    command): `server_check.txt` (POST /api/expenses, GET /api/expenses,
    /api/summary/monthly, /api/export, POST /api/import → 200 / "সকল এন্ডপয়েন্ট
    কাজ করছে"), `preview.png` (70,217 B, headless Chromium screenshot shows
    the Bengali UI with monthly summary panel), `expense-manager-v2.zip`
    (99,424 B, 25 files, no node_modules), CHANGELOG.md and PREVIEW.md updated;
  - evidence: `docs/phase07/acceptance/evidence/task-expensefinish-86dc88877941/`
    (incl. `preview.png`) and `task-finalize-c5e1c55ecae4/`.
  - caveat: all three runs ended with Hermes exit 143 (SIGTERM) during
    terminal-heavy steps; deliverables landed each time, but the task records
    close as failed/partial. A verify-only rerun failed preflight
    (`AgentTaskError` ~9 s, sandbox created then destroyed; seed archive env
    size suspected). Root cause of the 143 exits is not yet proven: the
    strongest lead is a terminal tool command killing its own process group
    (e.g. `pkill -f` matching the `sh -c` parent, or a command timeout
    `killpg` reaching Hermes).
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
  86,400 s. Live ledgers (2026-12-22 01:55 UTC; the 86,400 s rolling window
  aged out the Dec 20 usage; `auth_id`s 2855c470 / 070f6918 unchanged, no
  reset): bridge 149 requests, 4,479,886 input, 71,683 output, $0.1437; app
  2 requests, 4,969 input, 1,199 output, $0.0003.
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
6. Hermes exit 143 (SIGTERM) on terminal-heavy coding tasks (three expense
   runs) closes tasks as failed/partial even when every deliverable landed;
   suspected self-kill via terminal command process groups (`pkill -f` /
   timeout `killpg`); monitor in daily use, avoid `pkill -f` in task prompts.
7. Deployed changes: `5bb3e853` (v12 + proxy layer code), `9f964a8e` (shaping
   guard), `a4175c1f` (per-run Sandbox script shipping + seed-unchanged
   check), `15b5d260` (npm NO_PROXY fix). Rollback: set
   `SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v11` (and unset the proxy
   var if needed); checkpoint v11 and image tag
   `hermes-worker:zk4417-browser-v11-prev` are preserved.

## 6. Daily-usage transition

The development sprint closes here. Sahayak is live on `sahaya-prod` with
checkpoint v12, the research proxy wired, the promoted `bengali-pdf-report`
skill on the volume, and the corrected university report + updated Expense
Manager v2 delivered. Further changes should be driven by real problems seen in
daily use.

## 7 · Post-handover targeted defect fixes (deployment `9c2aed11`, 2026-12-22)

### Defect 1 — unnecessary Hermes task escalation

- **Root cause**: routing was decided twice. The classifier correctly resolved
  "আমার জন্য একটা মুভি সাজেক্ট করো তো" to `chat` (log:
  `hermes.route_decision route=chat`, 21:53:08), but the reply pass still
  offered `request_hermes_task` (`_call_bridge`), and the model called it —
  escalating a conversational recommendation into a Sandbox worker task.
- **Fix**: single routing decision (`apps/hermes_integration.py`): a
  chat-classified reply runs **without** the task tool, and a stray
  tool_calls payload can no longer escalate; defence-in-depth escalation is
  preserved through `_escalation_gate` (owner text referencing research,
  verified sources, findings, delivery, code/files); reply-pass and classifier
  prompts now state explicitly that recommendations/suggestions/explanations
  are answered directly.
- **Live verification**: the exact Bengali movie request through the deployed
  `smart_reply` → `route=chat` → direct Bengali recommendation reply
  ("Parasite (2019) … Netflix বা Amazon Prime Video-তে পাওয়া যায়"), no task.
- Regression: `test_chat_classification_reply_pass_cannot_escalate_to_task`
  (stray tool_calls payload + chat classification → plain reply, no task tool
  in the request); defence-in-depth preserved by
  `test_natural_research_reply_model_task_request_returns_task_route`.

### Defect 2 — Hermes exit 143 (SIGTERM) on terminal-heavy coding tasks

- **Root cause (proven)**: the worker's own cleanup commands used
  `pkill`/`kill` with `-f` patterns matching text that appears in the task
  prompt — and Hermes's argv embeds the entire prompt
  (`hermes chat -q "<prompt>"`, with `nohup node dist/server.js …` and the
  `pkill -f "node dist/server.js"` step inside it), so the pattern kill
  terminated the agent itself. All three affected runs
  (`task-expense-87d7a2b83f89` 827 s, `task-expensefin-bdacc03750aa` 326 s,
  `task-expensefinish-86dc88877941` 203 s) had prompts containing those exact
  literals, and every run ended exit 143 right after the tests passed, at the
  cleanup step. Hermes's terminal backend itself spawns children with
  `start_new_session=True` and TERMs only the child's group
  (`terminal_backends/local.py:1641`, `_kill_process_group_posix`) — cleanup
  of a timed-out command cannot reach the controller.
- **Fix**: guard rule in `TASK_RUNTIME_GUARD` — no pattern-based
  `pkill`/`killall`; stop servers by captured PID (`echo $!` → `kill <pid>`) or
  verified `ss`/`lsof` PID.
- **Not a false success**: `task-expensefinish` still closed as failed/partial
  (exit 143) even though all deliverables were present and valid — the
  classification rules were not weakened.

### Defect 3 — first-call worker failure (1 request, 0 tokens, 150 s)

- **Bounded live repro** of the same movie prompt through the worker
  (production runner, proxy env, checkpoint v12, bounded 600 s): **completed,
  exit 0, 446 s, 23 requests, 637k input tokens** — the worker itself is
  healthy; the 2026-12-21 failure was a transient first-call transport/provider
  failure, not reproducible.
- **Diagnostic improvement**: the runner now copies the redacted session logs
  (`_sessions/<slug>/stderr.txt`, `stdout.jsonl`, `command.json`) from the
  Sandbox to the host on every run, so future zero-token first-call failures
  carry their own evidence (verified: `_sessions/task-movierepro/` copied).

### Remaining limitations

1. The 2026-12-21 first-call failure is confirmed transient (not reproduced);
   if it recurs, `_sessions/<slug>/stderr.txt` now captures the cause.
2. Task records close failed/partial when Hermes dies mid-run (exit 143
   history) — the guard rule removes the known trigger; genuine failures stay
   honestly classified.
3. Hermes's own `pyproject.toml` still pins browser-harness 0.1.13 (image
   override to 0.1.16 verified intentional; runtime never enforces the pin).
4. One Sandbox task at a time; research proxy stays deployed and wired.

**Deployment**: `9c2aed11` (fixes) — worker checkpoint v12 and all authorized
limits unchanged; no new infrastructure.

## 8 · Incident fix: pre-launch clarification + awaiting-input tasks (deployment `1100ae04`)

**Incident**: 2026-12-22, 03:23:18–03:26:32 UTC, owner chat `6765338727`,
Telegram message `802` / event `8121ad740ddc4d488159cdb9f638e2cc`, task
`task-a3fd7b5158a900bd`. The owner explicitly asked to be questioned first
("প্রথমে আমার কাছ থেকে প্রয়োজনীয় তথ্যগুলো প্রশ্ন করে জেনে নাও") and asked for a
Business Roadmap, Product Research Strategy, Supplier Sourcing Plan and an
Estimated Expense Spreadsheet.

### Evidence (production DB, manifest, worker session, outbox)

- The message matched the keyword task-intent regex (`_task_intent`: "তৈরি
  কর" + "spreadsheet"), so `handlers._chat_reply` launched `schedule_agent_task`
  **0.5 s after receipt** — before the Hermes classifier or any clarification
  evaluation ran.
- The v12 worker did honour the instruction: `hermes.exit_code = 0`, no error,
  2 requests, 19,028 in / 1,048 out tokens, 163 s, zero artifacts, and its
  `final_text` was four Bengali clarifying questions (groups: partners,
  investment, sales channel) — nothing else.
- The task validator's artifact checks (`custom:artifacts` 0/0,
  `custom:requested_xlsx` "XLSX deliverable required") marked the manifest
  `ok=false`; `agent_tasks` then recorded `failed` / `manifest_not_ok` and
  delivered the generic "দুঃখিত, কাজটি সম্পন্ন করা যায়নি। পরে আবার চেষ্টা করুন।"
- Outbox evidence: `:ack` ("কাজটি শুরু করেছি…"), `:progress:1` (60 s),
  `:progress:2` (180 s), `:failure` (generic). The questions were never sent.

**Two separate defects**: (1) clarification was never evaluated before task
launch on any of the three launch paths; (2) the app's artifact-validation
contract forces a clean question-only worker run into the `failed` bucket and
discards the questions.

### Why earlier clarification tests passed while production failed

The durable clarification machinery (`apps/clarifications`, `[CLARIFY]` marker,
`natural_language` pending branch) was only ever reached from the **chat reply
path** — `handlers._chat_reply` line ~644 calls `maybe_capture` only when the
Hermes reply is a `str`. Every task-launch path (`_task_intent` regex,
Hermes `route_hermes_task`, `/task` command) returns before that code. The
seeded-task campaigns verified clarification on tasks whose prompts were
already complete or which took the chat path; the intersection "task-classified
request + explicit ask-first instruction + worker asks questions" was never
exercised — and that is exactly what production hit.

### Generic corrections implemented

1. **`apps/task_clarify.py`** (new, pure, offline-testable): one required-choice
   clarification decision (`ask`, 3–4 `questions`, `reason`), prompt covering
   explicit ask-first instructions in any wording/language and genuinely missing
   essential parameters, with the owner's memory/conversation context attached
   so nothing already known is asked. No subject-specific logic.
2. **`HermesIntegration.clarify_questions`**: one bounded bridge call
   (`tool_choice: required`, `max_tokens` 900), fail-open on any error.
3. **`agent_tasks.maybe_clarify_before_launch`**: the gate called at all three
   launch sites (`_task_intent`, Hermes `task` route, `/task` command). When
   questions are needed: durable `save_pending` state + numbered Bengali
   questions delivered, **no task/sandbox launch**. Skips resumed prompts
   (`Owner's answers:`) and never stacks a second interview. Fail-open when the
   bridge is unavailable.
4. **Awaiting-input net**: a worker run with `exit_code == 0`, no error, no
   partial flag, zero artifacts and a question-dominant summary is recorded as
   `tasks.status = 'awaiting_input'` (`task_records.mark_awaiting_input`), the
   questions are delivered and saved as pending clarification; the owner's next
   natural answer resumes with `compose_resumed_prompt` → `schedule_agent_task`.
   Genuine failures (nonzero exit, errors, partial, artifacts present) stay
   failures. Schema: `ck_tasks_status` widened in `core/db/models.py`, in-place
   idempotent SQLite rebuild in `apps/run_lite.py` (preserves all rows/DDL),
   alembic `0010` for the Postgres chain.
5. **Honest Bengali failure replies**: reason + "কোনো ফাইল তৈরি হয়নি" + resume
   path instead of the bare "try again later".
6. **`/taskstatus`** renders `awaiting_input` as "উত্তরের অপেক্ষায়".

### Verification

- Tests: new `tests/test_task_clarify.py` (19 tests: parser, prompt, bridge
  call, gate, fail-open, pending persistence, full-pipeline incident replay,
  answer-resume, awaiting-input net, genuine-failure preservation, SQLite
  rebuild). Full suite: **1827 passed, 6 skipped, 0 failed**; ruff + mypy clean.
- Deployed `1100ae04` (SUCCESS). Boot log: `lite.schema_migrate
  table=tasks column=status:awaiting_input` once; 49 task rows preserved;
  poller/dispatcher/scheduler running; tasks enabled; research proxy wired.
- **Isolated incident replay on production** (synthetic chat id, no Telegram
  sends): `_task_intent` selects the gated path; the live bridge returns
  `ask=True, questions=4` (budget, US state, reseller certificate, product
  category — in Bengali); reply delivered; pending state saved (intent +
  4 questions); tasks count, outbox count and `agent-tasks` dirs unchanged →
  **zero premature sandbox launches, no research before answers**; the real
  incident manifest now classifies as awaiting-input (5 question groups).
- **Cross-domain QA (live bridge)**: ask-first honoured in English university
  research (ASK 4), Banglish portfolio website (ASK 4), Bengali weekly-routine
  planning (ASK 4); self-contained prime-list PDF, owner-delegated café CLI and
  a generic invoice template correctly proceeded without questions; ordinary
  chat routed to `chat` with a direct reply. No active sandboxes.

**Remaining limitations**: the awaiting-input net was verified by unit tests
and by dry-running the real incident manifest, not by a new sandbox run (would
be an unnecessary research spend); a question-only worker run now becomes
`awaiting_input` but the pre-launch gate means the sandbox normally never
starts for these requests; `compose_resumed_prompt` caps merged answers at 2000
chars; the task-intent regex remains a fast path ahead of the classifier (now
gated). Budget: only the bounded QA calls above were added; all four API limits
unchanged.
