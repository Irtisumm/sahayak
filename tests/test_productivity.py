"""Tests for the sandboxed productivity tools (apps.productivity).

Every tool is exercised through ``core.tools.base.run_sandboxed`` — the single
policy + timeout choke point — using an isolated ``tmp_path`` sandbox. Covers:

* Markdown/CSV generation and their schemas;
* write/read/list round-trips inside the sandbox;
* confinement: traversal, absolute, Windows-drive and symlink escapes are
  rejected and never create/read anything outside the sandbox;
* deny-by-default policy: unknown tools, policy-flipped tools and
  ``enabled=False`` tools are denied without executing their body;
* MCP adapter exposure (descriptors, readOnlyHint mapping, handler delegation
  and structured denial) without requiring the ``mcp`` SDK.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import apps.productivity as productivity
import core.tools.mcp_server as mcp_server
import core.tools.policy as policy
from core.tools.base import Tool, run_sandboxed

PRODUCTIVITY_TOOL_NAMES = {
    "generate_markdown",
    "generate_csv",
    "list_sandbox_files",
    "read_sandbox_file",
    "write_sandbox_file",
}


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _link_or_none(link: Path, target: Path) -> bool:
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        return False
    return True


def _unlink_quietly(link: Path) -> None:
    link.unlink(missing_ok=True)


@pytest.fixture
def tools(tmp_path: Path) -> dict[str, Tool]:
    return {tool.name: tool for tool in productivity.build_productivity_tools(tmp_path / "sandbox")}


@pytest.fixture
def sandbox(tmp_path: Path, tools: dict[str, Tool]) -> Path:
    # The directory is created lazily by the tools; tests resolve the same root.
    return (tmp_path / "sandbox").resolve()


# ── policy + schema registration ────────────────────────────────────────────


def test_all_productivity_tools_are_policy_allowlisted() -> None:
    for name in PRODUCTIVITY_TOOL_NAMES:
        assert policy.is_tool_enabled(name) is True, name
    enabled = set(policy.enabled_tools())
    assert PRODUCTIVITY_TOOL_NAMES <= enabled
    # Existing builtin allowlist entries stay intact.
    assert {"get_current_time", "get_weather", "web_search", "calculator"} <= enabled
    # run_code is never allowlisted.
    assert "run_code" not in enabled


def test_factory_builds_five_low_or_medium_risk_tools(tools: dict[str, Tool]) -> None:
    assert set(tools) == PRODUCTIVITY_TOOL_NAMES
    assert len(tools) == 5
    for tool in tools.values():
        assert tool.enabled is True
        assert tool.timeout_seconds <= 10.0
        assert tool.parameters["type"] == "object"
        assert tool.metadata.get("sandboxed") is True
    assert tools["generate_markdown"].risk == "medium"
    assert tools["generate_csv"].risk == "medium"
    assert tools["write_sandbox_file"].risk == "medium"
    assert tools["list_sandbox_files"].risk == "low"
    assert tools["read_sandbox_file"].risk == "low"


def test_tool_schemas_declare_expected_arguments(tools: dict[str, Tool]) -> None:
    markdown = tools["generate_markdown"].parameters
    assert markdown["required"] == ["title", "sections"]
    assert markdown["properties"]["title"]["type"] == "string"
    assert markdown["properties"]["sections"]["type"] == "array"
    assert markdown["properties"]["sections"]["items"]["required"] == ["heading", "content"]

    csv_schema = tools["generate_csv"].parameters
    assert csv_schema["required"] == ["headers", "rows"]
    assert csv_schema["properties"]["headers"]["type"] == "array"
    assert csv_schema["properties"]["rows"]["type"] == "array"

    assert tools["list_sandbox_files"].parameters["properties"] == {}
    assert tools["read_sandbox_file"].parameters["required"] == ["filename"]
    assert tools["write_sandbox_file"].parameters["required"] == ["filename", "content"]


# ── generate_markdown ───────────────────────────────────────────────────────


async def test_generate_markdown_writes_formatted_document(
    tools: dict[str, Tool], sandbox: Path
) -> None:
    out = await run_sandboxed(
        tools["generate_markdown"],
        title="Quarterly Report",
        sections=[
            {"heading": "Summary", "content": "Revenue grew."},
            {"heading": "Next steps", "content": "Hire two engineers."},
        ],
    )
    assert "quarterly-report.md" in out
    path = sandbox / "quarterly-report.md"
    assert path.is_file()
    content = path.read_text(encoding="utf-8")
    assert content == (
        "# Quarterly Report\n\n"
        "## Summary\n\nRevenue grew.\n\n"
        "## Next steps\n\nHire two engineers.\n"
    )


async def test_generate_markdown_handles_bengali_title(
    tools: dict[str, Tool], sandbox: Path
) -> None:
    out = await run_sandboxed(
        tools["generate_markdown"],
        title="মাসিক প্রতিবেদন",
        sections=[{"heading": "সারসংক্ষেপ", "content": "সব ঠিক আছে।"}],
    )
    assert "document.md" in out
    content = (sandbox / "document.md").read_text(encoding="utf-8")
    assert "# মাসিক প্রতিবেদন" in content
    assert "## সারসংক্ষেপ" in content


async def test_generate_markdown_rejects_bad_arguments(tools: dict[str, Tool]) -> None:
    out = await run_sandboxed(
        tools["generate_markdown"], title="   ", sections=[{"heading": "h", "content": "c"}]
    )
    assert out.startswith("ত্রুটি")

    out = await run_sandboxed(tools["generate_markdown"], title="T", sections="not-a-list")
    assert out.startswith("ত্রুটি")

    out = await run_sandboxed(
        tools["generate_markdown"], title="T", sections=[{"heading": 1, "content": "c"}]
    )
    assert out.startswith("ত্রুটি")


# ── generate_csv ────────────────────────────────────────────────────────────


async def test_generate_csv_writes_parseable_table(tools: dict[str, Tool], sandbox: Path) -> None:
    out = await run_sandboxed(
        tools["generate_csv"],
        headers=["name", "amount", "note"],
        rows=[["Rice", 120, "5 kg"], ["Oil, mustard", 300, 'quoted "value"']],
    )
    assert "table.csv" in out
    content = (sandbox / "table.csv").read_text(encoding="utf-8")
    parsed = list(csv.reader(io.StringIO(content)))
    assert parsed == [
        ["name", "amount", "note"],
        ["Rice", "120", "5 kg"],
        ["Oil, mustard", "300", 'quoted "value"'],
    ]


async def test_generate_csv_rejects_malformed_rows(tools: dict[str, Tool], sandbox: Path) -> None:
    out = await run_sandboxed(tools["generate_csv"], headers=["a", "b"], rows=[["only-one"]])
    assert out.startswith("ত্রুটি")
    assert not (sandbox / "table.csv").exists()

    out = await run_sandboxed(tools["generate_csv"], headers=[], rows=[])
    assert out.startswith("ত্রুটি")

    out = await run_sandboxed(tools["generate_csv"], headers=["a"], rows=[{"a": 1}])
    assert out.startswith("ত্রুটি")


# ── sandbox write/read/list round-trip ──────────────────────────────────────


async def test_write_read_list_round_trip(tools: dict[str, Tool], sandbox: Path) -> None:
    empty = await run_sandboxed(tools["list_sandbox_files"])
    assert "কোনো ফাইল নেই" in empty

    written = await run_sandboxed(
        tools["write_sandbox_file"], filename="notes.txt", content="হ্যালো\nলাইন ২\n"
    )
    assert "notes.txt" in written

    read_back = await run_sandboxed(tools["read_sandbox_file"], filename="notes.txt")
    assert read_back == "হ্যালো\nলাইন ২\n"

    listed = await run_sandboxed(tools["list_sandbox_files"])
    assert "notes.txt" in listed
    assert "বাইট" in listed
    assert (sandbox / "notes.txt").is_file()


async def test_write_overwrites_and_read_missing_fails(
    tools: dict[str, Tool], sandbox: Path
) -> None:
    await run_sandboxed(tools["write_sandbox_file"], filename="a.txt", content="first")
    await run_sandboxed(tools["write_sandbox_file"], filename="a.txt", content="second")
    assert await run_sandboxed(tools["read_sandbox_file"], filename="a.txt") == "second"

    missing = await run_sandboxed(tools["read_sandbox_file"], filename="missing.txt")
    assert missing.startswith("ত্রুটি")
    assert not (sandbox / "missing.txt").exists()


async def test_write_rejects_invalid_content(tools: dict[str, Tool], sandbox: Path) -> None:
    out = await run_sandboxed(tools["write_sandbox_file"], filename="bad.txt", content=123)
    assert out.startswith("ত্রুটি")
    assert not (sandbox / "bad.txt").exists()

    too_big = "x" * (productivity._MAX_FILE_BYTES + 1)
    out = await run_sandboxed(tools["write_sandbox_file"], filename="big.txt", content=too_big)
    assert out.startswith("ত্রুটি")
    assert not (sandbox / "big.txt").exists()


# ── sandbox confinement ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "escape_name",
    [
        "../escape.txt",
        "..\\escape.txt",
        "sub/dir.txt",
        "sub\\dir.txt",
        "/tmp/escape.txt",
        "C:\\escape.txt",
        "C:escape.txt",
        "..",
        ".",
        "bad\x00name.txt",
    ],
)
async def test_write_cannot_escape_sandbox(
    tools: dict[str, Tool], sandbox: Path, escape_name: str
) -> None:
    out = await run_sandboxed(tools["write_sandbox_file"], filename=escape_name, content="pwned")
    assert out.startswith("ত্রুটি"), escape_name
    assert not (sandbox.parent / "escape.txt").exists()
    assert not (sandbox / "sub").exists()
    assert not (sandbox.parent / "dir.txt").exists()
    assert not (sandbox / "escape.txt").exists()


async def test_absolute_path_is_rejected(tmp_path: Path, tools: dict[str, Tool]) -> None:
    outside = tmp_path / "outside.txt"
    out = await run_sandboxed(tools["write_sandbox_file"], filename=str(outside), content="pwned")
    assert out.startswith("ত্রুটি")
    assert not outside.exists()


@pytest.mark.parametrize("reserved_name", ["CON", "NUL.txt", "com1", "LPT9.log"])
async def test_windows_reserved_device_names_are_rejected(
    tools: dict[str, Tool], sandbox: Path, reserved_name: str
) -> None:
    out = await run_sandboxed(tools["write_sandbox_file"], filename=reserved_name, content="pwned")
    assert out.startswith("ত্রুটি")
    assert not (sandbox / reserved_name).exists()


async def test_read_cannot_read_outside_file(tmp_path: Path, tools: dict[str, Tool]) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP-SECRET-OUTSIDE", encoding="utf-8")
    for name in ("../secret.txt", "..\\secret.txt", str(outside)):
        out = await run_sandboxed(tools["read_sandbox_file"], filename=name)
        assert out.startswith("ত্রুটি"), name
        assert "TOP-SECRET-OUTSIDE" not in out


async def test_list_ignores_files_outside_and_hidden_entries(
    tmp_path: Path, tools: dict[str, Tool], sandbox: Path
) -> None:
    _write_text(tmp_path / "outside.txt", "outside")
    _write_text(sandbox / "inside.txt", "inside")
    listed = await run_sandboxed(tools["list_sandbox_files"])
    assert "inside.txt" in listed
    assert "outside.txt" not in listed


async def test_symlink_escape_is_rejected(
    tmp_path: Path, tools: dict[str, Tool], sandbox: Path
) -> None:
    outside = tmp_path / "outside.txt"
    _write_text(outside, "OUTSIDE-SECRET")
    link = sandbox / "link.txt"
    if not _link_or_none(link, outside):
        pytest.skip("symlinks are not available on this platform/user")
    try:
        read_out = await run_sandboxed(tools["read_sandbox_file"], filename="link.txt")
        assert read_out.startswith("ত্রুটি")
        assert "OUTSIDE-SECRET" not in read_out

        write_out = await run_sandboxed(
            tools["write_sandbox_file"], filename="link.txt", content="pwned"
        )
        assert write_out.startswith("ত্রুটি")
        assert outside.read_text(encoding="utf-8") == "OUTSIDE-SECRET"

        listed = await run_sandboxed(tools["list_sandbox_files"])
        assert "link.txt" not in listed
    finally:
        _unlink_quietly(link)


# ── deny-by-default policy enforcement ──────────────────────────────────────


async def test_unknown_tool_is_denied_without_executing() -> None:
    called: list[dict[str, Any]] = []

    async def body(**kwargs: Any) -> str:
        called.append(kwargs)
        return "EXECUTED"

    rogue = Tool(
        name="delete_everything",
        description="not allowlisted",
        parameters={"type": "object", "properties": {}},
        run=body,
    )
    out = await run_sandboxed(rogue)
    assert "নিরাপত্তা নীতি" in out
    assert called == []


async def test_policy_flip_denies_write_and_does_not_touch_disk(
    monkeypatch: pytest.MonkeyPatch, tools: dict[str, Tool], sandbox: Path
) -> None:
    original = policy.is_tool_enabled
    monkeypatch.setattr(
        policy,
        "is_tool_enabled",
        lambda name: False if name == "write_sandbox_file" else original(name),
    )
    out = await run_sandboxed(tools["write_sandbox_file"], filename="denied.txt", content="no")
    assert "নিষ্ক্রিয়" in out
    assert not (sandbox / "denied.txt").exists()


async def test_disabled_tool_flag_denies(tools: dict[str, Tool], sandbox: Path) -> None:
    disabled = replace(tools["write_sandbox_file"], enabled=False)
    out = await run_sandboxed(disabled, filename="flag.txt", content="no")
    assert "নিষ্ক্রিয়" in out
    assert not (sandbox / "flag.txt").exists()


async def test_read_and_list_are_also_policy_controlled(
    monkeypatch: pytest.MonkeyPatch, tools: dict[str, Tool], sandbox: Path
) -> None:
    _write_text(sandbox / "secret.txt", "CONFIDENTIAL")

    out = await run_sandboxed(tools["read_sandbox_file"], filename="secret.txt")
    assert out == "CONFIDENTIAL"

    original = policy.is_tool_enabled
    monkeypatch.setattr(
        policy,
        "is_tool_enabled",
        lambda name: False if name == "read_sandbox_file" else original(name),
    )
    denied = await run_sandboxed(tools["read_sandbox_file"], filename="secret.txt")
    assert "নিষ্ক্রিয়" in denied
    assert "CONFIDENTIAL" not in denied


# ── default sandbox resolution ──────────────────────────────────────────────


async def test_default_tools_use_patchable_default_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(productivity, "DEFAULT_SANDBOX_DIR", tmp_path / "default-sandbox")
    out = await run_sandboxed(productivity.write_sandbox_file, filename="default.txt", content="ok")
    assert "default.txt" in out
    assert (tmp_path / "default-sandbox" / "default.txt").read_text(encoding="utf-8") == "ok"
    listed = await run_sandboxed(productivity.list_sandbox_files)
    assert "default.txt" in listed


# ── MCP adapter integration (Hermes exposure) ───────────────────────────────


def test_mcp_descriptors_expose_productivity_tools_with_schemas(tmp_path: Path) -> None:
    registry = productivity.build_productivity_registry(tmp_path / "sandbox")
    exposed = {tool.name for tool in mcp_server.select_exposed_tools(registry)}
    assert PRODUCTIVITY_TOOL_NAMES <= exposed
    assert "run_code" not in exposed

    descriptors = {d.name: d for d in mcp_server.describe_tools(registry)}
    for name in PRODUCTIVITY_TOOL_NAMES:
        tool = registry.get(name)
        assert tool is not None
        assert descriptors[name].input_schema == tool.parameters
    # Write tools are medium risk -> readOnlyHint False; read/list stay True.
    assert descriptors["generate_markdown"].read_only_hint is False
    assert descriptors["generate_csv"].read_only_hint is False
    assert descriptors["write_sandbox_file"].read_only_hint is False
    assert descriptors["list_sandbox_files"].read_only_hint is True
    assert descriptors["read_sandbox_file"].read_only_hint is True


async def test_mcp_handler_delegates_to_run_sandboxed(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    registry = productivity.build_productivity_registry(sandbox)
    write_tool = registry.get("write_sandbox_file")
    assert write_tool is not None
    handler = mcp_server.make_tool_handler(write_tool, registry=registry)

    result = await handler(filename="mcp.txt", content="via-mcp")
    assert "mcp.txt" in result
    assert (sandbox / "mcp.txt").read_text(encoding="utf-8") == "via-mcp"

    read_tool = registry.get("read_sandbox_file")
    assert read_tool is not None
    read_handler = mcp_server.make_tool_handler(read_tool, registry=registry)
    assert await read_handler(filename="mcp.txt") == "via-mcp"


async def test_mcp_handler_returns_structured_denial_after_policy_flip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox = tmp_path / "sandbox"
    registry = productivity.build_productivity_registry(sandbox)
    write_tool = registry.get("write_sandbox_file")
    assert write_tool is not None
    handler = mcp_server.make_tool_handler(write_tool, registry=registry)

    original = policy.is_tool_enabled
    monkeypatch.setattr(
        policy,
        "is_tool_enabled",
        lambda name: False if name == "write_sandbox_file" else original(name),
    )
    payload_text = await handler(filename="blocked.txt", content="no")
    payload = json.loads(payload_text)
    assert payload["status"] == "denied"
    assert payload["tool"] == "write_sandbox_file"
    assert "deny-by-default" in payload["message"]
    assert not (sandbox / "blocked.txt").exists()
