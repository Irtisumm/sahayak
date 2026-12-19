# Provenance — implementing-secrets-scanning-in-ci-cd skill

- **Upstream:** https://github.com/mukul975/Anthropic-Cybersecurity-Skills
- **Pinned commit:** `87435c9b130524649ac81fbc06a886d074600ba5` (main, fetched 2026-12-20)
- **Skill version:** 1.0 (`SKILL.md` frontmatter)
- **License:** Apache-2.0 (upstream `LICENSE` retained in this directory)
- **Upstream nature:** community project independent of Anthropic (Master Plan §Phase 7B)

## What was adopted

- `SKILL.md` — procedure: integrate gitleaks / trufflehog secret scanning into
  CI/CD pipelines (defensive secret-hygiene for the owner's authorized systems).
- `LICENSE` — verbatim upstream Apache-2.0 text.

## What was pruned and why

- `references/` — deep-dive pages; the `SKILL.md` body never references them,
  and the worker skills-sync bound (2 MB raw across the whole synced skills
  directory) is nearly full (see `docs/phase07/CYBERSECURITY_SKILLS_SELECTION.md`).
- `scripts/` — helper scripts the `SKILL.md` body does not call.

## Review note

Defensive-only selection (no offensive techniques, no permission grants, no
credential handling). The skill assumes gitleaks/trufflehog may be installed in
the execution environment; when absent, the documented manual review steps
still apply. See the selection document for the full review record.
