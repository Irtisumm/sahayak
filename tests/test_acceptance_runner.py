"""Deterministic tests for the Sahayak acceptance runner + worker image plumbing.

The runner lives in the hermes-dev workspace (outside the candidate worktree):

    C:/Users/ASUS OLED/projects/hermes-dev/acceptance/run_acceptance.py

It is loaded by path so the tests stay in the candidate worktree's tests/ suite
without copying code. NO docker call, NO model call, NO network, NO secrets:
docker invocations are verified as pure argv builders or through injected fake
process runners; the live-mode orchestration test mocks the docker CLI.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_RUNNER_PATH = Path(
    os.environ.get(
        "ACCEPTANCE_RUNNER_PATH",
        str(
            Path(__file__).resolve().parents[1]
            / "deploy"
            / "phase05-acceptance"
            / "run_acceptance.py"
        ),
    )
)
if not _RUNNER_PATH.is_file():
    pytest.skip(f"acceptance runner not found at {_RUNNER_PATH}", allow_module_level=True)


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sahayak_acceptance_runner", _RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves cls.__module__ via sys.modules during class creation.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ra: Any = _load_runner()
CONTEXT_DIR = _RUNNER_PATH.parent


def _completed(
    argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[Any]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _assert_sha_entry(task_dir: Path, entry: dict[str, Any]) -> None:
    target = task_dir / entry["path"]
    assert target.is_file(), f"missing manifest file {entry['path']}"
    assert entry["size"] == target.stat().st_size
    assert entry["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------------------
# Task catalog + prompts
# ---------------------------------------------------------------------------------------


def test_task_catalog_has_seven_bengali_prompts() -> None:
    tasks = ra.TASKS
    assert len(tasks) == 7
    assert [t.number for t in tasks] == [1, 2, 3, 4, 5, 6, 7]
    assert len({t.key for t in tasks}) == 7
    for task in tasks:
        assert task.title.strip()
        assert "/workspace" in task.prompt
        assert any("\u0980" <= ch <= "\u09ff" for ch in task.prompt), "prompt not Bengali"
        assert "file" in task.toolsets and "terminal" in task.toolsets
        assert "skills" in task.toolsets
        assert "safe-mode" not in task.toolsets


def test_task_prompts_are_scoped_and_specific() -> None:
    by_num = {t.number: t for t in ra.TASKS}
    p1 = by_num[1].prompt
    assert all(name in p1 for name in ("index.html", "style.css", "script.js"))
    p2 = by_num[2].prompt
    assert "research_report.md" in p2 and "http" in p2
    p3 = by_num[3].prompt
    assert "report.pdf" in p3 and "fpdf2" in p3
    p4 = by_num[4].prompt
    assert "budget.xlsx" in p4 and "openpyxl" in p4 and "Budget" in p4
    p5 = by_num[5].prompt
    assert "expense_cli" in p5 and "pytest" in p5 and "expense_cli.py" in p5
    p6 = by_num[6].prompt
    assert "meeting-note-summarizer" in p6
    assert "skill_manage" in p6
    assert "SKILL-USED: meeting-note-summarizer" in p6
    p7 = by_num[7].prompt
    assert "reminder.py" in p7 and "daily-reminder" in p7 and "hermes cron" in p7
    assert "cronjob" in by_num[7].toolsets
    assert by_num[6].evidence_paths == ("skills/meeting-note-summarizer",)
    assert "cron/jobs.json" in by_num[7].evidence_paths


def test_parse_task_selection_and_select_tasks() -> None:
    assert ra.parse_task_selection("") == ()
    assert ra.parse_task_selection("1,3,5") == (1, 3, 5)
    with pytest.raises(ValueError):
        ra.parse_task_selection("one")
    selected = ra.select_tasks((2, 5))
    assert [t.number for t in selected] == [2, 5]
    assert [t.number for t in ra.select_tasks(())] == [1, 2, 3, 4, 5, 6, 7]
    with pytest.raises(ValueError):
        ra.select_tasks((9,))


# ---------------------------------------------------------------------------------------
# Docker command builders + image build helper
# ---------------------------------------------------------------------------------------


def test_base_url_normalization() -> None:
    cfg = ra.Config(bridge_url="http://host.docker.internal:8791")
    assert cfg.base_url == "http://host.docker.internal:8791/v1"
    cfg = ra.Config(bridge_url="http://host.docker.internal:8791/v1/")
    assert cfg.base_url == "http://host.docker.internal:8791/v1"
    cfg = ra.Config(bridge_url="http://proxy:8791/api")
    assert cfg.base_url == "http://proxy:8791/api/v1"


def test_start_container_argv_contract() -> None:
    cfg = ra.Config(image="hermes-worker:zk4417-acceptance", model="m1")
    secret = "tok-never-on-argv"
    argv = ra.start_container_argv(cfg, "acc-run-t1")
    joined = " ".join(argv)

    assert argv[:4] == ["docker", "run", "-d", "--name"]
    assert argv[4] == "acc-run-t1"
    assert "--init" in argv
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in joined
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "512"
    assert "--network" in argv and argv[argv.index("--network") + 1] == "bridge"
    assert "--add-host" in argv
    assert argv[argv.index("--add-host") + 1] == "host.docker.internal:host-gateway"
    assert "--user" in argv and argv[argv.index("--user") + 1] == "10001:10001"
    assert "--tmpfs" in argv
    assert argv[argv.index("--tmpfs") + 1] == "/opt/data:rw,mode=0755,uid=10001,gid=10001"
    assert "HERMES_HOME=/opt/data" in argv
    assert "HERMES_WRITE_SAFE_ROOT=/opt/data:/workspace" in argv
    # Proven sequence: the container starts with NO token env; auth is added post-start.
    assert "SAHAYAK_BRIDGE_TOKEN" not in joined
    assert "X_SCOPED_TOKEN" not in joined
    assert secret not in joined
    assert "--safe-mode" not in joined
    assert "--entrypoint" in argv and argv[argv.index("--entrypoint") + 1] == "/bin/sh"
    assert "hermes-worker:zk4417-acceptance" in argv
    assert "/opt/hermes-worker-entrypoint.sh" in joined
    assert "/opt/data/.acceptance-ready" in joined
    assert "exec sleep infinity" in joined


def test_auth_add_argv_proven_sequence() -> None:
    token = "scoped-token-value-never-on-argv"
    argv = ra.auth_add_argv("acc-run-t1")
    assert argv == [
        "docker",
        "exec",
        "-e",
        "X_SCOPED_TOKEN",
        "acc-run-t1",
        "/bin/sh",
        "-c",
        "hermes auth add sahayak-bridge --type api-key --label sahayak-bridge-scoped "
        '--api-key "$X_SCOPED_TOKEN"',
    ]
    joined = " ".join(argv)
    assert "SAHAYAK_BRIDGE_TOKEN" not in joined
    assert "X_SCOPED_TOKEN=" not in joined
    assert token not in joined
    assert ra.auth_list_argv("c1") == [
        "docker",
        "exec",
        "c1",
        "hermes",
        "auth",
        "list",
        "sahayak-bridge",
    ]


def test_exec_hermes_argv_contract() -> None:
    cfg = ra.Config(model="sahayak-qwen37-flash")
    task = ra.TASKS[0]
    argv = ra.exec_hermes_argv(cfg, "acc-run-t1", task)
    joined = " ".join(argv)

    assert argv[:8] == [
        "docker",
        "exec",
        "-w",
        "/workspace",
        "acc-run-t1",
        "hermes",
        "chat",
        "-q",
    ]
    assert argv[8] == task.prompt
    assert "--provider" in argv and argv[argv.index("--provider") + 1] == "sahayak-bridge"
    assert "--base-url" in argv
    assert argv[argv.index("--base-url") + 1] == "http://host.docker.internal:8791/v1"
    assert "-m" in argv and argv[argv.index("-m") + 1] == "sahayak-qwen37-flash"
    assert "-t" in argv and argv[argv.index("-t") + 1] == "file,terminal,skills"
    assert "--format" in argv and argv[argv.index("--format") + 1] == "stream-json"
    assert "--max-turns" in argv and argv[argv.index("--max-turns") + 1] == str(cfg.max_turns)
    assert "--oneshot" in argv
    assert "-Q" in argv
    assert "--safe-mode" not in joined
    assert "--api-key" not in joined

    task7 = ra.TASKS[6]
    argv7 = ra.exec_hermes_argv(cfg, "acc-run-t1", task7)
    assert argv7[argv7.index("-t") + 1] == "file,terminal,skills,cronjob"


def test_copy_tar_remove_builders() -> None:
    dest = Path("C:/tmp/acceptance-dest")
    cp = ra.copy_workspace_argv("c1", dest)
    assert cp[:2] == ["docker", "cp"]
    assert cp[2] == "c1:/workspace/."
    assert cp[3].endswith("/tmp/acceptance-dest")
    assert ra.exec_tar_argv("c1", "cron/jobs.json") == [
        "docker",
        "exec",
        "c1",
        "tar",
        "-C",
        "/opt/data",
        "-cf",
        "-",
        "cron/jobs.json",
    ]
    assert ra.remove_container_argv("c1") == ["docker", "rm", "-f", "c1"]
    seed = ra.copy_seed_argv("c1", Path("C:/tmp/seed"))
    assert seed[:2] == ["docker", "cp"]
    assert seed[2].endswith("/tmp/seed/.")
    assert seed[3] == "c1:/workspace"


def test_seed_dir_must_exist_and_is_carried_into_config(tmp_path: Path) -> None:
    parser = ra.build_parser()
    missing = parser.parse_args(["--seed-dir", str(tmp_path / "missing")])
    with pytest.raises(ValueError, match="--seed-dir"):
        ra.config_from_args(missing)
    seed = tmp_path / "seed"
    seed.mkdir()
    cfg = ra.config_from_args(parser.parse_args(["--seed-dir", str(seed)]))
    assert cfg.seed_dir == seed.resolve()


def test_image_build_argv_and_runner_mocked(tmp_path: Path) -> None:
    context = tmp_path / "ctx"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM hermes-worker:zk4417\n", encoding="utf-8")
    (context / "requirements.txt").write_text("fpdf2==2.9.0\n", encoding="utf-8")
    (context / "smoke_check.py").write_text("print('ok')\n", encoding="utf-8")

    argv = ra.image_build_argv(context, "tag-x")
    assert argv[:4] == ["docker", "build", "-t", "tag-x"]
    assert argv[4] == "-f"
    assert argv[5].endswith("/ctx/Dockerfile")
    assert argv[6].endswith("/ctx")

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append((cmd, kwargs))
        return _completed(cmd, 0, "built ok\n", "")

    result = ra.build_extended_image(context, "tag-x", runner=fake_runner, timeout=123)
    assert result.returncode == 0
    assert calls == [(argv, {"timeout": 123})]

    def failing_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return _completed(cmd, 1, "", "boom-build-error")

    with pytest.raises(ra.ImageBuildError, match="boom-build-error"):
        ra.build_extended_image(context, "tag-x", runner=failing_runner)

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ra.ImageBuildError, match="missing build-context file"):
        ra.build_extended_image(empty, "tag-x", runner=fake_runner)


def test_build_context_files_contract() -> None:
    dockerfile = (CONTEXT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert any(line.strip() == "FROM hermes-worker:zk4417" for line in dockerfile.splitlines())
    assert "smoke_check.py" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert "/workspace" in dockerfile
    assert "WORKDIR /workspace" in dockerfile

    req_lines = [
        line.strip()
        for line in (CONTEXT_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "fpdf2==2.9.0" in req_lines
    assert "openpyxl==3.1.5" in req_lines
    assert "pytest==9.2.0" in req_lines
    for line in req_lines:
        assert "==" in line and "*" not in line and ">=" not in line, f"not exact pin: {line}"
    assert (CONTEXT_DIR / "smoke_check.py").is_file()


# ---------------------------------------------------------------------------------------
# Ledger + secret + stream parsing
# ---------------------------------------------------------------------------------------


def test_ledger_read_delta_and_unavailable(tmp_path: Path) -> None:
    ledger = tmp_path / "budget.json"
    ledger.write_text(
        json.dumps(
            {
                "used_requests": 4,
                "used_input": 1000,
                "used_output": 200,
                "used_cost": 0.25,
                "exhausted": False,
            }
        ),
        encoding="utf-8",
    )
    before = ra.read_ledger(ledger)
    assert before.available and before.used_requests == 4 and before.used_cost == 0.25

    ledger.write_text(
        json.dumps(
            {
                "used_requests": 7,
                "used_input": 2500,
                "used_output": 500,
                "used_cost": 0.45,
                "exhausted": True,
            }
        ),
        encoding="utf-8",
    )
    after = ra.read_ledger(ledger)
    delta = ra.ledger_delta(before, after)
    assert delta["available"] is True
    assert delta["delta_requests"] == 3
    assert delta["delta_input"] == 1500
    assert delta["delta_output"] == 300
    assert delta["delta_cost"] == pytest.approx(0.2)

    missing = ra.read_ledger(tmp_path / "absent.json")
    assert missing.available is False
    assert ra.ledger_delta(before, missing)["delta_requests"] is None
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert ra.read_ledger(corrupt).available is False


def test_parse_stream_frames_requests_and_tokens() -> None:
    frames = [
        {"type": "system", "subtype": "init", "model": "m1"},
        {"type": "tool_use", "name": "write_file"},
        {"type": "tool_result", "name": "write_file", "is_error": False},
        {"type": "tool_use", "name": "terminal"},
        {"type": "text", "text": "working"},
        {
            "type": "result",
            "exit_code": 0,
            "text": "final answer",
            "tokens": {"input": 10, "output": 5, "total": 15, "cache_read": 2},
        },
    ]
    text = "\n".join(json.dumps(f) for f in frames) + "\nnot-json noise\n"
    parsed = ra.parse_stream(text)
    assert parsed["frames"] == 6
    assert parsed["bad_lines"] == 1
    assert parsed["tool_names"] == ["write_file", "terminal"]
    assert parsed["requests_upper"] == 3  # 1 initial + 2 tool rounds
    assert parsed["final_text"] == "final answer"
    assert parsed["exit_code"] == 0
    assert parsed["tokens"]["input"] == 10
    assert parsed["tokens"]["output"] == 5
    assert parsed["tokens"]["cache_read"] == 2


def test_secret_file_and_redaction(tmp_path: Path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("  super-secret-value \n", encoding="utf-8")
    token = ra.read_secret_file(token_file)
    assert token == "super-secret-value"
    assert ra.redact_secret(f"a {token} b", token) == "a <SAHAYAK_BRIDGE_TOKEN_REDACTED> b"
    assert ra.redact_secret("plain", "not-needed") == "plain"

    empty = tmp_path / "empty.txt"
    empty.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        ra.read_secret_file(empty)
    with pytest.raises(ValueError, match="cannot read credential file"):
        ra.read_secret_file(tmp_path / "missing.txt")


def test_run_process_sets_stdin_devnull_timeout_and_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        captured.append({"cmd": cmd, **kwargs})
        return _completed(cmd, 0, "ok", "")

    monkeypatch.setattr(ra.subprocess, "run", fake_subprocess_run)
    proc = ra.run_process(["docker", "inspect", "c1"], timeout=7)
    assert proc.returncode == 0
    call = captured[0]
    assert call["stdin"] is subprocess.DEVNULL
    assert call["timeout"] == 7
    assert call["capture_output"] is True
    assert call["text"] is True
    assert call["encoding"] == "utf-8"
    assert call["errors"] == "replace"

    ra.run_process(["docker", "exec", "c1", "tar", "-cf", "-", "x"], timeout=3, binary=True)
    binary_call = captured[1]
    assert binary_call["stdin"] is subprocess.DEVNULL
    assert "text" not in binary_call
    assert binary_call["capture_output"] is True


# ---------------------------------------------------------------------------------------
# Collection + validation helpers
# ---------------------------------------------------------------------------------------


def test_collect_directory_artifacts_and_scan(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "nested" / "deep").mkdir(parents=True)
    (source / "a.txt").write_text("hello", encoding="utf-8")
    (source / "nested" / "deep" / "b.bin").write_bytes(b"\x00\x01\x02")
    dest = tmp_path / "dest"
    dest.mkdir()

    entries = ra.collect_directory_artifacts(source, dest)
    by_path = {e["path"]: e for e in entries}
    assert set(by_path) == {"a.txt", "nested/deep/b.bin"}
    assert by_path["a.txt"]["size"] == 5
    assert by_path["a.txt"]["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert by_path["nested/deep/b.bin"]["size"] == 3
    for entry in entries:
        _assert_sha_entry(dest, entry)

    (dest / "manifest.json").write_text("{}", encoding="utf-8")
    scanned = {e["path"] for e in ra.scan_collected_files(dest)}
    assert scanned == {"a.txt", "nested/deep/b.bin"}


def test_extract_tar_bytes_extracts_and_rejects_traversal(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"evidence"
        info = tarfile.TarInfo("skills/demo/SKILL.md")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    out = tmp_path / "out"
    extracted = ra.extract_tar_bytes(buf.getvalue(), out)
    assert len(extracted) == 1
    assert (out / "skills" / "demo" / "SKILL.md").read_bytes() == b"evidence"
    assert ra.extract_tar_bytes(b"", tmp_path / "empty") == []

    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w") as tf:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="unsafe tar member"):
        ra.extract_tar_bytes(evil.getvalue(), tmp_path / "evil")
    assert not (tmp_path / "escape.txt").exists()


def test_validate_task_detects_missing_or_corrupt_artifacts(tmp_path: Path) -> None:
    task3 = ra.TASKS[2]
    task_dir = tmp_path / "task3"
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    ra.write_placeholder_artifacts(task3, workspace, home)
    ra.collect_directory_artifacts(workspace, task_dir)
    ok, checks = ra.validate_task(task3, task_dir, parsed=None)
    assert ok and all(c.ok for c in checks)

    (task_dir / "report.pdf").write_bytes(b"not a pdf")
    ok, checks = ra.validate_task(task3, task_dir, parsed=None)
    assert not ok
    failed = {c.name for c in checks if not c.ok}
    assert {"pdf:header", "pdf:eof", "validation:all"} <= failed

    (task_dir / "report.pdf").unlink()
    ok, checks = ra.validate_task(task3, task_dir, parsed=None)
    assert not ok
    assert any(c.name == "file:report.pdf" and not c.ok for c in checks)

    task4 = ra.TASKS[3]
    task4_dir = tmp_path / "task4"
    (task4_dir).mkdir()
    (task4_dir / "budget.xlsx").write_bytes(b"not a zip")
    ok4, checks4 = ra.validate_task(task4, task4_dir, parsed=None)
    assert not ok4
    assert any(c.name == "xlsx:structure" and not c.ok for c in checks4)

    # verify a real placeholder zip passes structural checks
    workspace4 = tmp_path / "ws4"
    home4 = tmp_path / "home4"
    ra.write_placeholder_artifacts(task4, workspace4, home4)
    task4_dir2 = tmp_path / "task4b"
    ra.collect_directory_artifacts(workspace4, task4_dir2)
    with zipfile.ZipFile(task4_dir2 / "budget.xlsx") as zf:
        assert "xl/workbook.xml" in zf.namelist()
    ok4b, _ = ra.validate_task(task4, task4_dir2, parsed=None)
    assert ok4b


def test_validate_task6_requires_skill_manage_and_marker_when_session_present(
    tmp_path: Path,
) -> None:
    task6 = ra.TASKS[5]
    task_dir = tmp_path / "task6"
    workspace = tmp_path / "ws6"
    home = tmp_path / "home6"
    ra.write_placeholder_artifacts(task6, workspace, home)
    ra.collect_directory_artifacts(workspace, task_dir)
    ra.copy_evidence_paths(task6, home, task_dir)

    ok, _ = ra.validate_task(task6, task_dir, parsed=None)
    assert ok
    good = {
        "tool_names": ["skill_manage"],
        "final_text": "summary\nSKILL-USED: meeting-note-summarizer",
    }
    ok, _ = ra.validate_task(task6, task_dir, parsed=good)
    assert ok
    bad = {"tool_names": ["terminal"], "final_text": "no marker"}
    ok, checks = ra.validate_task(task6, task_dir, parsed=bad)
    assert not ok
    failed = {c.name for c in checks if not c.ok}
    assert "session:skill_manage" in failed and "session:reuse_marker" in failed


# ---------------------------------------------------------------------------------------
# Dry-run end-to-end
# ---------------------------------------------------------------------------------------


def test_dry_run_produces_manifests_and_valid_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_process(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dry-run must not invoke docker/subprocess")

    monkeypatch.setattr(ra, "run_process", no_process)
    monkeypatch.setattr(ra.subprocess, "run", no_process)

    ledger = tmp_path / "ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "used_requests": 5,
                "used_input": 100,
                "used_output": 50,
                "used_cost": 0.5,
                "exhausted": False,
            }
        ),
        encoding="utf-8",
    )
    results = tmp_path / "dry-results"
    rc = ra.main(
        [
            "--dry-run",
            "--results-dir",
            str(results),
            "--ledger",
            str(ledger),
        ]
    )
    assert rc == 0

    summary_path = results / "summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["mode"] == "dry-run"
    assert summary["totals"]["tasks"] == 7
    assert summary["totals"]["failed"] == 0
    assert summary["ledger_delta"]["delta_requests"] == 0
    assert len(summary["tasks"]) == 7

    expected_files = {
        1: {"index.html", "style.css", "script.js"},
        2: {"research_report.md"},
        3: {"report.pdf"},
        4: {"budget.xlsx"},
        5: {
            "expense_cli/expense_cli.py",
            "expense_cli/test_expense_cli.py",
            "expense_cli/README.md",
            "expense_cli/pytest_output.txt",
        },
        6: {"summary.md", "evidence/skills/meeting-note-summarizer/SKILL.md"},
        7: {
            "reminder.py",
            "reminder.log",
            "evidence/cron/jobs.json",
            "evidence/scripts/reminder.py",
        },
    }
    for task in ra.TASKS:
        task_dir = results / task.folder
        manifest_path = task_dir / "manifest.json"
        assert manifest_path.is_file(), f"missing manifest for task {task.number}"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["schema"] == "sahayak.acceptance.task.v1"
        assert manifest["task"]["number"] == task.number
        assert manifest["task"]["prompt"] == task.prompt
        assert manifest["mode"] == "dry-run"
        assert manifest["status"] == "dry-run"
        assert manifest["validation"]["ok"] is True
        assert manifest["spend"]["ledger"] == str(ledger)
        assert manifest["spend"]["delta"]["delta_requests"] == 0
        assert manifest["spend"]["before"]["used_requests"] == 5
        assert manifest["container"].startswith("acc-")
        assert manifest["files_count"] == len(manifest["files"])

        file_paths = {entry["path"] for entry in manifest["files"]}
        assert expected_files[task.number] <= file_paths
        for entry in manifest["files"]:
            assert set(entry) == {"path", "size", "sha256"}
            _assert_sha_entry(task_dir, entry)

        session_dir = results / "_sessions" / task.folder
        assert (session_dir / "command.json").is_file()
        assert (session_dir / "stdout.jsonl").is_file()
        command_text = (session_dir / "command.json").read_text(encoding="utf-8")
        assert "auth_add" in command_text
        assert "X_SCOPED_TOKEN" in command_text
        assert "X_SCOPED_TOKEN=" not in command_text
        assert "SAHAYAK_BRIDGE_TOKEN" not in command_text

    pdf_bytes = (results / "task_03_pdf_report" / "report.pdf").read_bytes()
    assert pdf_bytes.startswith(b"%PDF-") and b"%%EOF" in pdf_bytes
    with zipfile.ZipFile(results / "task_04_excel_budget" / "budget.xlsx") as zf:
        assert "xl/workbook.xml" in zf.namelist()


def test_dry_run_task_filter(tmp_path: Path) -> None:
    results = tmp_path / "filtered"
    rc = ra.main(
        [
            "--dry-run",
            "--tasks",
            "3,5",
            "--results-dir",
            str(results),
            "--ledger",
            str(tmp_path / "missing-ledger.json"),
        ]
    )
    assert rc == 0
    folders = sorted(p.name for p in results.iterdir() if p.is_dir() and p.name.startswith("task_"))
    assert folders == ["task_03_pdf_report", "task_05_coding_cli"]
    summary = json.loads((results / "summary.json").read_text(encoding="utf-8"))
    assert summary["totals"]["tasks"] == 2
    assert summary["ledger_delta"]["available"] is False


# ---------------------------------------------------------------------------------------
# Live-mode orchestration with a mocked docker CLI (no real containers/model)
# ---------------------------------------------------------------------------------------


def test_run_live_task_mocked_docker_ledger_and_secret_redaction(tmp_path: Path) -> None:
    token = "super-secret-bridge-token-xyz"
    ledger = tmp_path / "ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "used_requests": 10,
                "used_input": 100,
                "used_output": 50,
                "used_cost": 1.0,
                "exhausted": False,
            }
        ),
        encoding="utf-8",
    )
    cfg = ra.Config(
        model="sahayak-qwen37-flash",
        token_file=tmp_path / "token.txt",
        ledger_path=ledger,
        image="hermes-worker:zk4417-acceptance",
    )
    task = ra.TASKS[2]  # task 3: PDF report
    results_root = tmp_path / "live"
    name = ra.container_name("run42", task.number)
    calls: list[list[str]] = []
    removed = False
    events: list[str] = []

    stream_result = {
        "type": "result",
        "exit_code": 0,
        "text": "Created report.pdf",
        "tokens": {"input": 11, "output": 4, "total": 15},
    }
    stream_stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps({"type": "tool_use", "name": "write_file"}),
            json.dumps({"type": "tool_result", "name": "write_file"}),
            json.dumps(stream_result),
        ]
    )

    def fake_runner(
        argv: list[str],
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        nonlocal removed
        calls.append(list(argv))
        assert token not in " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            # No token env at container start.
            assert "SAHAYAK_BRIDGE_TOKEN" not in argv
            assert "X_SCOPED_TOKEN" not in " ".join(argv)
            assert not env or "SAHAYAK_BRIDGE_TOKEN" not in env
            return _completed(argv, 0, "container-id\n")
        if argv[:2] == ["docker", "inspect"]:
            return _completed(argv, 0, "running\n")
        if argv[:3] == ["docker", "exec", name] and "test" in argv:
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "exec"] and "-e" in argv[:3]:
            assert argv[:5] == ["docker", "exec", "-e", "X_SCOPED_TOKEN", name]
            assert argv[5:7] == ["/bin/sh", "-c"]
            assert "hermes auth add sahayak-bridge --type api-key" in argv[7]
            assert '--api-key "$X_SCOPED_TOKEN"' in argv[7]
            assert env is not None and env.get("X_SCOPED_TOKEN") == token
            assert "SAHAYAK_BRIDGE_TOKEN" not in env
            events.append("auth")
            return _completed(
                argv, 0, 'Added sahayak-bridge credential #1: "sahayak-bridge-scoped"\n'
            )
        if argv[:4] == ["docker", "exec", "-w", "/workspace"] and "hermes" in argv:
            events.append("chat")
            state = json.loads(ledger.read_text(encoding="utf-8"))
            state["used_requests"] += 3
            state["used_input"] += 111
            state["used_output"] += 44
            state["used_cost"] += 0.5
            ledger.write_text(json.dumps(state), encoding="utf-8")
            assert timeout == cfg.timeout
            return _completed(argv, 0, stream_stdout)
        if argv[:2] == ["docker", "cp"]:
            dest = Path(argv[-1])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "report.pdf").write_bytes(
                ra.minimal_pdf_bytes("Monthly Expense Summary from mocked session")
            )
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "rm"]:
            removed = True
            return _completed(argv, 0, "")
        raise AssertionError(f"unexpected docker command: {argv}")

    summary = ra.run_live_task(cfg, task, results_root, "run42", token, runner=fake_runner)
    assert summary["status"] == "completed"
    assert summary["validation_ok"] is True
    assert summary["delta_requests"] == 3
    assert removed is True
    assert events == ["auth", "chat"]
    assert any(c == ["docker", "rm", "-f", name] for c in calls)

    task_dir = results_root / task.folder
    manifest = json.loads((task_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["mode"] == "live"
    assert manifest["status"] == "completed"
    assert manifest["validation"]["ok"] is True
    assert manifest["spend"]["delta"]["delta_requests"] == 3
    assert manifest["spend"]["before"]["used_requests"] == 10
    assert manifest["spend"]["after"]["used_requests"] == 13
    assert manifest["hermes"]["requests_upper"] == 2  # 1 + one tool_use frame
    assert manifest["hermes"]["tool_names"] == ["write_file"]
    assert manifest["hermes"]["exit_code"] == 0
    assert manifest["files_count"] == 1
    _assert_sha_entry(task_dir, manifest["files"][0])
    session_dir = results_root / "_sessions" / task.folder
    command = json.loads((session_dir / "command.json").read_text(encoding="utf-8"))
    assert command["auth_add"] == ra.auth_add_argv(name)
    assert "SAHAYAK_BRIDGE_TOKEN" not in json.dumps(command)
    assert "X_SCOPED_TOKEN=" not in json.dumps(command)
    session_summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert session_summary["auth_rc"] == 0

    # The bridge token must never appear in any saved artifact.
    for path in results_root.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), f"secret leaked in {path}"
            assert token not in path.read_text(encoding="utf-8", errors="ignore")


def test_run_live_task_timeout_cleans_up_container(tmp_path: Path) -> None:
    token = "timeout-secret-token"
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"used_requests": 1, "exhausted": False}), encoding="utf-8")
    cfg = ra.Config(model="m", ledger_path=ledger, timeout=5)
    task = ra.TASKS[2]
    results_root = tmp_path / "live-timeout"
    name = ra.container_name("run99", task.number)
    calls: list[list[str]] = []

    def fake_runner(
        argv: list[str],
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        calls.append(list(argv))
        assert token not in " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            assert "SAHAYAK_BRIDGE_TOKEN" not in " ".join(argv)
            return _completed(argv, 0, "id\n")
        if argv[:2] == ["docker", "inspect"]:
            return _completed(argv, 0, "running\n")
        if argv[:3] == ["docker", "exec", name] and "test" in argv:
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "exec"] and "-e" in argv[:3]:
            assert env is not None and env.get("X_SCOPED_TOKEN") == token
            assert "SAHAYAK_BRIDGE_TOKEN" not in env
            return _completed(argv, 0, "")
        if argv[:4] == ["docker", "exec", "-w", "/workspace"] and "hermes" in argv:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
        if argv[:2] == ["docker", "cp"]:
            return _completed(argv, 1, "", "Could not find the file /workspace")
        if argv[:2] == ["docker", "rm"]:
            return _completed(argv, 0, "")
        raise AssertionError(f"unexpected docker command: {argv}")

    summary = ra.run_live_task(cfg, task, results_root, "run99", token, runner=fake_runner)
    assert summary["status"] == "failed"
    assert any(c == ["docker", "rm", "-f", name] for c in calls)
    manifest = json.loads(
        (results_root / task.folder / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "failed"
    assert "timed out" in (manifest["error"] or "")
    assert manifest["validation"]["ok"] is False
    session_summary = json.loads(
        (results_root / "_sessions" / task.folder / "summary.json").read_text(encoding="utf-8")
    )
    assert session_summary["timed_out"] is True
    for path in results_root.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes()


def test_live_cli_requires_model_and_token_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = ra.main(["--results-dir", str(tmp_path / "r1")])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--model is required" in err

    rc = ra.main(
        [
            "--model",
            "sahayak-qwen37-flash",
            "--token-file",
            str(tmp_path / "missing-token.txt"),
            "--results-dir",
            str(tmp_path / "r2"),
        ]
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "cannot read credential file" in err
    assert str(tmp_path / "missing-token.txt") in err


def test_live_auth_failure_skips_chat_and_cleans_up(tmp_path: Path) -> None:
    token = "auth-fail-secret-token"
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"used_requests": 3, "exhausted": False}), encoding="utf-8")
    cfg = ra.Config(model="m", ledger_path=ledger)
    task = ra.TASKS[2]
    results_root = tmp_path / "auth-fail"
    name = ra.container_name("run77", task.number)
    calls: list[list[str]] = []

    def fake_runner(
        argv: list[str],
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        calls.append(list(argv))
        assert token not in " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            assert "SAHAYAK_BRIDGE_TOKEN" not in " ".join(argv)
            return _completed(argv, 0, "id\n")
        if argv[:2] == ["docker", "inspect"]:
            return _completed(argv, 0, "running\n")
        if argv[:3] == ["docker", "exec", name] and "test" in argv:
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "exec"] and "-e" in argv[:3]:
            assert env is not None and env.get("X_SCOPED_TOKEN") == token
            assert "SAHAYAK_BRIDGE_TOKEN" not in env
            return _completed(argv, 1, "", "auth add rejected")
        if argv[:4] == ["docker", "exec", "-w", "/workspace"] and "hermes" in argv:
            raise AssertionError("chat must not run when auth add fails")
        if argv[:2] == ["docker", "cp"]:
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "rm"]:
            return _completed(argv, 0, "")
        raise AssertionError(f"unexpected docker command: {argv}")

    summary = ra.run_live_task(cfg, task, results_root, "run77", token, runner=fake_runner)
    assert summary["status"] == "failed"
    assert any(c == ["docker", "rm", "-f", name] for c in calls)
    manifest = json.loads(
        (results_root / task.folder / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "failed"
    assert "auth add failed" in (manifest["error"] or "")
    session_summary = json.loads(
        (results_root / "_sessions" / task.folder / "summary.json").read_text(encoding="utf-8")
    )
    assert session_summary["auth_rc"] == 1
    for path in results_root.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes()


def test_custom_task_slug_and_prompt_validation() -> None:
    task = ra.make_custom_task("Write a short poem about rivers.", "telegram-abc-123")
    assert task.is_custom is True
    assert task.number == 0
    assert task.folder == "telegram-abc-123"
    assert task.prompt == "Write a short poem about rivers."
    assert "OWNER REQUEST:" in ra.execution_prompt(task)
    assert task.prompt in ra.execution_prompt(task)
    assert task.toolsets == ra.BROWSER_TOOLSETS
    assert task.evidence_paths == ()
    assert ra.TASKS[0].folder == "task_01_portfolio"

    for bad in ("", "../x", "a/b", "a b", ".hidden", "-dash", "x" * 65):
        with pytest.raises(ValueError, match="invalid --task-slug"):
            ra.validate_task_slug(bad)
    with pytest.raises(ValueError, match="non-empty prompt"):
        ra.make_custom_task("   \n", "ok-slug")


def test_custom_task_requires_real_requested_artifacts(tmp_path: Path) -> None:
    task = ra.make_custom_task("Create a PDF report", "custom-pdf")
    empty = tmp_path / "empty"
    empty.mkdir()
    ok, checks = ra.validate_task(task, empty, parsed=None)
    assert not ok
    assert any(c.name == "custom:artifacts" and not c.ok for c in checks)

    empty.joinpath("generate_report.py").write_text("print('not the report')\n")
    ok, checks = ra.validate_task(task, empty, parsed=None)
    assert not ok
    assert any(c.name == "custom:requested_pdf" and not c.ok for c in checks)

    empty.joinpath("report.pdf").write_bytes(ra.minimal_pdf_bytes("Actual report"))
    ok, checks = ra.validate_task(task, empty, parsed=None)
    assert ok, [c.to_dict() for c in checks]


def _custom_fake_runner_factory(
    *,
    token: str,
    ledger: Path,
    name: str,
    calls: list[list[str]],
    events: list[str],
    result_exit_code: int = 0,
    increment_requests: int = 2,
) -> Any:
    def fake_runner(
        argv: list[str],
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        calls.append(list(argv))
        assert token not in " ".join(argv)
        if argv[:2] == ["docker", "run"]:
            assert "SAHAYAK_BRIDGE_TOKEN" not in argv
            assert "X_SCOPED_TOKEN" not in " ".join(argv)
            assert not env or "SAHAYAK_BRIDGE_TOKEN" not in env
            return _completed(argv, 0, "id\n")
        if argv[:2] == ["docker", "inspect"]:
            return _completed(argv, 0, "running\n")
        if argv[:3] == ["docker", "exec", name] and "test" in argv:
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "exec"] and "-e" in argv[:3]:
            assert argv[:5] == ["docker", "exec", "-e", "X_SCOPED_TOKEN", name]
            assert env is not None and env.get("X_SCOPED_TOKEN") == token
            assert "SAHAYAK_BRIDGE_TOKEN" not in env
            events.append("auth")
            return _completed(
                argv, 0, 'Added sahayak-bridge credential #1: "sahayak-bridge-scoped"\n'
            )
        if argv[:4] == ["docker", "exec", "-w", "/workspace"] and "hermes" in argv:
            events.append("chat")
            state = json.loads(ledger.read_text(encoding="utf-8"))
            state["used_requests"] = state.get("used_requests", 0) + increment_requests
            state["used_input"] = state.get("used_input", 0) + 33
            state["used_output"] = state.get("used_output", 0) + 22
            state["used_cost"] = state.get("used_cost", 0.0) + 0.125
            ledger.write_text(json.dumps(state), encoding="utf-8")
            stream = json.dumps(
                {
                    "type": "result",
                    "exit_code": result_exit_code,
                    "text": "Here is your custom answer",
                    "tokens": {"input": 33, "output": 22, "total": 55},
                }
            )
            return _completed(argv, 0 if result_exit_code == 0 else result_exit_code, stream)
        if argv[:2] == ["docker", "cp"]:
            dest = Path(argv[-1])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "result.txt").write_bytes(b"custom artifact")
            return _completed(argv, 0, "")
        if argv[:2] == ["docker", "rm"]:
            return _completed(argv, 0, "")
        raise AssertionError(f"unexpected docker command: {argv}")

    return fake_runner


def test_custom_mode_mocked_docker_manifest_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "custom-secret-token-value"
    prompt = "Write a short poem about rivers and save it to result.txt."
    slug = "telegram-abc-123"
    token_file = tmp_path / "token.txt"
    token_file.write_text(token + "\n", encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    ledger.write_text(
        json.dumps({"used_requests": 20, "used_input": 0, "used_output": 0, "used_cost": 0.0}),
        encoding="utf-8",
    )
    results = tmp_path / "custom-results"
    calls: list[list[str]] = []
    events: list[str] = []
    captured_names: list[str] = []
    original_run_live_task = ra.run_live_task

    def patched_run_live_task(
        cfg: Any, task: Any, results_root: Path, run_id: str, tok: str
    ) -> dict[str, Any]:
        name = ra.container_name(run_id, task.number)
        captured_names.append(name)
        fake = _custom_fake_runner_factory(
            token=token, ledger=ledger, name=name, calls=calls, events=events
        )
        result: dict[str, Any] = original_run_live_task(
            cfg, task, results_root, run_id, tok, runner=fake
        )
        return result

    monkeypatch.setattr(ra, "run_live_task", patched_run_live_task)
    rc = ra.main(
        [
            "--custom-prompt",
            prompt,
            "--task-slug",
            slug,
            "--results-dir",
            str(results),
            "--token-file",
            str(token_file),
            "--model",
            "sahayak-qwen37-flash",
            "--ledger",
            str(ledger),
            "--timeout",
            "600",
        ]
    )
    assert rc == 0
    manifest_path = results / slug / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["task"]["prompt"] == prompt
    assert manifest["task"]["key"] == slug
    assert manifest["status"] == "completed"
    assert manifest["ok"] is True
    assert manifest["summary"] == "Here is your custom answer"
    assert isinstance(manifest["artifacts"], list)
    assert len(manifest["artifacts"]) == 1
    entry = manifest["artifacts"][0]
    assert set(entry) == {"path", "size", "sha256"}
    art_path = Path(entry["path"])
    assert art_path.is_absolute()
    assert art_path.is_file()
    assert art_path == (results / slug / "result.txt").resolve()
    assert entry["size"] == art_path.stat().st_size
    assert entry["sha256"] == hashlib.sha256(art_path.read_bytes()).hexdigest()
    assert manifest["spend"]["delta"]["delta_requests"] == 2
    assert manifest["spend"]["delta_requests"] == 2
    assert manifest["spend"]["ledger"] == str(ledger)
    assert not (results / f"task_00_{slug}").exists()
    assert events == ["auth", "chat"]
    assert any(c == ["docker", "rm", "-f", captured_names[0]] for c in calls)
    for path in results.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), f"secret leaked in {path}"


def test_custom_mode_failure_exit_code_and_ok_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "custom-fail-secret"
    token_file = tmp_path / "token.txt"
    token_file.write_text(token, encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"used_requests": 5}), encoding="utf-8")
    results = tmp_path / "custom-fail-results"
    calls: list[list[str]] = []
    events: list[str] = []
    original_run_live_task = ra.run_live_task

    def patched_run_live_task(
        cfg: Any, task: Any, results_root: Path, run_id: str, tok: str
    ) -> dict[str, Any]:
        name = ra.container_name(run_id, task.number)
        fake = _custom_fake_runner_factory(
            token=token,
            ledger=ledger,
            name=name,
            calls=calls,
            events=events,
            result_exit_code=1,
        )
        result: dict[str, Any] = original_run_live_task(
            cfg, task, results_root, run_id, tok, runner=fake
        )
        return result

    monkeypatch.setattr(ra, "run_live_task", patched_run_live_task)
    rc = ra.main(
        [
            "--custom-prompt",
            "Do something",
            "--task-slug",
            "failing-task",
            "--results-dir",
            str(results),
            "--token-file",
            str(token_file),
            "--model",
            "sahayak-qwen37-flash",
            "--ledger",
            str(ledger),
        ]
    )
    assert rc == 1
    manifest = json.loads((results / "failing-task" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["ok"] is False
    assert manifest["status"] == "failed"
    assert manifest["summary"] == "Here is your custom answer"
    assert isinstance(manifest["artifacts"], list)
    assert "spend" in manifest


def test_custom_mode_dry_run_contract(tmp_path: Path) -> None:
    results = tmp_path / "custom-dry"
    rc = ra.main(
        [
            "--dry-run",
            "--custom-prompt",
            "hello",
            "--task-slug",
            "my-custom-slug",
            "--results-dir",
            str(results),
            "--ledger",
            str(tmp_path / "missing-ledger.json"),
        ]
    )
    assert rc == 0
    manifest = json.loads(
        (results / "my-custom-slug" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["ok"] is True
    assert manifest["summary"] == ""
    assert len(manifest["artifacts"]) == 1
    assert manifest["artifacts"][0]["path"].endswith("result.txt")
    assert "spend" in manifest


def test_custom_mode_cli_validation_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = ra.main(["--custom-prompt", "hi"])
    assert rc == 2
    assert "invalid --task-slug" in capsys.readouterr().err

    rc = ra.main(["--task-slug", "slug-without-prompt"])
    assert rc == 2
    assert "--task-slug requires --custom-prompt" in capsys.readouterr().err

    rc = ra.main(["--custom-prompt", "hi", "--task-slug", "ok", "--tasks", "1"])
    assert rc == 2
    assert "--custom-prompt cannot be combined with --tasks" in capsys.readouterr().err

    rc = ra.main(["--custom-prompt", "hi", "--task-slug", "bad/slug"])
    assert rc == 2
    assert "invalid --task-slug" in capsys.readouterr().err

    rc = ra.main(["--custom-prompt", "", "--task-slug", "ok-slug"])
    assert rc == 2
    assert "--custom-prompt must be a non-empty prompt" in capsys.readouterr().err
