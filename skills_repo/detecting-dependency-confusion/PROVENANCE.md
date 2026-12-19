# Provenance — detecting-dependency-confusion skill

- **Upstream:** https://github.com/mukul975/Anthropic-Cybersecurity-Skills
- **Pinned commit:** `87435c9b130524649ac81fbc06a886d074600ba5` (main, fetched 2026-12-20)
- **Skill version:** 1.0 (`SKILL.md` frontmatter)
- **License:** Apache-2.0 (upstream `LICENSE` retained in this directory)
- **Upstream nature:** community project independent of Anthropic (Master Plan §Phase 7B)

## What was adopted

- `SKILL.md` — procedure: detect/prevent dependency confusion across npm, PyPI
  and Maven; lockfile/manifest audits; source restrictions via `.npmrc`,
  `pip.conf`/`pyproject.toml`, Maven `settings.xml`.
- `scripts/agent.py` — verbatim upstream helper the `SKILL.md` body calls
  (`python scripts/agent.py --path . --ecosystem npm …`). Reviewed: standard
  library only (argparse/json/re/fnmatch/shutil/subprocess/urllib), reads
  manifests locally, queries the official public registries (npmjs.org,
  pypi.org, rubygems.org) for plain package-name status only — no credentials
  are read, sent or logged; optional `confused` cross-validation is skipped
  when the tool is absent.
- `LICENSE` — verbatim upstream Apache-2.0 text.

## What was pruned and why

- `references/` — not referenced by the `SKILL.md` body; kept out to respect
  the worker skills-sync bound (see the selection document).

## Review note

Defensive-only selection. Trade-off inherent to the technique (recorded in the
selection document): checking a private-looking package name against the
public registry reveals that name to the registry operator. Only run for the
owner's authorized repositories.
