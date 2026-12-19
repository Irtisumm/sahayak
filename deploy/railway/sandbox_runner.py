#!/usr/bin/env python3
"""Executable entry point for the verified-checkpoint Railway Sandbox harness.

This is NOT yet wired as SAHAYAK_ACCEPTANCE_RUNNER: the ledger in
apps/agent_tasks.py expects the Phase 5 runner CLI plus host artifact/manifest
semantics. Use this harness only after the owner-built checkpoint is verified
to contain the worker image/runner and the bridge-proxy service is deployed on
Railway private networking. See core/hermes_runtime/railway_sandbox.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.hermes_runtime.railway_sandbox import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
