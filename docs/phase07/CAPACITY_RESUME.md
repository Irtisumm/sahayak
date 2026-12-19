# Phase 7A capacity-resume checklist

Current state (2026-12-19T03:48Z, deployment
`92f3222c-3b98-4fc8-a396-f7a511d7b6ad`): production, checkpoint
`sahaya-hermes-worker-v8`, rolling authorization **437/1000 requests**
($0.180776 used). Do not reset, raise, renew or bypass the rolling
authorization.

## Capacity

The owner raised the rolling ceiling to 1000 without resetting usage. No capacity wait is required; the remaining gaps are capability/integration evidence, not API capacity.

## 1. No-URL research (one synthesis request; fetch uses no model)

```
/research TU Darmstadt M.Sc. IT Security
/research BTU Cottbus M.Sc. Cyber Security official tuition deadline
/research Saarland University M.Sc. Cybersecurity official admission
```

Acceptance: report delivered with >=2 verified official sources and full URLs;
if discovery yields no topic-matching official source, the bot must say so and
must not fabricate a report. Discovery is already live-verified for TU
Darmstadt, Saarland and BTU Cottbus.

## 2. React/backend live build (~3-4 generation requests)

Use `/build new` with a small React/Vite request, then a follow-up
`/build <project_id> ...`. The worker has Node 20/npm; `coding_react.py` supplies
the bounded command plan. Acceptance: install/build/test output parsed
honestly, immutable version 1 and 2, ZIP delivered, no public deployment.
The same install/build/test/preview sequence already passes on a real local
fixture; this run proves the bot path.

## 3. Browser approval-controlled form

The real Chromium form test inside `hermes-worker:zk4417-browser` passed:
preview did not submit, submit without approval raised `ApprovalRequired`,
approved submit reached the server, screenshot recorded. Remaining live check:
drive the same flow as a production task on a permitted local/test surface, with
a screenshot and filled-field preview in Telegram. No CAPTCHA bypass and no
external side effect before approval.

## 4. Live pause / cancel / restart

Cancellation is proven with a real runner: cancelled in 0.3–0.38 s, durable
status `cancelled`, runner tree gone. Restart recovery is proven with a forced
`taskkill /F /T` of a live task process: progress retained, decision `resume`,
record marked `failed` with `interrupted`, no unverified artifacts claimed.

Pause/resume is wired and proven locally with a real heartbeat runner:
`/taskpause` suspended the launcher and child (2 processes) and froze the
heartbeat; `/taskresume` continued it, with the durable paused flag updated.
Checkpoint resume is also proven locally: after a forced kill, the verified
artifact and checkpoint were seeded into a new workspace, the `/workspace/...`
continuation prompt was accepted, and the resumed runner completed successfully.

Remaining live check: exercise `/taskpause`, `/taskresume` and a
checkpoint-resumed task through the deployed Telegram worker. The pause-aware
timeout extends the deadline by the suspended duration, but a very long pause
still occupies one of the two task slots.

## 5. Independent review

Use a fresh reviewer with read-only production/DB access. Check owner scoping,
approval enforcement, artifact hashes, budget accounting, no secret-path
delivery, and that no unproven capability is reported as complete.
