"""Unit coverage for the minimal Hermes adapter (no network, no subprocess).

Locks these properties:
* the synthetic memory search is read-only and finds/rejects correctly;
* a credential-shaped prompt is refused BEFORE any process is spawned;
* an unknown provider and a missing cloud key are refused before spawning;
* cloud keys travel in the child ENVIRONMENT, never in argv;
* ``stream-json`` parsing prefers the ``result`` frame and de-duplicates tools;
* delta ``text`` frames are the fallback when no ``result`` frame arrives;
* a timeout kills the whole process tree, not just the direct child.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from core import hermes_adapter
from core.hermes_adapter import (
    PROVIDERS,
    HermesAdapter,
    HermesRefused,
    HermesUnavailable,
    _parse_stream,
    search_synthetic_memory,
    synthetic_memory_context,
)


class _FakeProc:
    def __init__(self, *, stdout: str = "", returncode: int = 0) -> None:
        self.pid = 4242
        self.returncode = returncode
        self._stdout = stdout

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return self._stdout, ""

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def kill(self) -> None:
        return None


def _install_fake_popen(
    monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any], *, stdout: str = ""
) -> None:
    def _popen(command: list[str], **kwargs: Any) -> _FakeProc:
        captured["command"] = command
        captured["env"] = kwargs.get("env")
        return _FakeProc(stdout=stdout)

    monkeypatch.setattr(hermes_adapter.subprocess, "Popen", _popen)


def test_search_finds_fixture_fact() -> None:
    hits = search_synthetic_memory("What is my observatory?")
    assert [hit.key for hit in hits] == ["observatory"]
    assert hits[0].value == "Vela-101"


def test_search_is_read_only_and_rejects_non_matches() -> None:
    assert search_synthetic_memory("") == ()
    assert search_synthetic_memory("zeppelin") == ()
    before = hermes_adapter.SYNTHETIC_FACTS
    search_synthetic_memory("workshop")
    assert hermes_adapter.SYNTHETIC_FACTS is before


def test_context_renders_only_hits() -> None:
    assert synthetic_memory_context("lighthouse") == "- lighthouse = Beacon-707"


def test_adapter_requires_a_real_executable() -> None:
    with pytest.raises(HermesUnavailable):
        HermesAdapter(Path("definitely-not-here/hermes.exe"))


def test_unknown_provider_refused() -> None:
    with pytest.raises(HermesUnavailable):
        HermesAdapter(Path(__file__), provider="nonexistent-provider")


def test_credential_prompt_refused_before_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = HermesAdapter(Path(__file__))

    def _explode(*_args: object, **_kwargs: object) -> _FakeProc:
        raise AssertionError("no process may be spawned for a credential-shaped prompt")

    monkeypatch.setattr(hermes_adapter.subprocess, "Popen", _explode)
    with pytest.raises(HermesRefused):
        adapter.ask("my password is hunter2")


def test_cloud_provider_without_key_refused_before_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = HermesAdapter(Path(__file__), provider="openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def _explode(*_args: object, **_kwargs: object) -> _FakeProc:
        raise AssertionError("no process may be spawned without a cloud key")

    monkeypatch.setattr(hermes_adapter.subprocess, "Popen", _explode)
    with pytest.raises(HermesUnavailable):
        adapter.ask("Who are you?")


def test_cloud_key_travels_in_env_not_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _install_fake_popen(monkeypatch, captured, stdout="")
    adapter = HermesAdapter(Path(__file__), provider="openai")

    adapter.ask("Who are you?", api_key="sk-test-not-a-real-key")

    command = captured["command"]
    assert isinstance(command, list)
    assert "sk-test-not-a-real-key" not in " ".join(command), "key must never be in argv"
    assert "--api-key" not in command
    assert "--base-url" not in command, "cloud must use Hermes' native endpoint"
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OPENAI_API_KEY"] == "sk-test-not-a-real-key"
    assert PROVIDERS["openai"].api_key_env == "OPENAI_API_KEY"


def test_ollama_keeps_local_endpoint_and_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _install_fake_popen(monkeypatch, captured)
    adapter = HermesAdapter(Path(__file__))

    adapter.ask("Who are you?")

    command = captured["command"]
    assert "--base-url" in command
    assert "http://localhost:11434/v1" in command
    assert captured["env"] is None, "local provider needs no injected environment"


def test_timeout_kills_whole_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[list[str]] = []

    class _HangingProc(_FakeProc):
        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            raise subprocess.TimeoutExpired(cmd="hermes", timeout=timeout or 1)

    def _popen(command: list[str], **kwargs: Any) -> _FakeProc:
        return _HangingProc()

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        killed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(hermes_adapter.subprocess, "Popen", _popen)
    monkeypatch.setattr(hermes_adapter.subprocess, "run", _run)
    adapter = HermesAdapter(Path(__file__), timeout_seconds=0.01)

    with pytest.raises(HermesUnavailable):
        adapter.ask("Who are you?")

    assert killed, "a tree kill must be attempted on timeout"
    assert killed[0][0] == "taskkill"
    assert "/T" in killed[0], "the whole tree must be targeted, not just the child"


def test_parse_prefers_result_frame_and_dedupes_tools() -> None:
    lines = [
        "Session: local-abc",
        json.dumps({"type": "system", "subtype": "init", "model": "qwen3:4b"}),
        json.dumps({"type": "tool_use", "name": "read_file"}),
        json.dumps({"type": "tool_use", "name": "read_file"}),
        json.dumps({"type": "text", "text": "ignored "}),
        json.dumps(
            {
                "type": "result",
                "session_id": "local-abc",
                "text": "Vela-101",
                "tokens": {"input": 10, "output": 2, "junk": "x"},
            }
        ),
        "session_id: local-abc",
        "not json at all",
    ]
    reply = _parse_stream("\n".join(lines), exit_code=0)
    assert reply.text == "Vela-101"
    assert reply.session_id == "local-abc"
    assert reply.tools_used == ("read_file",)
    assert reply.tokens == {"input": 10, "output": 2}


def test_parse_falls_back_to_text_deltas() -> None:
    lines = [
        json.dumps({"type": "text", "text": "Vel"}),
        json.dumps({"type": "text", "text": "a-101"}),
    ]
    reply = _parse_stream("\n".join(lines), exit_code=1)
    assert reply.text == "Vela-101"
    assert reply.session_id is None
    assert reply.exit_code == 1


def test_ignore_user_config_flag_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _install_fake_popen(monkeypatch, captured)
    HermesAdapter(Path(__file__), ignore_user_config=False).ask("Who are you?")
    command = captured["command"]
    assert isinstance(command, list)
    assert "--ignore-user-config" not in command

    captured.clear()
    _install_fake_popen(monkeypatch, captured)
    HermesAdapter(Path(__file__)).ask("Who are you?")
    default_command = captured["command"]
    assert isinstance(default_command, list)
    assert "--ignore-user-config" in default_command
    assert "--safe-mode" in default_command
