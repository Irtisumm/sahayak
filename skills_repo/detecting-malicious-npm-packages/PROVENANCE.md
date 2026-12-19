# Provenance — detecting-malicious-npm-packages skill

- **Upstream:** https://github.com/mukul975/Anthropic-Cybersecurity-Skills
- **Pinned commit:** `87435c9b130524649ac81fbc06a886d074600ba5` (main, fetched 2026-12-20)
- **Skill version:** 1.0 (`SKILL.md` frontmatter)
- **License:** Apache-2.0 (upstream `LICENSE` retained in this directory)
- **Upstream nature:** community project independent of Anthropic (Master Plan §Phase 7B)

## What was adopted

- `SKILL.md` — procedure: triage npm packages and lockfiles for install-script
  malware, credential exfiltration and worming behavior (GuardDog, manual
  tarball inspection, sandboxed detonation).
- `scripts/agent.py` — verbatim upstream helper the `SKILL.md` body calls
  (`python scripts/agent.py --package some-pkg --version 1.2.3 …`). Reviewed:
  standard library only (argparse/json/re/shutil/subprocess/tarfile/tempfile/
  urllib); performs static pattern triage of package metadata/tarballs
  (child_process, exec/spawn/eval, base64 payloads, process.env reads); the
  optional GuardDog scan is skipped when the tool is absent.
- `LICENSE` — verbatim upstream Apache-2.0 text.

## What was pruned and why

- `references/` — not referenced by the `SKILL.md` body; kept out to respect
  the worker skills-sync bound (see the selection document).

## Review note

Defensive-only selection (vetting dependencies before adoption, incident
investigation). Dynamic detonation steps in the procedure must run only inside
the Railway sandbox worker (contained filesystem/network), never on the host
or the Lite runtime container. See the selection document for the full review.
