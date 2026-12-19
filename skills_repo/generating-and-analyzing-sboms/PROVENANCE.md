# Provenance — generating-and-analyzing-sboms skill

- **Upstream:** https://github.com/mukul975/Anthropic-Cybersecurity-Skills
- **Pinned commit:** `87435c9b130524649ac81fbc06a886d074600ba5` (main, fetched 2026-12-20)
- **Skill version:** 1.0 (`SKILL.md` frontmatter)
- **License:** Apache-2.0 (upstream `LICENSE` retained in this directory)
- **Upstream nature:** community project independent of Anthropic (Master Plan §Phase 7B)

## What was adopted

- `SKILL.md` — procedure: generate CycloneDX/SPDX SBOMs (Syft), correlate CVEs
  (Grype), sign/attest (Cosign); dependency inventory for supply-chain risk.
- `LICENSE` — verbatim upstream Apache-2.0 text.

## What was pruned and why

- `references/` and `scripts/` — not referenced by the `SKILL.md` body; kept
  out to respect the worker skills-sync bound (see the selection document).

## Review note

Defensive-only selection. The procedure names tools (Syft/Grype/Cosign) that
may not be installed in the Railway sandbox worker image; the skill is adopted
for its decision guidance (what to inventory, how to gate releases) and
degrades to advisory output when tooling is absent.
