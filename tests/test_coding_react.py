"""Focused tests for advanced coding: detection, npm plans, parsing and previews."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from apps import coding_react
from apps.coding_pipeline import commit_manifest_artifacts
from apps.coding_react import (
    CodingReactError,
    CommandPlanError,
    HealthCheckError,
    PreviewPlanError,
    UnsafeCommandError,
    assert_safe_command_plan,
    assert_safe_npm_argv,
    build_followup_prompt,
    build_npm_command_plan,
    build_preview_plan,
    build_runner_env,
    detect_project_type,
    execute_command_plan,
    parse_build_result,
    parse_test_result,
    project_local_env,
    run_backend_health_check,
    run_project_checks,
)
from apps.project_workspace import (
    create_project,
    list_versions,
    load_project,
    project_dir,
)


def _write(base: Path, relative: str, content: str | bytes) -> Path:
    target = base / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        target.write_text(content, encoding="utf-8")
    else:
        target.write_bytes(content)
    return target


def _make_react_project(
    base: Path,
    *,
    with_vite: bool = True,
    scripts: dict[str, str] | None = None,
    dependencies: dict[str, str] | None = None,
    dev_dependencies: dict[str, str] | None = None,
) -> Path:
    project = base / "react-app"
    project.mkdir(parents=True, exist_ok=True)
    if scripts is None:
        scripts = {
            "dev": "vite",
            "build": "vite build",
            "preview": "vite preview",
            "test": "vitest run",
        }
    package: dict[str, Any] = {
        "name": "demo-app",
        "private": True,
        "version": "1.0.0",
        "scripts": scripts,
        "dependencies": dependencies
        if dependencies is not None
        else {"react": "^18.2.0", "react-dom": "^18.2.0"},
        "devDependencies": dev_dependencies
        if dev_dependencies is not None
        else ({"vite": "^5.0.0", "@vitejs/plugin-react": "^4.0.0"} if with_vite else {}),
    }
    _write(project, "package.json", json.dumps(package, indent=2))
    if with_vite:
        _write(
            project,
            "vite.config.ts",
            "import { defineConfig } from 'vite';\n"
            "export default defineConfig({ plugins: [], build: { outDir: 'dist' } });\n",
        )
    _write(
        project,
        "index.html",
        '<!doctype html><html><body><div id="root"></div>'
        '<script type="module" src="/src/main.tsx"></script></body></html>',
    )
    _write(
        project,
        "src/App.tsx",
        "export default function App() { return <h1>Hello</h1>; }\n",
    )
    _write(
        project,
        "src/main.tsx",
        "import App from './App';\nexport default App;\n",
    )
    return project


def _make_fastapi_project(base: Path) -> Path:
    project = base / "api"
    project.mkdir(parents=True, exist_ok=True)
    _write(project, "requirements.txt", "fastapi==0.110.0\nuvicorn==0.29.0\n")
    _write(
        project,
        "main.py",
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n"
        "@app.get('/health')\n"
        "def health():\n"
        "    return {'ok': True}\n",
    )
    return project


def _make_node_backend_project(base: Path) -> Path:
    project = base / "node-api"
    project.mkdir(parents=True, exist_ok=True)
    _write(
        project,
        "package.json",
        json.dumps(
            {
                "name": "node-api",
                "scripts": {"start": "node server.js"},
                "dependencies": {"express": "^4.19.0"},
            }
        ),
    )
    _write(
        project,
        "server.js",
        "const express = require('express');\n"
        "const app = express();\n"
        "app.get('/health', (req, res) => res.json({ ok: true }));\n"
        "app.listen(3000);\n",
    )
    return project


class FakeRunner:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        argv: list[str],
        *,
        cwd: str,
        timeout: float,
        env: dict[str, str],
    ) -> Any:
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": cwd,
                "timeout": timeout,
                "env": dict(env),
            }
        )
        if not self.responses:
            return {"returncode": 0, "stdout": "", "stderr": ""}
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def test_detect_static_react_and_backend_projects(tmp_path: Path) -> None:
    static_dir = tmp_path / "static-site"
    _write(static_dir, "index.html", "<h1>Hello</h1>")
    _write(static_dir, "styles.css", "body { color: navy; }")
    static = detect_project_type(static_dir)
    assert static["schema"] == "sahayak.phase07.project_detection.v1"
    assert static["project_type"] == "static"
    assert static["has_index_html"] is True
    assert static["package_manager"] is None
    assert static["reasons"]

    react_dir = _make_react_project(tmp_path)
    react = detect_project_type(react_dir)
    assert react["project_type"] == "react"
    assert react["has_package_json"] is True
    assert react["package_json"]["valid"] is True
    assert react["package_json"]["has_react"] is True
    assert react["package_json"]["has_vite"] is True
    assert react["package_json"]["scripts"]["build"] == "vite build"
    assert "react" in react["frameworks"]
    assert "vite" in react["frameworks"]
    assert "dependency: react" in react["reasons"]
    assert any("vite.config.ts" in item for item in react["reasons"])

    api_dir = _make_fastapi_project(tmp_path)
    api = detect_project_type(api_dir)
    assert api["project_type"] == "backend"
    assert "fastapi" in api["frameworks"]
    assert "uvicorn" in api["frameworks"]
    assert any("main.py" in item for item in api["reasons"])

    node_dir = _make_node_backend_project(tmp_path)
    node = detect_project_type(node_dir)
    assert node["project_type"] == "backend"
    assert "express" in node["frameworks"]
    assert any("express" in item for item in node["reasons"])
    assert any("server.js" in item for item in node["reasons"])

    inline = detect_project_type(
        {
            "package.json": json.dumps(
                {"dependencies": {"react": "18.2.0"}, "scripts": {"build": "vite build"}}
            ),
            "src/App.jsx": "export default function App() { return <div />; }",
        }
    )
    assert inline["project_type"] == "react"
    assert inline["source"] == "inline"

    invalid = tmp_path / "invalid-package"
    _write(invalid, "index.html", "<h1>Still static</h1>")
    _write(invalid, "package.json", "{not valid json")
    detected = detect_project_type(invalid)
    assert detected["project_type"] == "static"
    assert detected["package_json"]["valid"] is False
    assert "invalid JSON" in detected["package_json"]["error"]


def test_npm_command_plan_is_bounded_project_local_and_no_shell(
    tmp_path: Path,
) -> None:
    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(
        project,
        timeout_seconds=120,
        build_timeout_seconds=90,
        test_timeout_seconds=60,
    )
    assert plan["schema"] == "sahayak.phase07.npm_command_plan.v1"
    assert plan["available"] is True
    assert plan["project_type"] == "react"
    assert Path(plan["cwd"]) == project.resolve()
    assert [command["name"] for command in plan["commands"]] == [
        "install",
        "build",
        "test",
    ]
    install, build, test = plan["commands"]
    assert install["argv"] == [
        "npm",
        "install",
        "--no-audit",
        "--no-fund",
        "--ignore-scripts",
    ]
    assert build["argv"] == ["npm", "run", "build"]
    assert test["argv"] == ["npm", "test"]
    assert all(command["shell"] is False for command in plan["commands"])
    assert [command["timeout_seconds"] for command in plan["commands"]] == [
        120,
        90,
        60,
    ]
    assert [command["network_required"] for command in plan["commands"]] == [
        True,
        False,
        False,
    ]
    assert plan["stop_on_failure"] is True
    assert plan["shell"] is False
    assert plan["no_shell"] is True
    assert plan["omitted"] == []
    policy = plan["dependency_policy"]
    assert policy["project_local_only"] is True
    assert policy["global_installs_allowed"] is False
    assert policy["npx_remote_allowed"] is False
    assert policy["shell_allowed"] is False
    assert policy["package_args_allowed"] is False
    assert Path(policy["install_target"]) == project.resolve() / "node_modules"
    assert Path(policy["cache_dir"]).is_relative_to(project.resolve())
    assert plan["local_only"] is True
    assert plan["public_deployment"] is False
    assert plan["deployment"]["performed"] is False
    assert plan["deployment"]["requires_owner_approval"] is True
    assert_safe_command_plan(plan)


def test_command_plan_omits_missing_scripts_and_unavailable_projects(
    tmp_path: Path,
) -> None:
    minimal = tmp_path / "minimal"
    minimal.mkdir()
    _write(
        minimal,
        "package.json",
        json.dumps(
            {
                "scripts": {
                    "test": 'echo "Error: no test specified" && exit 1',
                }
            }
        ),
    )
    plan = build_npm_command_plan(minimal)
    assert [command["name"] for command in plan["commands"]] == ["install"]
    omitted = {item["name"]: item["reason"] for item in plan["omitted"]}
    assert "no build script" in omitted["build"]
    assert "placeholder" in omitted["test"]

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    _write(static_dir, "index.html", "<h1>Static</h1>")
    unavailable = build_npm_command_plan(static_dir)
    assert unavailable["available"] is False
    assert unavailable["commands"] == []
    assert "package.json" in unavailable["reason"]

    bad = tmp_path / "bad"
    bad.mkdir()
    _write(bad, "package.json", "{bad")
    invalid_plan = build_npm_command_plan(bad)
    assert invalid_plan["available"] is False
    assert invalid_plan["commands"] == []
    assert "invalid JSON" in invalid_plan["reason"]

    for bad_timeout in (0, -5, 1801, True):
        with pytest.raises(CommandPlanError):
            build_npm_command_plan(minimal, timeout_seconds=bad_timeout)


def test_safe_npm_argv_and_project_local_environment_policy(
    tmp_path: Path,
) -> None:
    for argv in (
        ["npm", "install"],
        ["npm", "install", "--no-audit", "--no-fund", "--ignore-scripts"],
        ["npm", "run", "build"],
        ["npm", "test"],
        ["npm", "run", "preview", "--", "--host", "127.0.0.1", "--port", "4173"],
    ):
        assert assert_safe_npm_argv(argv) == list(argv)

    rejected: list[Any] = [
        ["npm", "install", "-g", "left-pad"],
        ["npm", "install", "left-pad"],
        ["npm", "install", "--prefix", "/tmp/elsewhere"],
        ["npm", "install", "--registry=http://example.invalid"],
        ["npm", "install", "--global"],
        ["npm", "run", "build", "--prefix", "/tmp/elsewhere"],
        ["npm", "publish"],
        ["npm", "exec", "vite"],
        ["npm", "config", "set", "prefix", "/tmp"],
        ["npx", "vite"],
        "npm run build",
        ["npm", "run", "build\nrm -rf /"],
    ]
    for argv in rejected:
        with pytest.raises(UnsafeCommandError):
            assert_safe_npm_argv(argv)

    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(project)
    tampered = dict(plan)
    tampered["commands"] = [dict(plan["commands"][0], shell=True)]
    with pytest.raises(UnsafeCommandError):
        assert_safe_command_plan(tampered)

    overrides = project_local_env(project)
    assert Path(overrides["NPM_CONFIG_CACHE"]).is_relative_to(project.resolve())
    assert overrides["NPM_CONFIG_GLOBAL"] == "false"

    env = build_runner_env(
        project,
        base_env={
            "PATH": "C:/tools",
            "NODE_PATH": "C:/global/node_modules",
            "NODE_OPTIONS": "--require evil.js",
            "NPM_TOKEN": "secret",
            "NODE_AUTH_TOKEN": "secret",
            "NPM_CONFIG_REGISTRY": "http://example.invalid",
            "HOME": "C:/Users/demo",
        },
    )
    assert env["PATH"] == "C:/tools"
    assert "NODE_PATH" not in env
    assert "NODE_OPTIONS" not in env
    assert "NPM_TOKEN" not in env
    assert "NODE_AUTH_TOKEN" not in env
    assert "NPM_CONFIG_REGISTRY" not in env
    assert env["CI"] == "true"
    assert env["NPM_CONFIG_GLOBAL"] == "false"
    assert Path(env["NPM_CONFIG_CACHE"]).is_relative_to(project.resolve())


def test_execute_plan_success_with_fake_runner(tmp_path: Path) -> None:
    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(project)
    runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "added 12 packages in 1s", "stderr": ""},
            {
                "returncode": 0,
                "stdout": "vite v5.0.0 building for production...\ndist/index.html\nbuilt in 1.2s",
                "stderr": "",
            },
            {
                "returncode": 0,
                "stdout": "Test Files  1 passed (1)\n     Tests  2 passed (2)\n",
                "stderr": "",
            },
        ]
    )
    result = execute_command_plan(plan, runner=runner)
    assert result["schema"] == "sahayak.phase07.command_result.v1"
    assert result["ok"] is True
    assert result["success"] is True
    assert result["executed_commands"] == ["install", "build", "test"]
    assert result["failed_command"] is None
    assert result["install"]["ran"] is True
    assert result["install"]["ok"] is True
    assert result["build"]["ran"] is True
    assert result["build"]["ok"] is True
    assert result["test"]["ran"] is True
    assert result["test"]["ok"] is True
    assert result["test"]["passed"] == 2
    assert result["test"]["failed"] == 0
    assert result["test"]["total"] == 2
    assert "tests passed" in result["test"]["summary"]
    assert result["public_deployment"] is False
    assert result["deployment"]["public"] is False
    assert result["deployment"]["performed"] is False
    assert result["deployment"]["requires_owner_approval"] is True
    assert len(runner.calls) == 3
    assert [call["argv"] for call in runner.calls] == [
        command["argv"] for command in plan["commands"]
    ]
    assert all(call["cwd"] == plan["cwd"] for call in runner.calls)
    assert all(call["timeout"] == 300.0 for call in runner.calls)
    assert all("NODE_PATH" not in call["env"] for call in runner.calls)
    assert all(
        Path(call["env"]["NPM_CONFIG_CACHE"]).is_relative_to(project.resolve())
        for call in runner.calls
    )

    second_runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "", "stderr": ""},
            {"returncode": 0, "stdout": "built", "stderr": ""},
            {"returncode": 0, "stdout": "Tests: 3 passed, 3 total", "stderr": ""},
        ]
    )
    via_checks = run_project_checks(project, runner=second_runner)
    assert via_checks["ok"] is True
    assert via_checks["test"]["passed"] == 3
    assert len(second_runner.calls) == 3


def test_failed_build_parsed_honestly_and_test_not_run(tmp_path: Path) -> None:
    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(project)
    runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "added 12 packages", "stderr": ""},
            {
                "returncode": 1,
                "stdout": "",
                "stderr": (
                    "src/App.tsx(3,10): error TS2307: Cannot find module './Missing'.\n"
                    "npm ERR! code 1\n"
                    "npm ERR! Build failed\n"
                ),
            },
        ]
    )
    result = execute_command_plan(plan, runner=runner)
    assert result["ok"] is False
    assert result["failed_command"] == "build"
    assert result["install"]["ok"] is True
    assert result["build"]["ran"] is True
    assert result["build"]["ok"] is False
    assert result["build"]["returncode"] == 1
    assert result["build"]["timed_out"] is False
    assert any("Cannot find module" in item for item in result["build"]["errors"])
    assert any("npm ERR!" in item for item in result["build"]["errors"])
    assert result["build"]["summary"].startswith("build failed")
    assert result["test"]["ran"] is False
    assert result["test"]["ok"] is False
    assert result["test"]["skipped_run"] is True
    assert "build failed" in result["test"]["reason"]
    assert result["test"]["passed"] is None
    assert len(runner.calls) == 2
    skipped_entries = [item for item in result["commands"] if item["name"] == "test"]
    assert len(skipped_entries) == 1
    assert skipped_entries[0]["executed"] is False
    assert skipped_entries[0]["skipped"] is True
    assert result["deployment"]["performed"] is False

    empty_failure = parse_build_result("", "", returncode=1)
    assert empty_failure["ok"] is False
    assert empty_failure["errors"]
    assert "build failed" in empty_failure["summary"]
    passing = parse_build_result("built in 1.0s", "", returncode=0)
    assert passing["ok"] is True
    assert passing["summary"] == "build passed (exit 0)"


def test_failed_and_timed_out_test_results_parsed_honestly(tmp_path: Path) -> None:
    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(project)
    runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "installed", "stderr": ""},
            {"returncode": 0, "stdout": "built in 1s", "stderr": ""},
            {
                "returncode": 1,
                "stdout": (
                    "FAIL src/App.test.tsx\n"
                    "AssertionError: expected 1 to be 2\n"
                    "Tests:       1 failed, 2 passed, 3 total\n"
                ),
                "stderr": "npm ERR! Test failed\n",
            },
        ]
    )
    result = execute_command_plan(plan, runner=runner)
    assert result["ok"] is False
    assert result["failed_command"] == "test"
    assert result["build"]["ok"] is True
    assert result["test"]["ran"] is True
    assert result["test"]["ok"] is False
    assert result["test"]["returncode"] == 1
    assert result["test"]["passed"] == 2
    assert result["test"]["failed"] == 1
    assert result["test"]["total"] == 3
    assert result["test"]["errors"]
    assert "tests failed" in result["test"]["summary"]
    assert "1 failed" in result["test"]["summary"]
    assert result["public_deployment"] is False

    timeout_runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "installed", "stderr": ""},
            subprocess.TimeoutExpired(["npm", "run", "build"], 90),
        ]
    )
    timed_out = execute_command_plan(plan, runner=timeout_runner)
    assert timed_out["ok"] is False
    assert timed_out["build"]["ran"] is True
    assert timed_out["build"]["ok"] is False
    assert timed_out["build"]["timed_out"] is True
    assert timed_out["build"]["returncode"] is None
    assert "timed out" in timed_out["build"]["summary"]
    assert any("timed out" in item for item in timed_out["build"]["errors"])
    assert timed_out["test"]["ran"] is False
    assert len(timeout_runner.calls) == 2

    misleading_exit_zero = parse_test_result(
        "Tests: 1 failed, 2 passed, 3 total\n", "", returncode=0
    )
    assert misleading_exit_zero["ok"] is False
    assert misleading_exit_zero["failed"] == 1

    timed_out_parse = parse_test_result(
        "Tests: 2 passed, 2 total\n", "", returncode=None, timed_out=True
    )
    assert timed_out_parse["ok"] is False
    assert timed_out_parse["timed_out"] is True
    assert "timed out" in timed_out_parse["summary"]

    vitest_failure = parse_test_result(
        "Tests  1 failed | 2 passed (3)\n", "", returncode=1
    )
    assert vitest_failure["passed"] == 2
    assert vitest_failure["failed"] == 1
    assert vitest_failure["total"] == 3
    assert vitest_failure["ok"] is False


def test_default_runner_uses_shell_false_and_bounded_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_react_project(tmp_path)
    plan = build_npm_command_plan(project, timeout_seconds=45)
    captured: list[dict[str, Any]] = []

    def fake_run(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append({"argv": list(argv), **kwargs})
        return subprocess.CompletedProcess(
            argv, 0, stdout="Tests: 1 passed, 1 total", stderr=""
        )

    monkeypatch.setattr(coding_react.subprocess, "run", fake_run)
    result = execute_command_plan(plan)
    assert result["ok"] is True
    assert len(captured) == 3
    for call in captured:
        assert call["shell"] is False
        assert call["timeout"] == 45.0
        assert call["cwd"] == plan["cwd"]
        assert call["capture_output"] is True
        assert call["check"] is False
        assert "NODE_PATH" not in call["env"]
        assert Path(call["env"]["NPM_CONFIG_CACHE"]).is_relative_to(
            project.resolve()
        )


def test_vite_and_react_preview_plans_are_local_only(tmp_path: Path) -> None:
    project = _make_react_project(tmp_path)
    plan = build_preview_plan(project)
    assert plan["schema"] == "sahayak.phase07.react_preview_plan.v1"
    assert plan["project_type"] == "react"
    assert plan["local_only"] is True
    assert plan["public_deployment"] is False
    assert plan["approval_required_for_public_deployment"] is True
    assert plan["deployment"]["public"] is False
    assert plan["deployment"]["external"] is False
    assert plan["deployment"]["performed"] is False
    assert plan["deployment"]["requires_owner_approval"] is True
    preview = plan["preview"]
    assert preview["mode"] == "vite_preview"
    assert preview["available"] is True
    assert preview["host"] == "127.0.0.1"
    assert preview["port"] == 4173
    assert preview["url"] == "http://127.0.0.1:4173/"
    assert preview["loopback_only"] is True
    assert preview["command"] == [
        "npm",
        "run",
        "preview",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        "4173",
        "--strictPort",
    ]
    assert preview["requires_build"] is True
    assert preview["build"]["command"] == ["npm", "run", "build"]
    assert preview["output_dir"] == "dist"
    assert preview["output_exists"] is False
    assert Path(preview["output_path"]) == project.resolve() / "dist"
    assert not (project / "dist").exists()
    assert plan["file_count"] > 0
    assert plan["total_bytes"] > 0

    _write(project, "dist/index.html", "<html>built</html>")
    with_output = build_preview_plan(project)
    assert with_output["preview"]["output_exists"] is True
    assert with_output["preview"]["entry"] == "index.html"

    no_preview_script = _make_react_project(
        tmp_path / "no-preview",
        scripts={"dev": "vite", "build": "vite build", "test": "vitest run"},
    )
    fallback = build_preview_plan(no_preview_script)
    assert fallback["preview"]["mode"] == "vite_static_preview"
    assert fallback["preview"]["available"] is True
    assert fallback["preview"]["command"][:4] == [
        coding_react.sys.executable,
        "-m",
        "http.server",
        "8000",
    ]
    assert fallback["preview"]["command"][-2:] == [
        "--directory",
        str(no_preview_script.resolve() / "dist"),
    ]

    cra = _make_react_project(
        tmp_path / "cra",
        with_vite=False,
        scripts={
            "start": "react-scripts start",
            "build": "react-scripts build",
            "test": "react-scripts test",
        },
        dev_dependencies={"react-scripts": "5.0.1"},
    )
    cra_plan = build_preview_plan(cra)
    assert cra_plan["preview"]["mode"] == "react_static_preview"
    assert cra_plan["preview"]["output_dir"] == "build"
    assert Path(cra_plan["preview"]["output_path"]) == cra.resolve() / "build"

    for bad_host in ("0.0.0.0", "example.com", "", "  "):
        with pytest.raises(PreviewPlanError):
            build_preview_plan(project, host=bad_host)
    for bad_port in (0, 70000, True, "8000"):
        with pytest.raises(PreviewPlanError):
            # Deliberately invalid port values: the runtime must reject them.
            build_preview_plan(project, port=cast(int, bad_port))

    static_dir = tmp_path / "static-preview"
    _write(static_dir, "index.html", "<h1>Hi</h1>")
    static_plan = build_preview_plan(static_dir)
    assert static_plan["project_type"] == "static"
    assert static_plan["preview"]["mode"] == "local_static"
    assert static_plan["preview"]["available"] is True
    assert static_plan["preview"]["entry"] == "index.html"
    assert static_plan["preview"]["host"] == "127.0.0.1"
    assert static_plan["preview"]["port"] == 8000
    assert static_plan["preview"]["loopback_only"] is True
    assert static_plan["deployment"]["performed"] is False


def test_backend_preview_health_check_plan_and_loopback_runner(
    tmp_path: Path,
) -> None:
    api = _make_fastapi_project(tmp_path)
    plan = build_preview_plan(api)
    assert plan["project_type"] == "backend"
    assert plan["local_only"] is True
    assert plan["public_deployment"] is False
    assert plan["deployment"]["public"] is False
    assert plan["deployment"]["external"] is False
    assert plan["deployment"]["performed"] is False
    assert plan["deployment"]["requires_owner_approval"] is True
    preview = plan["preview"]
    assert preview["mode"] == "backend_health"
    assert preview["available"] is True
    assert preview["host"] == "127.0.0.1"
    assert preview["port"] == 8000
    assert preview["url"] == "http://127.0.0.1:8000/health"
    assert preview["loopback_only"] is True
    assert preview["command"][1:5] == ["-m", "uvicorn", "main:app", "--host"]
    health = plan["health_check"]
    assert health["schema"] == "sahayak.phase07.health_check.v1"
    assert health["enabled"] is True
    assert health["performed"] is False
    assert health["url"] == "http://127.0.0.1:8000/health"
    assert health["path"] == "/health"
    assert health["method"] == "GET"
    assert health["loopback_only"] is True
    assert health["timeout_seconds"] == 5
    assert health["max_attempts"] == 10
    assert health["startup_command"] == preview["command"]

    opener_calls: list[tuple[str, float]] = []

    def opener(url: str, *, timeout: float) -> dict[str, int]:
        opener_calls.append((url, timeout))
        return {"status": 200}

    healthy = run_backend_health_check(plan, opener=opener, sleep=lambda _: None)
    assert healthy["ok"] is True
    assert healthy["performed"] is True
    assert healthy["status"] == 200
    assert healthy["attempt_count"] == 1
    assert healthy["public_deployment"] is False
    assert opener_calls == [("http://127.0.0.1:8000/health", 5.0)]

    failed_first = {"count": 0}

    def flaky_opener(url: str, *, timeout: float) -> dict[str, int]:
        failed_first["count"] += 1
        if failed_first["count"] == 1:
            raise OSError("connection refused")
        return {"status": 200}

    sleeps: list[float] = []
    recovered = run_backend_health_check(
        "http://127.0.0.1:8000/health",
        opener=flaky_opener,
        max_attempts=3,
        interval_seconds=0.25,
        sleep=sleeps.append,
    )
    assert recovered["ok"] is True
    assert recovered["attempt_count"] == 2
    assert recovered["attempts"][0]["ok"] is False
    assert "connection refused" in recovered["attempts"][0]["error"]
    assert sleeps == [0.25]

    def broken_opener(url: str, *, timeout: float) -> dict[str, int]:
        raise OSError("still down")

    unhealthy = run_backend_health_check(
        plan,
        opener=broken_opener,
        max_attempts=2,
        interval_seconds=0,
        sleep=lambda _: None,
    )
    assert unhealthy["ok"] is False
    assert unhealthy["attempt_count"] == 2
    assert all(not attempt["ok"] for attempt in unhealthy["attempts"])
    assert unhealthy["status"] is None

    for bad_target in (
        "http://example.com/health",
        "http://0.0.0.0:8000/health",
        "http://127.0.0.1.evil.test/health",
        "file:///tmp/health",
    ):
        with pytest.raises(HealthCheckError):
            run_backend_health_check(bad_target, opener=opener)
    with pytest.raises(PreviewPlanError):
        build_preview_plan(api, host="0.0.0.0")

    node_dir = _make_node_backend_project(tmp_path)
    node_plan = build_preview_plan(node_dir)
    assert node_plan["project_type"] == "backend"
    assert node_plan["preview"]["mode"] == "backend_health"
    assert node_plan["preview"]["command"] == ["npm", "run", "start"]
    assert node_plan["health_check"]["url"] == "http://127.0.0.1:8000/health"
    assert node_plan["health_check"]["performed"] is False


def test_followup_prompt_preserves_versions_and_project_type(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "React App", root=root)
    project_id = created["project_id"]
    project_path = project_dir("12345", project_id, root=root)

    v1_files = {
        "package.json": json.dumps(
            {
                "name": "react-app",
                "scripts": {
                    "dev": "vite",
                    "build": "vite build",
                    "preview": "vite preview",
                    "test": "vitest run",
                },
                "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
                "devDependencies": {"vite": "^5.0.0"},
            }
        ),
        "index.html": '<div id="root"></div><script type="module" src="/src/main.tsx"></script>',
        "vite.config.ts": "export default { build: { outDir: 'dist' } };\n",
        "src/App.tsx": "export default function App() { return <h1>Hello</h1>; }\n",
        "src/main.tsx": "import App from './App';\nexport default App;\n",
    }
    v1 = commit_manifest_artifacts(created, v1_files, message="initial react app")
    assert v1["sequence"] == 1

    loaded = load_project("12345", project_id, root=root)
    prompt = build_followup_prompt(loaded, "Add a dark mode toggle")
    assert "Add a dark mode toggle" in prompt
    assert "edit the existing files in place" in prompt
    assert "do not create a new project" in prompt
    assert "Current committed version: 1" in prompt
    assert "Detected project type: react" in prompt
    assert "- src/App.tsx" in prompt
    assert "relative_path" in prompt
    assert "sha256" in prompt
    assert "Version preservation requirements" in prompt
    assert "never modify" in prompt.casefold()
    assert "new immutable version" in prompt
    assert "package.json" in prompt
    assert "project-local" in prompt
    assert "do not deploy" in prompt.casefold()
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [1]
    assert load_project("12345", project_id, root=root)["current_version"] == 1

    v2_files = dict(v1_files)
    v2_files["src/App.tsx"] = (
        "export default function App() { return <h1>Hello</h1><footer>Footer</footer>; }\n"
    )
    v2 = commit_manifest_artifacts(
        load_project("12345", project_id, root=root),
        v2_files,
        message="add footer",
    )
    assert v2["sequence"] == 2
    loaded_after = load_project("12345", project_id, root=root)
    prompt2 = build_followup_prompt(loaded_after, "Add a footer link")
    assert "Current committed version: 2" in prompt2
    assert "committed versions: 1, 2" in prompt2
    assert "Footer" not in (
        project_path / "versions" / "1" / "src" / "App.tsx"
    ).read_text(encoding="utf-8")
    assert "Footer" in (
        project_path / "versions" / "2" / "src" / "App.tsx"
    ).read_text(encoding="utf-8")
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [
        1,
        2,
    ]

    plain_project = _make_react_project(tmp_path / "plain")
    plain_prompt = build_followup_prompt(plain_project, "Change the heading")
    assert "Change the heading" in plain_prompt
    assert "Detected project type: react" in plain_prompt
    assert "relative_path" in plain_prompt
    assert "Version preservation requirements" in plain_prompt
    with pytest.raises(CodingReactError):
        build_followup_prompt(plain_project, "   ")


def test_workspace_command_plan_requires_working_copy_and_keeps_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "React App", root=root)
    project_id = created["project_id"]
    project_path = project_dir("12345", project_id, root=root)
    files = {
        "package.json": json.dumps(
            {
                "name": "react-app",
                "scripts": {"build": "vite build", "test": "vitest run"},
                "dependencies": {"react": "^18.2.0"},
                "devDependencies": {"vite": "^5.0.0"},
            }
        ),
        "index.html": "<h1>Hello</h1>",
        "src/App.tsx": "export default function App() { return <h1>Hello</h1>; }\n",
    }
    commit_manifest_artifacts(created, files, message="v1")
    loaded = load_project("12345", project_id, root=root)
    version_dir = project_path / "versions" / "1"
    before = {
        path.relative_to(version_dir).as_posix(): path.read_bytes()
        for path in sorted(version_dir.rglob("*"))
        if path.is_file()
    }

    plan = build_npm_command_plan(loaded)
    assert plan["immutable_source"] is True
    assert plan["working_copy_required"] is True
    assert Path(plan["cwd"]) == version_dir.resolve()
    with pytest.raises(UnsafeCommandError):
        execute_command_plan(plan, runner=FakeRunner([]))

    workdir = tmp_path / "working-copy"
    workdir.mkdir()
    work_plan = build_npm_command_plan(loaded, workdir=workdir)
    assert work_plan["working_copy_required"] is False
    assert Path(work_plan["cwd"]) == workdir.resolve()
    assert Path(work_plan["source_path"]) == version_dir.resolve()
    with pytest.raises(UnsafeCommandError):
        build_npm_command_plan(loaded, workdir=version_dir)
    with pytest.raises(UnsafeCommandError):
        build_npm_command_plan(loaded, workdir=version_dir / "src")

    runner = FakeRunner(
        [
            {"returncode": 0, "stdout": "installed", "stderr": ""},
            {"returncode": 0, "stdout": "built", "stderr": ""},
            {"returncode": 0, "stdout": "Tests: 1 passed, 1 total", "stderr": ""},
        ]
    )
    result = run_project_checks(loaded, workdir=workdir, runner=runner)
    assert result["ok"] is True
    assert all(call["cwd"] == str(workdir.resolve()) for call in runner.calls)
    assert len(runner.calls) == 3
    after = {
        path.relative_to(version_dir).as_posix(): path.read_bytes()
        for path in sorted(version_dir.rglob("*"))
        if path.is_file()
    }
    assert after == before
    assert load_project("12345", project_id, root=root)["current_version"] == 1
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [1]
    assert not (version_dir / "node_modules").exists()
    assert not (workdir / "node_modules").exists()
