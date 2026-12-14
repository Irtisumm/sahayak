# Cloud provider evaluation — memory layer (architecture level only)

**Status: evaluation only.** No cloud resource was created, no credential was
requested, no data was uploaded, and nothing is integrated. Written sequentially
by the Lead after the delegated sub-agent dispatch failed (provider error). Local
SQLite remains the default and only active backend.

> Pricing/quota figures are deliberately NOT asserted here. Cloud free tiers
> change often; every number below marked "verify" must be re-checked at
> evaluation time against the provider's current documentation.

## 1. Supabase (managed Postgres + optional pgvector)

- **Compatibility:** high. The project already targets SQLAlchemy 2 async +
  Alembic, so a managed Postgres is the least-friction external store: the same
  models and migrations apply. pgvector fits the existing `Vector(768)` column
  convention.
- **Privacy:** personal memory would leave the host. Requires per-user row-level
  security, encryption at rest (provider-default), and an explicit opt-in.
- **Portability:** good — standard Postgres dump/restore moves out cleanly.
- **Free tier:** exists, but limits (rows/bandwidth/pause-on-inactivity) must be
  verified; a paused project is a reliability risk for an always-on agent.
- **Migration:** additive Alembic steps already exist (`0008`); a managed target
  needs `alembic upgrade head` plus backfill from local SQLite.
- **Biggest risk:** data residency + a paused free-tier project stalling recall.
- **Verdict:** RECOMMENDED FOR LATER EVALUATION (as an *optional* mirror/backup,
  not the default).

## 2. Cloudflare D1 (edge SQLite)

- **Compatibility:** medium. D1 is SQLite-like, which matches the project's LITE
  target, but the driver story differs: async SQLAlchemy would need a shim or a
  separate D1-specific store implementation behind `MemoryStore`.
- **Privacy:** data at the edge; regional behaviour must be verified.
- **Free tier:** verify row-read/write allowances; an agent that reads memory on
  every turn can exhaust small quotas quickly.
- **Migration:** would require a second store implementation and a sync path;
  not free.
- **Biggest risk:** a second persistence path to keep consistent (dual-write
  correctness).
- **Verdict:** NEEDS INVESTIGATION (only if edge latency becomes a requirement).

## 3. Cloudflare Vectorize (vector index)

- **Compatibility:** it is an index, not a database — it composes with an
  `EmbeddingProvider`. Dimension must match the chosen model.
- **Privacy:** vectors can leak information about content; must be optional and
  clearly disclosed.
- **Free tier:** verify index count/dimension/query allowances.
- **Migration:** requires embeddings to exist first (the current default provider
  is null → degraded keyword mode), so this is blocked on a model decision.
- **Biggest risk:** it cannot be the only retrieval path — the zero-cloud path
  must keep working.
- **Verdict:** NEEDS INVESTIGATION (strictly optional, after embeddings ship).

## 4. Cloudflare R2 (object storage)

- **Compatibility:** suitable only for **encrypted backup/export** of memory, not
  for primary storage or retrieval.
- **Privacy:** an export contains personal memory; must be client-side encrypted
  before upload.
- **Free tier:** verify storage/egress; egress-free is a genuine advantage.
- **Migration:** none for the live path; backup/restore tooling only.
- **Biggest risk:** turning a backup copy into an unmanaged second source of
  personal data.
- **Verdict:** RECOMMENDED FOR LATER EVALUATION (backup/export only).

## Comparison

| Criterion | Supabase | D1 | Vectorize | R2 |
|---|---|---|---|---|
| Portability | High (Postgres) | Medium | Low (index only) | High (blobs) |
| Privacy risk | Medium | Medium | Medium | Medium (if unencrypted) |
| Free-tier risk | Medium (pause) | Medium-High (quotas) | Medium | Low-Medium |
| Migration cost | Low (same SQL) | High (new store) | Medium (needs model) | None (path) |
| Lock-in risk | Low | High | High | Low |

## Recommended posture

1. **Local SQLite stays the default and the only active memory backend.**
2. Any cloud backend is **optional, off by default, and opt-in per provider**,
   behind the existing `MemoryStore` / `EmbeddingProvider` interfaces.
3. **Zero-cloud retrieval must always work** (current degraded keyword +
   structured mode), and it must be labelled as such — never as semantic search.
4. Before any cloud adoption: re-verify quotas, decide encryption and residency,
   and prove an exit path back to local-only.
5. Per AGENTS.md, a cloud integration is a major infrastructure change and needs
   explicit owner approval.