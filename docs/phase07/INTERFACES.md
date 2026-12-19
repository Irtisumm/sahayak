# Phase 7A shared interfaces

These are the integration contracts for the six Stage A workstreams. New code
must use these names and shapes so the lead can wire the pieces without a
rewrite. Existing production behavior must remain intact when a new feature is
disabled or its inputs are absent.

## 1. Durable task record

Use the existing `tasks` table (`core.db.models.Task`); do not add a second
task database. A task record is addressed by a stable `task_id` (the current
agent-task slug is acceptable). Status maps onto the existing check constraint:

| Runtime meaning | `tasks.status` |
| --- | --- |
| accepted / queued | `queued` |
| running | `running` |
| waiting for owner approval | `waiting_approval` |
| completed | `succeeded` |
| failed | `failed` |
| cancelled | `cancelled` |
| incomplete but useful | `failed` with `result.partial = true` |

Required JSON fields:

```json
{
  "schema": "sahayak.phase07.task.v1",
  "task_id": "task-...",
  "project_id": "optional-project",
  "status": "running",
  "progress": [
    {"at": "2026-12-19T00:00:00Z", "text": "...", "sequence": 1}
  ],
  "checkpoint": {"path": "/absolute/path", "sha256": "..."},
  "artifacts": [
    {"path": "/absolute/path", "size": 123, "sha256": "...", "verified": true}
  ],
  "partial": false,
  "partial_reason": null,
  "cancel_requested": false
}
```

The store must be owner-scoped through `tasks.user_id` or `reply_chat_id`, and
must never expose another owner's task. It must be safe to call from the event
loop; use `asyncio.to_thread` for blocking SQLite work if the existing session
factory is not used.

## 2. Persistent project workspace

Owner-scoped root: `<SAHAYAK_DATA_ROOT>/projects/<owner_key>/<project_slug>/`.
`project_slug` is lowercase ASCII letters, digits and hyphens, 3-48 chars.
`owner_key` must be derived from the authenticated owner id, never from raw
message text. Required files:

- `project.json` — `{schema, project_id, owner_key, title, created_at, updated_at, versions: []}`
- `versions/<sequence>/` — immutable copy of a verified project state
- `current` — symlink or text pointer to the active version (implementation may
  use a small pointer file if symlinks are unavailable)

Path validation must reject `..`, absolute paths, symlinks escaping the project
root, credential-shaped names and files outside the project. Writes must be
atomic (temp file + replace) and must not overwrite an existing version.

## 3. Research evidence

```python
@dataclass(frozen=True)
class SourceEvidence:
    url: str                 # absolute http(s) URL only
    title: str
    accessed_at: str         # ISO-8601 UTC
    status: str              # "verified" | "blocked" | "empty" | "irrelevant"
    content_sha256: str
    excerpt: str
    claims: tuple[str, ...]  # short claim labels, not free-form citations
```

Rules:

- Reject `file:`, `javascript:`, `data:`, relative URLs, credentials in the URL,
  loopback/private/link-local hosts and non-http(s) schemes.
- An empty body, a blocked page, a login page or an unrelated subject is not a
  verified source. Record it with the honest status and do not use it in the
  final report.
- Persist evidence as JSONL under the task directory; the final report must
  include the full absolute URL and access date for every verified source.
- `verified` requires non-empty extracted text and at least one subject token
  overlap with the requested topic. This is a guard, not a claim of truth.

## 4. Browser session

```python
class BrowserSession(Protocol):
    async def navigate(self, url: str) -> BrowserPage: ...
    async def snapshot(self) -> str: ...
    async def click(self, ref: str) -> None: ...
    async def fill(self, ref: str, text: str) -> None: ...
    async def extract(self, instruction: str) -> dict[str, Any]: ...
```

The session must be contained, owner-scoped and disabled unless explicitly
configured. External side effects (account creation, form submission, purchase,
publication, message send) require an approval record before execution. A
preview/dry-run must be available for form filling. Do not bypass CAPTCHA,
access controls or anti-abuse restrictions.

## 5. Railway deployment target

Every production Railway command must use an **explicit** `--project`,
`--environment` and `--service` target; never rely on the staging directory's
linkage. For Sahayak production the values are project
`3dacb88b-4976-4b17-a691-522fe525fbda`, environment
`5b2b6089-7798-49a6-af5d-2c1c578380d8`, service `sahaya-prod`. After a deploy,
read the JSON response and confirm the returned `projectId`/`serviceId` match
before polling. A wrong target must be stopped immediately; delete only the
newly created accidental project.

## 6. Integration rule

The lead owns `apps/agent_tasks.py`, `apps/hermes_integration.py`,
`apps/worker/handlers.py` and deployment. Workstream owners must not edit those
shared files in parallel. New modules are wired by the lead after their focused
tests pass. If a required capability is unavailable in the current worker image,
record the exact blocker and continue with the parts that work.
