#!/usr/bin/env python3
"""Repeatable Linux (POSIX) cross-process single-instance lock probe.

Exercises the release's own ``apps.run_lite.acquire_single_instance_lock`` /
``release_single_instance_lock`` functions from two processes:

1. child acquires the single-instance lock and announces readiness;
2. parent attempts to acquire while child is alive -> must be refused;
3. child exits abruptly via ``os._exit(0)`` without releasing the lock
   (simulating a crash that leaves the PID/lock file behind);
4. parent immediately attempts to acquire again -> must succeed if the lock is
   crash-safe (flock/fcntl) or stale-PID recovery is implemented.

The probe writes only under --work-dir and never touches any production path.
Windows hosts cannot run this POSIX probe and receive an explicit UNTESTED
status from the harness instead.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _child(release_root: Path, lock_dir: Path) -> int:
    sys.path.insert(0, str(release_root))
    os.chdir(lock_dir)
    from apps import run_lite

    lock = run_lite.acquire_single_instance_lock()
    if lock is None:
        print("LOCK_REFUSED", flush=True)
        return 3
    print(f"LOCK_ACQUIRED {lock}", flush=True)
    # Wait for the parent's signal, then simulate a crash (no cleanup).
    try:
        sys.stdin.readline()
    finally:
        os._exit(0)


def _run(release_root: Path, work_dir: Path) -> dict:
    if os.name != "posix":
        return {"ok": False, "error": "POSIX-only probe (flock/fcntl semantics)"}
    lock_dir = work_dir / "lock_cwd"
    (lock_dir / "data").mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / "data" / "sahayak.lock"
    if lock_file.exists():
        lock_file.unlink()

    release_text = (release_root / "apps" / "run_lite.py").read_text(encoding="utf-8")
    if "fcntl" in release_text or "flock" in release_text:
        lock_mode = "flock/fcntl"
    elif "O_EXCL" in release_text or "O_CREAT" in release_text:
        lock_mode = "O_EXCL PID file"
    else:
        lock_mode = "unknown"

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    child = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--child",
            "--release-root",
            str(release_root),
            "--work-dir",
            str(work_dir),
        ],
        cwd=str(lock_dir),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready_line = ""
        deadline = time.time() + 20.0
        while time.time() < deadline:
            line = child.stdout.readline() if child.stdout else ""
            if line:
                ready_line = line.strip()
                break
            if child.poll() is not None:
                break
            time.sleep(0.05)
        child_ready = ready_line.startswith("LOCK_ACQUIRED")

        sys.path.insert(0, str(release_root))
        os.chdir(lock_dir)
        from apps import run_lite

        parent_during = run_lite.acquire_single_instance_lock()
        contention_refused = parent_during is None

        if child.stdin:
            try:
                child.stdin.write("crash\n")
                child.stdin.flush()
            except OSError:
                pass
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
        crashed_rc = child.returncode
        pid_file_left = lock_file.exists()

        parent_after = run_lite.acquire_single_instance_lock()
        crash_reacquired = parent_after is not None
        if parent_after is not None:
            run_lite.release_single_instance_lock(parent_after)

        stderr_tail = ""
        if child.stderr is not None:
            try:
                stderr_tail = child.stderr.read()[-800:]
            except OSError:
                pass
        return {
            "ok": bool(
                child_ready
                and contention_refused
                and crashed_rc == 0
                and pid_file_left
                and crash_reacquired
            ),
            "lock_mode": lock_mode,
            "child_ready": child_ready,
            "contention_refused": contention_refused,
            "crashed_exit_code": crashed_rc,
            "pid_file_left_after_crash": pid_file_left,
            "crash_reacquired": crash_reacquired,
            "stderr_tail": stderr_tail,
        }
    finally:
        if child.poll() is None:
            child.kill()
            try:
                child.wait(timeout=5)
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-root", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--out", default="")
    parser.add_argument("--child", action="store_true")
    args = parser.parse_args(argv)
    release_root = Path(args.release_root).resolve()
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    if args.child:
        lock_dir = work_dir / "lock_cwd"
        (lock_dir / "data").mkdir(parents=True, exist_ok=True)
        return _child(release_root, lock_dir)
    try:
        payload = _run(release_root, work_dir)
    except BaseException as exc:
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if args.out:
        Path(args.out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
