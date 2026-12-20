# Provenance — scientific-writing skill

- **Upstream:** https://github.com/K-Dense-AI/scientific-agent-skills
- **Pinned commit:** `157fc7b` (main, fetched 2026-12-20)
- **Skill version:** per `SKILL.md` frontmatter (`metadata.version`)
- **License:** MIT (upstream repository `LICENSE` retained in this directory)
- **Upstream nature:** community project (K-Dense Inc.); individual skills reviewed
  before adoption (Sahayak sprint 2026-12-20, specialist 02/04 workstream)

## What was adopted

- `SKILL.md` — procedure: evidence-traceable scientific writing with claim
  auditing, reference checking and consistency validation.
- `scripts/` — all nine stdlib-only tools (`audit_claims.py`,
  `check_consistency.py`, `check_references.py`, `lint_manuscript.py`,
  `scaffold_manuscript.py`, `select_reporting_guidelines.py`,
  `validate_authorship.py`, `validate_manifest.py`, `_common.py`). Verified
  stdlib-only imports (`argparse`, `csv`, `hashlib`, `json`, `math`, `re`,
  `unicodedata`, `pathlib`) — they run fully offline inside the worker
  Sandbox, which is exactly where report validation must happen.

## What was pruned and why

- `references/` (~84 KB) and `assets/` (~50 KB) — not required by the adopted
  scripts; kept out to stay within the 2 MB worker skills-sync bound.

## Review note

This skill provides the agent's report VALIDATION layer: claims must be
traceable to sources before delivery, and the offline checkers fail closed.
No network, credentials or permission grants are required.
