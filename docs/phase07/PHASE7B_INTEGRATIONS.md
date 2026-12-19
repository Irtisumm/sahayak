# Phase 7B integration status

Started 2026-12-19 after Phase 7A's practical workflows were accepted.
Constraints carried from the Master Plan §9 and the owner's instruction:
no core-architecture change, existing SQLite records stay authoritative, no
new hosted services or spending without owner approval, Telegram remains the
primary interface, and no per-request or per-person hardcoding.

| Resource | Stage | Decision | Evidence |
| --- | --- | --- | --- |
| diagram-design | B — Skills/Coding | **Adopted and deployed** | MIT, commit `ff5f21a83c6d9376c111024d0fa8f375c01627fd`, skill v2.6, 98 files / 1.82 MB on the production volume |
| agentmemory | B — Memory | **Evaluated; deployment deferred** | Apache-2.0, 0.9.38 at `4fa528776a47120755540fdc1d8cfe60ed2288f4`; needs a persistent Node ≥20 daemon on :3111; Hermes plugin requires Hermes ≥0.21.6 vs pinned `vgit.d569a99` |
| OpenViking | B — Memory/Knowledge | **Not started** | AGPL-3.0 server; needs embedding/vision model services; evaluate after the agentmemory decision |
| Anthropic-Cybersecurity-Skills | B — Skills/QA | **Next selection** | Apache-2.0, 817 skills mapped to MITRE/NIST frameworks; adopt a reviewed defensive subset only |
| Hermes Mobile/Desktop/Webapp | B | **Deferred by owner** | Telegram stays primary; no second poller |

## diagram-design (adopted)

- Source: https://github.com/cathrynlavery/diagram-design, pinned commit above.
- Repo copy: `skills_repo/diagram-design/` (SKILL.md, 74 references, 12 scripts,
  templates, LICENSE, PROVENANCE.md).
- Pruned `assets/example-*.html` and `assets/index.html` (demo pages only) so the
  tree fits the worker skills sync bound.
- Production path: `/data/sahayak/hermes-skills/diagram-design`
  (`SAHAYAK_TASK_SKILLS_DIR`); the existing sandbox runner archives it into each
  worker under `/workspace/skills`. No application code changed.
- Verification: per-file SHA-256 manifests identical between repo and volume;
  `_encode_skills_dir` produced 748,804 bytes (limits: 2 MB raw, 4 MB encoded);
  `tests/test_diagram_skill.py` 5 passed.
- Output contract: one self-contained HTML file with inline SVG;
  `scripts/self_check.py` validates it offline. Unattended runs use the shipped
  default skin and say so beside the deliverable (upstream rule), so workers
  never stall waiting for a style answer.
- Rollback: delete `/data/sahayak/hermes-skills/diagram-design`.

## agentmemory (deferred)

- Local-first memory over REST (`:3111`) and MCP; storage under `~/.agentmemory`;
  keyless mode uses BM25, optional `EMBEDDING_PROVIDER=local` downloads
  `Xenova/all-MiniLM-L6-v2` on first use.
- Its official Hermes plugin (`integrations/hermes/plugin.yaml`) declares
  `requires_hermes: ">=0.21.6"`; the pinned Hermes reports
  `vgit.d569a99 (2026.9.24)`. Compatibility is unverified and upgrading Hermes
  would put the proven Sahayak worker integration at risk.
- Cross-task continuity requires a **persistent** daemon, while workers are
  ephemeral Sandboxes. Adding a long-lived Node process or a second Railway
  service changes the runtime topology and needs owner approval and a resource
  estimate.
- Prepared integration path when unblocked: REST or the existing MCP adapter,
  project-scoped names, existing SQLite records remain authoritative, deletion
  and forgetting tested against Stage A recall workflows first.

## Next

1. ~~Select and review a defensive subset of Anthropic-Cybersecurity-Skills
   (no permission grants, provenance + tests like diagram-design).~~
   **Done 2026-12-20 (repo level):** four defensive packs adopted into
   `skills_repo/` with pinned provenance, per-skill licenses, reviewed helper
   scripts and invariant tests (`tests/test_cybersecurity_skills.py`);
   selection rationale and size budget in
   `docs/phase07/CYBERSECURITY_SKILLS_SELECTION.md`. Production-volume sync is
   a separate step and awaits explicit owner approval.
2. ~~Evaluate OpenViking's storage/service requirements against the same
   no-new-services rule.~~ **Done 2026-12-20:** evaluated in
   `docs/phase07/OPENVIKING_EVALUATION.md`; recommendation — keep NOT STARTED
   (persistent server fails the no-new-services and no-duplicate-truth-store
   constraints; memory improvements continue inside the existing runtime).
   Re-verify live upstream facts before any future approval.
3. Revisit agentmemory only with owner approval for a persistent process.
   (Owner instruction 2026-12-20 confirms the deferral stands.)

## Phase 7B closed — production deployment record (2026-12-20)

**Deployed:** commits `f535bc0`, `a0d3ad5`, `4417d41`, `7c60371` to
`nurturing-embrace/production/sahaya-prod` (deployment `10014c24`, SUCCESS).
Service build configuration was pinned explicitly
(`dockerfilePath=Dockerfile.railway`, `startCommand=/app/deploy/railway/
entrypoint.sh`, restart=ALWAYS/10) after RAILPACK's default builder ignored
`railway.toml` and briefly shipped the legacy Phase-0 image (caught and
corrected within one deployment cycle). A CRLF git-archive regression in
`deploy/railway/entrypoint.sh` was root-caused and permanently fixed
(`*.sh text eol=lf` in `.gitattributes`, commit `7c60371`).

**Production verification (all green):**
- Runtime: supervisor + Lite runtime started; single-instance lock recovered
  from the stale previous deployment; exactly one Telegram poller
  (`telegram_mode=polling`); scheduler started; Token Harbor bridge up with
  the existing ledger intact (334/1000 rolling requests preserved); worker
  proxy listening.
- Data: SQLite on the Railway volume intact (983,040 bytes); owner memories,
  project workspaces, conversation history preserved; all 59 service
  variables present by name (Telegram identity, bridge tokens, budgets,
  sandbox tokens — no value exposure, no rotation).
- Skills: volume tree byte-identical to `skills_repo/` (128 files,
  1,926,951 bytes; 14/14 SHA-256 verified on the four defensive packs;
  170 KB sync-bound headroom preserved).
- Capabilities: routing context now carries `[Active Project]` and
  `[Recent Tasks]` sections (owner-scoped, bounded, fail-open); the
  classifier sees runtime-enabled tools; candidate skill capture verified
  enabled and demonstrated live against the last completed task
  (`task-55444818f5af37da`, 4 artifacts → `skill-candidates/…/SKILL.md`,
  revalidation: zero violations, stored outside the worker skills dir).

**Deferred (owner decision, stands):** agentmemory, OpenViking, official
Hermes Mobile/Desktop/Webapp. No new services, no API-limit changes, no
architecture redesign.

Phase 7C proceeds per the Master Plan (owner-selected real work on the
proven capability set).
