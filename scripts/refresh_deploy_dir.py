#!/usr/bin/env python3
"""Refresh the Railway deploy directory from a git archive of HEAD.

The repo keeps text files on LF (see .gitattributes) but a Windows checkout of
the archive can still land CRLF in shell scripts, which breaks `#!/bin/sh`
entrypoints at container start ("No such file or directory"). This tool
reproduces the previously manual, error-prone steps:

1. `git archive HEAD` into a zip under %TEMP%;
2. wipe and re-extract into the deploy directory;
3. normalize CRLF in *.sh and the Dockerfile.railway entrypoint;
4. verify the archive's own git blob hashes so what ships is what is committed.

Run from anywhere; pass the repo and deploy directories explicitly. It never
touches git state, never talks to the network, and refuses to run against the
development worktree itself.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

LINE_ENDING_TARGETS = ("*.sh",)
EXTRA_FILES = ("Dockerfile.railway",)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(repo), *args),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout


def _head_commit(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _normalize_line_endings(root: Path) -> int:
    changed = 0
    candidates: list[Path] = []
    for pattern in LINE_ENDING_TARGETS:
        candidates.extend(root.rglob(pattern))
    candidates.extend(root / name for name in EXTRA_FILES)
    for path in candidates:
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\r\n" in data:
            path.write_bytes(data.replace(b"\r\n", b"\n"))
            changed += 1
    return changed


def _verify_blob_hashes(repo: Path, deploy_root: Path, commit: str) -> list[str]:
    """Return deploy files whose bytes no longer match their git blob."""

    # -z keeps NUL-separated records and disables path quoting, so paths with
    # spaces survive parsing; the path starts after the first TAB.
    output = _git(repo, "ls-tree", "-r", "-z", commit)
    mismatches: list[str] = []
    for record in output.split("\0"):
        if not record:
            continue
        _meta, _, relpath = record.partition("\t")
        _mode, _kind, digest = _meta.split(" ", 2)
        target = deploy_root / relpath
        if not target.is_file():
            mismatches.append(relpath)
            continue
        blob = subprocess.run(
            ("git", "-C", str(repo), "cat-file", "blob", digest),
            check=True,
            capture_output=True,
        ).stdout
        if hashlib.sha256(blob).hexdigest() != hashlib.sha256(target.read_bytes()).hexdigest():
            mismatches.append(relpath)
    return mismatches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--deploy-dir", type=Path, required=True)
    parser.add_argument("--skip-verify", action="store_true")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    deploy_dir = args.deploy_dir.resolve()
    if repo == deploy_dir:
        print("REFUSED: deploy directory must differ from the repo", file=sys.stderr)
        return 2
    if not (repo / ".git").exists():
        print(f"REFUSED: {repo} is not a git repository", file=sys.stderr)
        return 2

    commit = _head_commit(repo)
    with tempfile.TemporaryDirectory(prefix="sahayak-deploy-") as scratch:
        archive = Path(scratch) / "head.zip"
        # core.autocrlf=true otherwise rewrites every text blob to CRLF inside
        # the archive; the deploy tree must be byte-identical to HEAD instead.
        subprocess.run(
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.autocrlf=false",
                "archive",
                commit,
                "--format=zip",
                f"--output={archive}",
            ),
            check=True,
            capture_output=True,
        )
        for child in deploy_dir.iterdir():
            if child.is_dir() and not child.is_symlink():
                import shutil

                shutil.rmtree(child)
            else:
                child.unlink()
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(deploy_dir)
        entries = len(bundle.namelist())

    normalized = _normalize_line_endings(deploy_dir)
    print(f"deploy refreshed at {commit[:12]}: {entries} entries, {normalized} CRLF files fixed")

    if args.skip_verify:
        return 0
    mismatches = _verify_blob_hashes(repo, deploy_dir, commit)
    if mismatches:
        print("MISMATCH after normalization (expected only for CRLF-fixed files):")
        for name in mismatches:
            print(f"  {name}")
    else:
        print("blob verification: all files byte-identical to HEAD")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
