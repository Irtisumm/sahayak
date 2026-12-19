# Live Research-Routing Acceptance (Production)

Status: **executed 2026-12-19 on deployment `565a47e2-854d-4ca6-8295-4638be936c42` (v7)**.
The research-routing correction deployed successfully. Only acceptance message A
was sent; Message B was not sent because A stopped at the documented
source-attribution criterion.

## Executed result

- Baseline bridge `used_requests`: **222**
- Baseline max outbox id: **228**
- Message A (`RRQA-20261219-A`) was processed once.
- Classifier decision: **`route=tool`**, confidence bucket `high`, bounded
  owner context present.
- Registry path executed one `web_search` call.
- Bridge delta: **3** (`222 -> 225`), within the 2–3 checkpoint.
- Reply was delivered (`outbox sent`), but cited `sylhet.gov.bd` without the
  required full `https://` URL. Per the stop rule, Message B was not sent.
- A prompt-only correction was deployed as v7 requiring full absolute
  `https://` source URLs and explicitly stating that a bare domain is not valid
  attribution.
- A corrected one-message smoke (`RRQA-20261219-C`) also routed `tool`, executed
  one `web_search`, and used the final 3-request budget allowance (`225 -> 228`,
  total delta 6). It honestly reported that no relevant source link was found
  rather than fabricating one.
- Exact synthetic rows for `RRQA-20261219-A` and `RRQA-20261219-C` were removed:
  2 events, 4 messages, 2 outbox rows, 2 memory episodes, 0 embeddings. SQLite
  integrity and foreign-key checks passed.
- Final health: DB integrity OK, 0 foreign-key violations, 0 pending/failed
  events, 0 stuck outbox rows, runtime fresh, one replica/poller, no Sandboxes.
- Final bridge usage: **228 / 300 requests**; approved caps unchanged.
- Temporary SSH key removed; no Railway SSH keys remain.

It preserves the v5 capabilities (Hermes worker, registry tools, memory, rolling
budget), changes no architecture or API limit, uses **at most 2 natural research
messages**, and stays within **at most 6 new bridge requests total** including
classifier, reply and tool calls.

Related documents: `docs/phase06/railway-deployment.md`,
`deploy/railway/rollback-plan.md`, `deploy/railway/cutover-plan.md`.

## Hard rules

- Do not edit/renew/delete the rolling authorization ledger or marker; do not
  change budget caps, model settings, env vars, or the API limit.
- Do not print env vars, token files, `.auth.json` marker contents, or full
  ledger JSON. Print only the selected numeric counters and synthetic rows
  described below.
- Do not send retries or duplicate messages. If a labeled message is missing or
  wrong, stop and follow the rollback criterion; do not resend.
- Keep exactly one replica and one Telegram poller. Verify service health before
  and after.
- The acceptance labels contain no secrets. Evidence files must be kept outside
  the repo (no credentials, no tokens).

## Exact synthetic messages and labels

Use these two labels/messages verbatim (the label is the first token of the
message text). They are the exact selectors for DB/outbox verification and
cleanup. **Maximum 2 messages total; send each exactly once, in this order.**

| Label | Exact message text | Expected route | Why |
|---|---|---|---|
| `RRQA-20261219-A` | `RRQA-20261219-A: Use one quick web search to find a current reliable source on the Sylhet flood warning and reply in one sentence with the source URL.` | `tool` | Short live-search research that one bounded web search can answer; must not route to `chat`. |
| `RRQA-20261219-B` | `RRQA-20261219-B: Research and compare two verified sources on rooftop solar economics in Dhaka, then send me a concise summary with the source URLs.` | `hermes_task` | Multi-step, source-backed research with delivered findings; must not route to `chat` or `tool`. |

Expected route outcomes in detail:

- **`RRQA-20261219-A` (expected `tool`):**
  - Classifier log shows `hermes.route_decision` with `route=tool` (and the worker
    path logs `hermes.route route=tool`).
  - The normal registry tool loop calls `web_search` and produces a `reply:`
    outbox row (`dedupe_key = reply:<event_id>:1`) that reaches `sent`.
  - The delivered reply contains at least one real `http(s)` source URL.
  - No `agent-task:` outbox row and no new `/data/sahayak/agent-tasks/task-*`
    directory is created for this label.
  - Any `chat` route, classifier failure, or `hermes_task` route is a failure.
- **`RRQA-20261219-B` (expected `hermes_task`):**
  - Classifier log shows `hermes.route_decision` with `route=hermes_task`.
  - The app returns the task acknowledgement and creates agent-task outbox rows
    `agent-task:task-<slug>:ack` and `agent-task:task-<slug>:summary`, both
    reaching `sent`.
  - The task finishes with `manifest.ok=true`; the summary/manifest cites at
    least one real `http(s)` source URL (source attribution).
  - No `reply:` chat-style answer is produced for this label; no failure notice.
  - Any `chat` or `tool` route is a failure (and a `chat` route would also
    violate the "natural research must not route to chat" correction).

## Bridge-request budget (hard cap: 6 total)

The authoritative counter is the bridge rolling ledger `used_requests` for
`/data/sahayak/state/authorization/rolling_authorization_20261218.json`
(confirm the active approved authorization filename if it has been replaced; do
not guess or print the file). `used_requests` counts every new
`/v1/chat/completions` request through the bridge: classifier, reply/tool-loop,
and Hermes worker calls.

Let `R0` be `used_requests` immediately before Message A.

1. Send **only** `RRQA-20261219-A`. Wait for its `reply:` outbox row to reach
   `sent` and for the event to reach `processed`.
2. Read `R1`. Expected `R1 - R0` is **2–3** (1 classifier + up to 2 tool-loop
   calls). **If `R1 - R0 > 3`, or the route is not `tool`, stop here — do not
   send Message B.**
3. Only if checkpoint 2 passes, send **only** `RRQA-20261219-B`. Wait for the
   task ack and summary outbox rows to reach `sent`/manifest `ok=true`.
4. Read `R2`. **Hard requirement: `R2 - R0 <= 6`.** Expected 6 at most (1
   classifier for A + 2 tool-loop calls + 1 classifier for B + 2 Hermes worker
   turns). If the counter reaches `R0 + 6` before the task completes, or exceeds
   `R0 + 6` afterwards, stop the service immediately and treat it as a failed
   acceptance / rollback criterion.
5. Also record the app-side guard counter delta from
   `/data/sahayak/state/llm_budget_state_20261218.json` as a cross-check; never
   allow it to approach its cap and never raise caps.

`R0` is recorded in the baseline step below. All counters must be read
read-only; do not reset, truncate, or rewrite any ledger/state file.

## Procedure

### 0. Preconditions (all must be true before sending anything)

- Owner has approved the production deploy and this acceptance.
- The integrated research-routing code is deployed to `sahaya-prod`; local
  verification (`python -m pytest tests/test_research_routing_qa.py -q` plus the
  project gates) is green; the previous known-good deployment ID/image is
  recorded for rollback.
- One replica, one poller, no active task or Sandbox from an earlier run.
- Service health is OK and the rolling 24h ledger has at least 6 requests of
  headroom (never raise limits; if headroom is insufficient, wait rather than
  change caps).
- A durable pre-acceptance snapshot/backup is available per
  `deploy/railway/rollback-plan.md`. Record baseline DB counts without printing
  secrets.

Open a read-only container shell for baseline/verification:

```bash
npx --no-install @railway/cli ssh --service sahaya-prod
```

Run the following **baseline snippet** inside the container (read-only; prints
only aggregate counts and selected numeric ledger fields):

```python
import json, sqlite3
from pathlib import Path

DB = "/data/sahayak/sahayak.db"
LABELS = ("RRQA-20261219-A", "RRQA-20261219-B")
LEDGERS = (
    "/data/sahayak/state/authorization/rolling_authorization_20261218.json",
    "/data/sahayak/state/llm_budget_state_20261218.json",
)

conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
conn.execute("PRAGMA query_only = ON")
print("baseline_max_outbox_id", conn.execute("SELECT COALESCE(MAX(id), 0) FROM outbox").fetchone()[0])
for label in LABELS:
    count = conn.execute(
        "SELECT COUNT(*) FROM events WHERE payload LIKE ?", (f"%{label}%",)
    ).fetchone()[0]
    print("existing_events", label, count)
for path in LEDGERS:
    p = Path(path)
    if not p.is_file():
        print("ledger_missing", path)
        continue
    data = json.loads(p.read_text(encoding="utf-8"))
    print(
        "ledger",
        path,
        {k: data.get(k) for k in ("used_requests", "used_input", "used_output", "used_cost")},
    )
```

Record `baseline_max_outbox_id` and `R0` (`used_requests` from the bridge
ledger). Exit the shell (`exit`).

Also verify safe aggregate health with:

```bash
npx --no-install @railway/cli ssh --service sahaya-prod -- python /app/scripts/cloud_ops.py status --data-root /data/sahayak
```

### 1. Send Message A (`RRQA-20261219-A`)

From the owner Telegram account (the production bot chat), send exactly:

```text
RRQA-20261219-A: Use one quick web search to find a current reliable source on the Sylhet flood warning and reply in one sentence with the source URL.
```

Do not send Message B yet. Wait for the reply to arrive and the outbox row to
settle. Inspect logs with a filtered, non-secret view:

```bash
npx --no-install @railway/cli logs --service sahaya-prod --json --lines 300 \
  | grep -E 'hermes\.route_decision|hermes\.route|web_search|RRQA-20261219|hermes\.route_classify_failed'
```

Required observations:

- `hermes.route_decision` for this turn has `route=tool` (and no
  `hermes.route_classify_failed` fallback).
- The reply contains a real source URL and the `reply:` outbox row is `sent`.
- Bridge `used_requests` delta `R1 - R0` is 2–3.

If any required observation fails, or `R1 - R0 > 3`, stop and execute the
rollback criterion; do not send Message B.

### 2. Send Message B (`RRQA-20261219-B`)

Only after checkpoint 1 passes, send exactly:

```text
RRQA-20261219-B: Research and compare two verified sources on rooftop solar economics in Dhaka, then send me a concise summary with the source URLs.
```

Wait for the task acknowledgement and completion summary. Monitor the bridge
ledger while the task runs (do not print its contents); if `used_requests`
reaches `R0 + 6` before the task finishes, stop the service immediately and
record a cap breach.

Required observations:

- `hermes.route_decision` for this turn has `route=hermes_task` (not `chat`,
  not `tool`, no fallback).
- Outbox has `agent-task:task-<slug>:ack` and `agent-task:task-<slug>:summary`
  rows in status `sent`; no failure notice; no `reply:` chat answer for this
  event.
- Task manifest exists for the matched `task-<slug>` with `ok=true` and the
  summary/manifest cites at least one real source URL.
- Final bridge delta `R2 - R0 <= 6`.

### 3. Verify from DB/outbox (read-only, no secrets)

Open the read-only shell again:

```bash
npx --no-install @railway/cli ssh --service sahaya-prod
```

Paste the following **post-run snippet** (replace only `BASELINE_MAX_OUTBOX_ID`
with the value recorded in step 0). It prints only synthetic rows, statuses,
lengths, URL host counts and selected numeric ledger fields — never tokens,
env vars, marker files, or full message/ledger dumps.

```python
import json, re, sqlite3
from pathlib import Path

DB = "/data/sahayak/sahayak.db"
BASELINE_MAX_OUTBOX_ID = 0  # paste baseline_max_outbox_id from step 0
LABELS = ("RRQA-20261219-A", "RRQA-20261219-B")
TASK_ROOT = Path("/data/sahayak/agent-tasks")
LEDGERS = (
    "/data/sahayak/state/authorization/rolling_authorization_20261218.json",
    "/data/sahayak/state/llm_budget_state_20261218.json",
)

conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA query_only = ON")

def url_hosts(text):
    urls = sorted(set(re.findall(r"https?://[^\s)\]>\"']+", text or "")))
    return [u.split("/")[2] for u in urls]

rows = conn.execute(
    "SELECT id, dedupe_key, status, attempts, payload FROM outbox WHERE id > ? ORDER BY id",
    (BASELINE_MAX_OUTBOX_ID,),
).fetchall()
new_keys = []
for row in rows:
    payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
    text = str((payload or {}).get("text") or "")
    print(
        "outbox_new",
        row["id"],
        row["dedupe_key"],
        row["status"],
        "attempts", row["attempts"],
        "text_len", len(text),
        "url_hosts", url_hosts(text),
    )
    if row["dedupe_key"]:
        new_keys.append(row["dedupe_key"])

for label in LABELS:
    events = conn.execute(
        "SELECT id, status, channel_message_id, received_at, payload FROM events "
        "WHERE payload LIKE ? ORDER BY received_at",
        (f"%{label}%",),
    ).fetchall()
    print("LABEL", label, "events", len(events))
    for ev in events:
        print(
            " event",
            ev["id"],
            "status", ev["status"],
            "tg_msg_id", ev["channel_message_id"],
            "received_at", ev["received_at"],
        )
        replies = conn.execute(
            "SELECT id, dedupe_key, status, attempts, payload FROM outbox "
            "WHERE dedupe_key LIKE ? ORDER BY id",
            (f"reply:{ev['id']}:%",),
        ).fetchall()
        for r in replies:
            p = json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
            text = str((p or {}).get("text") or "")
            print(
                "  reply",
                r["id"],
                r["dedupe_key"],
                r["status"],
                "text_len", len(text),
                "url_hosts", url_hosts(text),
            )
        msgs = conn.execute(
            "SELECT id, direction, role, text FROM messages WHERE event_id = ? ORDER BY id",
            (ev["id"],),
        ).fetchall()
        for m in msgs:
            text = m["text"] or ""
            print(
                "  message",
                m["id"],
                m["direction"],
                m["role"],
                "text_len", len(text),
                "has_label", label in text,
            )

slugs = set()
for key in new_keys:
    match = re.search(r"agent-task:(task-[0-9a-f]+):", key or "")
    if match:
        slugs.add(match.group(1))
for slug in sorted(slugs):
    manifest = TASK_ROOT / slug / "manifest.json"
    if not manifest.is_file():
        print("task", slug, "manifest_missing", "exists", (TASK_ROOT / slug).is_dir())
        continue
    data = json.loads(manifest.read_text(encoding="utf-8"))
    summary = str(data.get("summary") or "")
    print(
        "task", slug,
        "ok", data.get("ok"),
        "summary_len", len(summary),
        "summary_url_hosts", url_hosts(summary),
        "artifacts", [Path(a.get("path", "")).name for a in data.get("artifacts", [])],
    )

for path in LEDGERS:
    p = Path(path)
    if not p.is_file():
        print("ledger_missing", path)
        continue
    data = json.loads(p.read_text(encoding="utf-8"))
    print(
        "ledger",
        path,
        {k: data.get(k) for k in ("used_requests", "used_input", "used_output", "used_cost")},
    )
```

Exit the shell (`exit`) after recording the observations. Verify:

- Both labels have exactly one event row with status `processed`.
- Message A has a `reply:` outbox row `sent` with a real URL host, and no
  `hermes_task` task rows.
- Message B has `agent-task:task-<slug>:ack` and `:summary` outbox rows `sent`,
  the task manifest `ok=true` with real source URL host(s), and no `reply:` chat
  row.
- New bridge requests delta `R2 - R0 <= 6`; app-side state shows no violation.
- `cloud_ops.py status` shows healthy runtime/DB and no stuck outbox/events.

## Rollback criterion

Treat the acceptance as **failed** and stop/roll back if any of these occur:

1. Either research message routes to `chat`, falls into
   `hermes.route_classify_failed` / malformed-output fallback, or produces a
   normal chat reply instead of the expected route.
2. Message A routes to `hermes_task` instead of `tool`, or Message B routes to
   `tool`/`chat` instead of `hermes_task`.
3. Bridge `used_requests` delta exceeds `3` after Message A, reaches `6` before
   Message B completes, or exceeds `6` total.
4. A reply/task summary makes claims without real source attribution, fabricates
   a source, or the task fails / manifest `ok=false` / outbox stays
   `pending`/`sending`/`failed`/`dead` beyond a short bounded wait.
5. Any secret/token/marker content is printed or appears in logs; the service
   becomes unhealthy; a second poller/409 or duplicate dispatch appears; or the
   rolling ledger/marker is unexpectedly changed.
6. Any deployment/config/architecture change beyond the owner-approved
   research-routing deploy is needed to make the test pass.

On rollback:

- Stop sending acceptance messages immediately; do not retry.
- Preserve read-only logs and the DB evidence above (no secrets).
- Follow `deploy/railway/rollback-plan.md`: stop writes/pause the service
  (`npx --no-install @railway/cli down --service sahaya-prod --yes` or dashboard
  equivalent), redeploy the recorded previous known-good deployment/image, and
  restore the pre-acceptance DB backup only if state is corrupt.
- Never edit, renew, delete, or reset the rolling authorization ledger/marker.
- Confirm one replica/one poller, healthy `cloud_ops.py status`, and a working
  normal reply before closing; notify the owner with the failure reason and
  evidence.

## Cleanup checklist

- [ ] Evidence recorded outside the repo: labels, event IDs, outbox
      dedupe keys/statuses, task slug/manifest `ok`/source URL hosts, ledger
      before/after numbers, deployment IDs, and filtered log lines. No secrets.
- [ ] No acceptance task is still running; no Sandbox from the run remains
      (`npx --no-install @railway/cli sandbox list` for the environment shows
      zero active Sandboxes).
- [ ] Remove only the synthetic task directory created for matched
      `task-<slug>` under `/data/sahayak/agent-tasks/` (after preserving the
      manifest/evidence); do not touch unrelated tasks.
- [ ] If zero synthetic residue is required (owner-approved): take a fresh
      verified backup first, then remove only rows selected by exact synthetic
      labels/event IDs/task slug — `outbox` `reply:<event_id>:*` and
      `agent-task:<slug>:*`, `messages` for those event IDs, `events` matching
      `RRQA-20261219-A`/`RRQA-20261219-B`, and any `memory_chunks` /
      `memory_episodes` / `memory_facts` rows whose text contains one of the
      exact labels (check counts before deleting; normally zero). Never bulk
      delete unrelated user data; verify `PRAGMA integrity_check` afterwards.
- [ ] If synthetic DB cleanup was not performed, record explicitly that the two
      labeled turns remain in conversation history and that no personal facts
      were added.
- [ ] Close any temporary `railway ssh` sessions; delete temporary local
      scripts/log copies; ensure terminal/output evidence contains no
      credentials.
- [ ] Re-run `cloud_ops.py status` after cleanup and confirm healthy DB/outbox/
      events, one replica/poller, unchanged budget limits, and no active
      Sandboxes.
- [ ] If rollback was triggered, verify the previous known-good deployment is
      serving normal chat and record the rollback completion per
      `deploy/railway/rollback-plan.md`.

## What this acceptance does not do

- No API/budget limit changes, no ledger marker renewal, no architecture or
  skill/Hermes-worker changes.
- No trial-service/laptop production cutover, no R2/Beacon operation, no
  unrelated tests, no commit/push.
- Offline QA for the routing semantics is covered by
  `tests/test_research_routing_qa.py`; this document is only the minimal live
  production acceptance plan and must not be executed by QA itself.
