# Phase 7B — OpenViking evaluation (no-deployment recommendation)

Date: 2026-12-20 · Scope: evaluation only, per `PHASE7B_INTEGRATIONS.md`
"Next #2" and Master Plan §Phase 7B. **No deployment, no new service, no code
change.** Owner authorization is required before any deployment decision.

## What is being evaluated

[volcengine/OpenViking](https://github.com/volcengine/OpenViking) — Master Plan
record: an agent memory/knowledge server with hierarchical context retrieval
(project files, verified research, skills). License posture per the Master Plan
record: the server is AGPL-3.0; component licenses vary, including Apache-2.0
SDKs.

> Verification note: the evaluation below is derived from the Master Plan
> record and repository-verified context. Live upstream facts (current
> version, exact service ports, storage engines, model requirements) could not
> be re-verified on 2026-12-20 — outbound web fetch was unavailable in this
> environment. Re-verify against the upstream repository before any approval.

## Evaluation against the Phase 7B constraints

| Constraint (Master Plan §9 / owner instruction) | OpenViking impact |
| --- | --- |
| No new hosted services without owner approval | **Fails.** It is a persistent server (daemon + storage), i.e. a topology change exactly like the `agentmemory` case that was already deferred for this reason |
| No duplicate truth stores | **Risks failure.** The runtime already owns durable memory (SQLite records authoritative; `migrations/versions/0008_intelligent_memory.py`, `0009_memory_embeddings.py` semantic layer; Stage A recall/forgetting workflows). A second knowledge store would create a second truth for the same facts |
| SQLite records stay authoritative | **Risks failure.** Retrieval would span two stores with independent deletion/forgetting semantics — the exact "stale retrieval, broken deletion" failure mode §129 warns about |
| No unapproved provider/model spend | **Risk.** Self-hosting requires an embedding model service and, for image content, a vision model service — new provider usage needing measurement and approval |
| Preserve architecture / topology | **Fails for now.** The production container is a supervised single process; adding a knowledge server changes the runtime shape |

## License review (obligations if it were ever adopted)

- **AGPL-3.0 server:** running it unmodified for the owner's own single-tenant
  use does not, by itself, trigger the AGPL network-copyleft obligations that
  apply when the work is *offered* as a network service to third parties.
  However: modifying the server, or building a distributed product around it,
  pulls AGPL source obligations for that server code. Bundling it into the
  Sahayak container image means shipping AGPL code inside the deployment
  artifact — acceptable for private owner use, but it must be recorded, and
  the image's OSS bill of materials updated.
- **Apache-2.0 SDK components:** safe to use with attribution + NOTICE
  preservation; no copyleft.
- Decision-relevant summary: self-host for the owner alone is legally
  low-risk; any multi-tenant or productized exposure is not approved scope
  anyway.

## Resource shape (to measure if ever unblocked)

A persistent daemon process (RAM/CPU on Railway), a storage volume, and an
embedding service call path (latency + provider cost on every write/read of
semantic content), plus a vision service path if image content is in scope.
This is the same class of cost that deferred `agentmemory` (persistent Node ≥20
daemon on :3111) — and OpenViking adds model-service requirements on top.

## Recommendation

**Keep OpenViking NOT STARTED.** It fails the no-new-services and
no-duplicate-truth-store constraints as the architecture stands, and its
benefits overlap with the memory improvements already in flight inside the
existing runtime (intelligent memory migration, embeddings, extraction and
retrieval modules in the Phase 6/7 line). Re-visit only if:

1. the owner explicitly approves a persistent memory/knowledge **service**,
2. the agentmemory-vs-OpenViking comparison (Master Plan §129) is run on the
   existing project-recall and forgetting workflows, and
3. upstream requirements (version, ports, storage, model services) are
   re-verified against the live repository.

Until then, the "memory improvements" priority is served inside the existing
architecture — no new store, no new service, existing records stay
authoritative.

## Companion decision recorded

`agentmemory` remains **deferred** (persistent Node daemon = topology change;
its Hermes plugin also requires Hermes ≥ 0.21.6 vs the pinned `vgit.d569a99`).
This evaluation does not change that.
