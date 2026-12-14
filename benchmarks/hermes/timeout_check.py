"""Verify that an adapter timeout kills the WHOLE Hermes process tree.

`subprocess.run(timeout=…)` only kills the direct child; Hermes re-execs itself
in a python grandchild, so a naive implementation leaks an orphan that keeps its
handle on the model. This script proves the adapter does not leak.

Usage:
    HERMES_EXE=".../.venv/Scripts/hermes.exe" python benchmarks/hermes/timeout_check.py

Exit 0 = timed out AND no new Hermes process survived.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))

from core.hermes_adapter import HermesAdapter, HermesUnavailable  # noqa: E402

TIMEOUT_SECONDS = 6.0

_PS_QUERY = (
    "Get-CimInstance Win32_Process | "
    "Where-Object { $_.CommandLine -like '*hermes*' "
    "-and $_.Name -notin @('bash.exe','powershell.exe','pwsh.exe','conhost.exe') } | "
    "Select-Object -ExpandProperty ProcessId"
)


def hermes_pids() -> list[int]:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", _PS_QUERY],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return sorted({int(token) for token in result.stdout.split() if token.strip().isdigit()})


def main() -> int:
    before = hermes_pids()
    print(f"pids_before = {before}")

    adapter = HermesAdapter(timeout_seconds=TIMEOUT_SECONDS)
    started = time.perf_counter()
    try:
        adapter.ask("Write a 400 word essay about rivers. Do not call any tool.")
    except HermesUnavailable as exc:
        elapsed = time.perf_counter() - started
        print(f"timed_out_after_s = {elapsed:.1f}")
        print(f"error = {exc}")
    else:
        print("FAIL: the request finished before the timeout; nothing to verify")
        return 1

    # A process can still be visible for a moment after taskkill. Poll until the
    # set is stable, and only then judge. Anything that persists for 15 s is a
    # genuine leak, not a dying child.
    deadline = time.perf_counter() + 15.0
    leaked = [pid for pid in hermes_pids() if pid not in before]
    while leaked and time.perf_counter() < deadline:
        time.sleep(1.5)
        leaked = [pid for pid in hermes_pids() if pid not in before]

    after = hermes_pids()
    print(f"pids_after = {after}")
    print(f"leaked_processes = {leaked}")
    if leaked:
        detail = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | Where-Object { "
                + ",".join(f"$_.ProcessId -eq {pid}" for pid in leaked)
                + " } | Select-Object ProcessId,Name,CommandLine | Format-List",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        print(detail.stdout[:800])
    print(f"tree_kill_ok = {not leaked}")
    return 0 if not leaked else 1


if __name__ == "__main__":
    raise SystemExit(main())
