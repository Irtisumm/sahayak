# Phase 7B — Anthropic-Cybersecurity-Skills defensive subset (selection record)

Date: 2026-12-20 · Owner instruction: continue Phase 7B (reusable skills,
memory, practical capabilities) with the existing architecture, deployment,
owner data and API budget preserved. Hermes Mobile/Desktop/Webapp stay
deferred; no second assistant; no new services.

## Source and pin

| Item | Value |
| --- | --- |
| Upstream | [mukul975/Anthropic-Cybersecurity-Skills](https://github.com/mukul975/Anthropic-Cybersecurity-Skills) |
| Pinned commit | `87435c9b130524649ac81fbc06a886d074600ba5` (main, fetched 2026-12-20) |
| Library size | 818 skills across 34 security domains (`index.json` v1.1.0) |
| License | Apache-2.0 (verified; per-skill `LICENSE` retained verbatim) |
| Upstream nature | Community project independent of Anthropic (Master Plan §Phase 7B row) |

Master Plan mandate: *"Select reviewed defensive security, secure coding,
dependency and configuration review skills for the owner's authorized systems.
… Preserve existing safety and tool-access boundaries."*

## Selection criteria

1. Defensive or review-oriented procedure only — no exploitation, C2,
   credential access, phishing simulation, malware development or evasion.
2. No permission grants: the procedure must not instruct the worker to elevate
   privileges, disable controls, or touch systems beyond the owner's scope.
3. Relevant to the owner's actual estate: Python/Node repositories, CI/CD
   hygiene, supply-chain review — per the Master Plan's "secure coding,
   dependency and configuration review" wording.
4. Fits the worker skills-sync bound (2 MB raw, whole synced directory)
   without pruning the accepted diagram-design pack and without changing the
   bound (a bound change is a safety-bound decision requiring owner approval).

## Domain-level exclusions (rationale)

Offensive or dual-use domains excluded in full: `red-teaming` / `red-team` /
`penetration-testing` / `offensive-security` / `purple-team`,
`threat-detection` (credential dumping / golden-ticket forgery),
`malware-analysis`, `web-application-security` and `api-security` (exploitation
playbooks), `identity-access-management` (device-code phishing techniques),
`ot-ics-security`, `mobile-security` (pentest-oriented), `hardware-firmware-security`
(Secure Boot bypass / bootkit hunting), `blockchain-security` (exploit
workflows), `ai-security` (LLM red-teaming; guardrail content is preserved in
Sahayak policy, not adopted from this library).

Kept-but-unselected defensive domains (deferred for size, not safety):
`incident-response`, `phishing-defense`, `vulnerability-management`,
`compliance-governance`, `zero-trust-architecture`, `soc-operations`,
`threat-hunting`, `threat-intelligence`, `digital-forensics`,
`ransomware-defense`, `deception-technology`, `cryptography` (defensive
majority), `container-security`, `network-security` (hardening subset).

## Adopted skills (4)

| Skill | Subdomain | SKILL.md | Scripts adopted | Why |
| --- | --- | --- | --- | --- |
| `implementing-secrets-scanning-in-ci-cd` | devsecops | 3,914 B | none referenced | Secret hygiene in CI/CD (gitleaks/trufflehog); directly protects the owner's repositories |
| `generating-and-analyzing-sboms` | supply-chain-security | 7,803 B | none referenced | Dependency inventory + CVE correlation (Syft/Grype/Cosign) for release gating |
| `detecting-dependency-confusion` | supply-chain-security | 12,013 B | `scripts/agent.py` (6,078 B) | npm/PyPI/Maven source-restriction reviews; matches the owner's npm + Python estates |
| `detecting-malicious-npm-packages` | supply-chain-security | 10,618 B | `scripts/agent.py` (6,538 B) | Vetting new npm dependencies (GuardDog/static triage) before they enter a project |

Adopted per pack: verbatim `SKILL.md`, verbatim upstream `LICENSE`,
`PROVENANCE.md` (new), and only the helper scripts the `SKILL.md` body calls.
Upstream `references/` directories and unreferenced `scripts/` are pruned —
the `SKILL.md` bodies do not link them.

## Helper-script review (both `scripts/agent.py`)

- Standard library only (`argparse`, `json`, `re`, `fnmatch`, `shutil`,
  `subprocess`, `tarfile`, `tempfile`, `urllib`); no third-party imports.
- `detecting-dependency-confusion/scripts/agent.py`: reads manifests locally;
  queries official public registries (npmjs.org, pypi.org, rubygems.org) for
  plain package-name HTTP status; optional `confused` cross-validation skipped
  when absent. No credential read, send or logging.
- `detecting-malicious-npm-packages/scripts/agent.py`: static triage of
  package metadata/tarballs against install-script malware patterns
  (`child_process`, `exec`/`spawn`/`eval`, base64 payloads, `process.env`
  reads); optional `guarddog` scan skipped when absent.
- Known trade-off (recorded in the affected skill's PROVENANCE.md): a
  dependency-confusion check reveals a private-looking package name to the
  public registry operator. Authorized repositories only.

## Size budget (worker skills-sync bound)

| | Files | Bytes |
| --- | --- | --- |
| `skills_repo` before | 99 | 1,826,411 |
| Adopted packs (total) | +14 | ~96,400 |
| **`skills_repo` after** | ~113 | ~1,922,800 |
| Runner bound | — | 2,097,152 (2 MB raw) |
| **Remaining headroom** | — | **~174,000** |

No bound change; diagram-design untouched. `tests/test_cybersecurity_skills.py`
enforces the whole-repo bound so future adoptions fail loudly at the limit.

## Runtime context and limitations

- Railway sandbox workers do not bundle gitleaks, trufflehog, Syft, Grype,
  Cosign, GuardDog or `confused`. The adopted procedures are decision
  guidance; the helper scripts degrade gracefully (optional-tool steps skip).
- Any dynamic detonation step (running an untrusted package) is permitted only
  inside the Railway sandbox worker (`/workspace`), never on the host or the
  Lite runtime container — consistent with `docs/phase07/BROWSER_GAP.md`
  containment and the existing worker policy.
- No permission grants: none of the adopted procedures requires elevated
  access, and Sahayak's existing approval gate and tool policy still gate any
  worker action.

## Deployment and rollback (pending owner approval)

- Production path: `/data/sahayak/hermes-skills/<skill-name>/` (same mechanism
  as diagram-design; the sandbox runner archives `SAHAYAK_TASK_SKILLS_DIR`
  into each worker under `/workspace/skills`).
- **Not yet deployed** — the volume sync is a production change and waits for
  explicit owner approval. Verification on deploy: per-file SHA-256 manifests
  identical between `skills_repo/` and the volume, plus the runner bound check.
- Rollback: delete the four directories from `skills_repo/` and from the
  production volume path; no application code is affected.
