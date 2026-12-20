# Provenance — citation-management skill

- **Upstream:** https://github.com/K-Dense-AI/scientific-agent-skills
- **Pinned commit:** `157fc7b` (main, fetched 2026-12-20)
- **Skill version:** 2.3 (`SKILL.md` frontmatter `metadata.version`)
- **License:** MIT (upstream repository `LICENSE` retained in this directory)
- **Upstream nature:** community project (K-Dense Inc.); reviewed before
  adoption (Sahayak sprint 2026-12-20)

## What was adopted

- `SKILL.md` — procedure: citation discipline for research deliverables —
  prefer primary sources, verify metadata, never invent references, include
  full source URLs with access context.
- `scripts/_common.py`, `scripts/format_bibtex.py` — stdlib-only BibTeX
  formatting/validation helpers.

## What was pruned and why

- `scripts/search_google_scholar.py` and the remaining `scripts/` that import
  `requests` or `scholarly` (network clients) — the worker's Python
  environment does not ship those packages, and the research pipeline already
  performs retrieval through the bridge-approved web tools. The procedures
  remain usable with the platform's own fetch tools.
- `references/` and `assets/` — not required by the adopted scripts; kept out
  to respect the 2 MB worker skills-sync bound.

## Review note

No credentials, no permission grants, no new paid APIs. Citation guidance
complements `apps/research_pipeline.py`'s source-evidence grading.
