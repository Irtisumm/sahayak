# Provenance — diagram-design skill

- **Upstream:** https://github.com/cathrynlavery/diagram-design
- **Pinned commit:** `ff5f21a83c6d9376c111024d0fa8f375c01627fd` (main, fetched 2026-12-19)
- **Skill version:** 2.6 (`SKILL.md` frontmatter)
- **License:** MIT (upstream `LICENSE` retained in this directory)

## What was adopted

The portable Agent Skill tree, unchanged in substance:

- `SKILL.md` — procedure, type selection, self-check contract
- `references/` — 74 semantic/type references and presets
- `scripts/` — 12 stdlib/helper scripts (incl. `self_check.py`, exporters, import extractors)
- `assets/` — page templates and the icon library that the references use

## What was pruned and why

`assets/example-*.html` and `assets/index.html` (the gallery) were removed.
They are demonstration pages, not procedure, and the full tree is 7.0 MB.
Sahayak's sandbox runner syncs the whole skills directory into each worker
with a hard bound of **2 MB uncompressed** (`scripts/railway_sandbox_task_runner.py`,
`_encode_skills_dir`), so the adopted tree must stay under that bound.
A few references still mention the gallery/example files by name; those are
descriptive links only and are not needed for diagram generation.

Adopted size: 97 files, 1.74 MB uncompressed.

## Integration point

The skill is copied to the production volume at
`/data/sahayak/hermes-skills/diagram-design` (the `SAHAYAK_TASK_SKILLS_DIR`
location set by `deploy/railway/entrypoint.sh`). The existing sandbox runner
archives that directory and extracts it into `/workspace/skills`; no core
application code was changed.

## Behavior notes

- Upstream `SKILL.md` already defines unattended-run behavior: when no user can
  answer during a run, use the shipped default skin and state beside the
  deliverable that it uses the default and can be restyled.
- Output is one self-contained HTML file with inline SVG; `scripts/self_check.py`
  verifies the accessibility/safety contract with no third-party dependencies.
- No network calls are made by the skill procedure itself; optional exporters
  and importers only run when explicitly invoked.

## Rollback

Delete `/data/sahayak/hermes-skills/diagram-design` on the production volume.
No schema, config, or database change is involved.
