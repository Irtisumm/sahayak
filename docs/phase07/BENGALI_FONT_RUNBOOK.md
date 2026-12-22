# Bengali font — worker image and checkpoint runbook

Date: 2026-12-20. Purpose: make Bengali render correctly in worker-produced
PDFs (and HTML/Chromium previews) instead of the empty-box fallback observed
in `docs/phase07/acceptance/evidence/task-47c1dd8ddc8f0d8b/report.pdf`.

## What was added to the repository

- `deploy/phase05-acceptance/fonts/`
  - `NotoSansBengali-Regular.ttf` and `NotoSansBengali-Bold.ttf` — static
    instances (141 KB each) generated from the variable font with
    `fonttools varLib.instancer` (`wght=400` / `wght=700`, `wdth=100`).
    Static instances are used because ReportLab `TTFont`/pdfmetrics embedding
    is reliable with static TTFs; the variable font is kept for fontconfig.
  - `NotoSansBengali-VF.ttf` — upstream variable font (463 KB).
  - `OFL.txt` — SIL Open Font License 1.1 (upstream `google/fonts` copy).
  - `METADATA.pb` — upstream metadata (name, designer, license, date_added).
- `deploy/phase05-acceptance/Dockerfile.browser` — new layer:
  `apt-get install fontconfig`, `COPY fonts/ /usr/local/share/fonts/sahayak-bengali/`,
  `fc-cache -f`, and a build-time assertion `fc-list | grep -qi bengali`.

Font provenance: `google/fonts` repository, `ofl/notosansbengali`
(`NotoSansBengali[wdth,wght].ttf`, 463,668 bytes, OFL 1.1,
"Copyright 2022 The Noto Project Authors").

## Rebuild steps (image → checkpoint)

The production Sandbox checkpoint is built from `hermes-worker:zk4417-browser`
(see `deploy/railway/sandbox_checkpoint_task.py`, `WORKER_IMAGE` constant).
The worker image chain is:

1. `hermes-worker:zk4417` (base, Hermes pinned)
2. `hermes-worker:zk4417-acceptance` — `Dockerfile` + `requirements.txt`
3. `hermes-worker:zk4417-browser` — `Dockerfile.browser` (now with the font layer)

Steps:

1. Build the extended image locally (or inside a Sandbox with Docker, as was
   done for the existing checkpoints):
   `python deploy/phase05-acceptance/run_acceptance.py --build-image`
   — this builds the acceptance image from the `deploy/phase05-acceptance`
   context (`Dockerfile`, `requirements.txt`). The browser extension is
   `docker build -f deploy/phase05-acceptance/Dockerfile.browser -t hermes-worker:zk4417-browser deploy/phase05-acceptance`.
2. Verify inside the built image:
   `docker run --rm hermes-worker:zk4417-browser fc-list | grep -i bengali`
   and a tiny ReportLab smoke test embedding `NotoSansBengali-Regular.ttf`.
3. Capture the checkpoint from a running Sandbox created from the rebuilt image
   (same procedure that produced `sahaya-hermes-worker-v8` … `v11`):
   create a Sandbox from the previous checkpoint, `docker load`/build the new
   image inside it, then run
   `railway sandbox checkpoint create sahayak-hermes-worker-v12 --id <sandbox>`.
   Keep `v11` intact as the rollback target.
4. Point production at the new checkpoint via the existing
   `SAHAYAK_SANDBOX_CHECKPOINT` variable (default remains
   `sahaya-hermes-worker-v8` in `scripts/railway_sandbox_task_runner.py`; the
   service env currently selects the active checkpoint).
5. Verify one research task: the runtime guard now instructs the worker to
   detect the font (`fc-list | grep -i bengali`) and embed it for Bengali text,
   falling back to an English PDF when absent.

## Rollback

Delete the `SAHAYAK_SANDBOX_CHECKPOINT` override (or set it back to
`sahaya-hermes-worker-v11`). No database or volume change is involved.

## Status in this sprint (2026-12-22)

- **Built and deployed:** `sahaya-hermes-worker-v12` (2026-12-22 01:07 UTC
  capture after the final image retag) contains:
  - Noto Sans Bengali (Regular/Bold static 141 KB + VF) in
    `/usr/local/share/fonts/sahayak-bengali/` with `fc-list | grep -qi bengali`
    asserted at build time (12 matches verified in a fresh v12 Sandbox);
  - `browser-harness` 0.1.16 (live `browser_exec` navigation + 98 KB screenshot
    verified in a production-like container; the three Hermes harness tests that
    fail are identical on v11/0.1.13 — a pre-existing test-home guard, not a
    regression);
  - `uharfbuzz` 0.57.0 in both worker interpreters; HarfBuzz shapes `ক্ষ`
    (3 codepoints) into 1 glyph, and fpdf2 `set_text_shaping(True)` output
    embeds `NotoSansBengali` and renders non-blank (verified with pypdfium2).
- **Production:** `SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v12`
  (v11 untouched as the rollback target). `SAHAYAK_TASK_RESEARCH_PROXY` set to
  `http://sahayak-research-proxy.railway.internal:3128`; the runner ships the
  current `sandbox_checkpoint_task.py` + `run_acceptance.py` into `/opt/sahayak`
  per session, so the worker gets `HTTP(S)_PROXY` with
  `NO_PROXY=127.0.0.1,localhost,host.docker.internal,railway.internal` and
  Chromium gets `--proxy-server` via `browser.chromium_args` (verified in a
  production-like container: live proxy navigates, dead-proxy control fails).
- **Live result:** the corrected university report produced a 16-page
  `report.pdf` with a correctly shaped Bengali summary page (visual check via
  pypdfium2 render) and an English Corrections page; the Bengali page's first
  script used `cell()` (no wrap) and clipped the right margin — the promoted
  `bengali-pdf-report` skill records the fix (`multi_cell`).
