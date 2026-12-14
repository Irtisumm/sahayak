"""Practical productivity tools: document generation + sandboxed file operations.

Five tools are defined here on top of the existing :mod:`core.tools` framework:

* ``generate_markdown(title, sections)`` — write a formatted Markdown document.
* ``generate_csv(headers, rows)`` — write a CSV table.
* ``list_sandbox_files()`` — list files inside the sandbox directory.
* ``read_sandbox_file(filename)`` — read a sandbox file as UTF-8 text.
* ``write_sandbox_file(filename, content)`` — write UTF-8 text in the sandbox.

Security model
--------------
All filesystem access is confined to one resolved sandbox directory
(``DEFAULT_SANDBOX_DIR`` or the directory supplied to
:func:`build_productivity_tools`). File names are single path components — no
separators, drive letters, ``..`` or absolute paths — and every resolved path
is re-checked to be a direct child of the sandbox root. Symlinks are refused
and reads/writes are byte-capped. Nothing ever touches the host filesystem
outside the sandbox.

Policy integration
------------------
The tool names are listed in :mod:`core.tools.policy` (deny-by-default
allowlist). Calls must still go through :func:`core.tools.base.run_sandboxed`,
the single policy + timeout choke point. Write operations are marked
``risk="medium"`` (sandbox file write) while read/list operations stay
``risk="low"``, which maps to MCP ``readOnlyHint`` correctly.

Registration
------------
``build_productivity_tools(sandbox_dir)`` returns the :class:`Tool` objects for
a caller-chosen sandbox; ``build_productivity_registry(sandbox_dir)`` combines
them with the builtin tools for the worker or the MCP adapter::

    from core.tools.mcp_server import build_mcp_server
    from apps.productivity import build_productivity_registry

    server = build_mcp_server(registry=build_productivity_registry("/path/to/sandbox"))
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

from core.tools.base import Tool
from core.tools.builtin import build_default_tools
from core.tools.registry import ToolRegistry

__all__ = [
    "DEFAULT_SANDBOX_DIR",
    "build_productivity_registry",
    "build_productivity_tools",
    "generate_csv",
    "generate_markdown",
    "list_sandbox_files",
    "read_sandbox_file",
    "write_sandbox_file",
]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SANDBOX_DIR: Path = _PROJECT_ROOT / "data" / "sandbox"

_MAX_FILENAME_LENGTH = 128
_MAX_TITLE_LENGTH = 200
_MAX_FILE_BYTES = 100_000
_MAX_MARKDOWN_SECTIONS = 200
_MAX_CSV_ROWS = 5000
_MAX_CSV_COLUMNS = 100
_MAX_LISTED_FILES = 500

_SLUG_RE = re.compile(r"[^a-z0-9]+")
# Windows-forbidden characters + separators/drive separators/control chars. A
# filename is deliberately restricted to a single component on every platform,
# so this stricter rule is cross-platform safe.
_FORBIDDEN_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def _sandbox_root(configured: Path | str | None) -> Path:
    base = Path(configured) if configured is not None else Path(DEFAULT_SANDBOX_DIR)
    return base.expanduser().resolve()


def _validate_filename(filename: Any) -> str:
    """Validate a single-component filename and return it stripped."""
    if not isinstance(filename, str):
        raise ValueError("ফাইলনাম অবশ্যই টেক্সট হতে হবে")
    name = filename.strip()
    if not name:
        raise ValueError("ফাইলনাম খালি রাখা যাবে না")
    if len(name) > _MAX_FILENAME_LENGTH:
        raise ValueError("ফাইলনাম খুব লম্বা")
    if name in {".", ".."}:
        raise ValueError("অবৈধ ফাইলনাম")
    if any(ch in _FORBIDDEN_FILENAME_CHARS or ord(ch) < 32 for ch in name):
        raise ValueError("ফাইলনামে অবৈধ অক্ষর আছে (পাথ বা ড্রাইভ অনুমোদিত নয়)")
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError("সংরক্ষিত ডিভাইস ফাইলনাম অনুমোদিত নয়")
    if name.endswith(".") or name.endswith(" "):
        raise ValueError("ফাইলনাম অবৈধভাবে শেষ হয়েছে")
    return name


def _sandbox_path(root: Path, filename: Any) -> Path:
    """Resolve ``filename`` strictly inside ``root`` or raise ``ValueError``."""
    name = _validate_filename(filename)
    resolved_root = root.expanduser().resolve()
    candidate = resolved_root / name
    # Follow any existing symlink and verify the real target is still a direct
    # child of the sandbox root. This blocks symlink escapes as well as the
    # separator/absolute checks already done in _validate_filename.
    resolved = candidate.resolve(strict=False)
    if resolved.parent != resolved_root:
        raise ValueError("ফাইল স্যান্ডবক্সের বাইরে যেতে পারবে না")
    return candidate


def _ensure_root(root: Path) -> Path:
    resolved = root.expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError("স্যান্ডবক্স পাথ একটি ফাইল, ডিরেক্টরি নয়")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _slugify(title: str) -> str:
    slug = _SLUG_RE.sub("-", title.strip().lower()).strip("-")
    return slug[:64] or "document"


def _encode_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _write_document(root: Path, filename: str, content: str) -> tuple[str, int]:
    root = _ensure_root(root)
    path = _sandbox_path(root, filename)
    if path.is_symlink():
        raise ValueError("সিমলিংক ফাইলে লেখা যাবে না")
    size = _encode_size(content)
    if size > _MAX_FILE_BYTES:
        raise ValueError("ফাইলের আকার অনুমোদিত সীমার বেশি")
    path.write_text(content, encoding="utf-8", newline="\n")
    return path.name, size


def _build_markdown(title: Any, sections: Any) -> str:
    if not isinstance(title, str) or not title.strip():
        raise ValueError("শিরোনাম (title) খালি রাখা যাবে না")
    clean_title = title.strip()
    if len(clean_title) > _MAX_TITLE_LENGTH:
        raise ValueError("শিরোনাম খুব লম্বা")
    if not isinstance(sections, list):
        raise ValueError("sections একটি তালিকা হতে হবে")
    if len(sections) > _MAX_MARKDOWN_SECTIONS:
        raise ValueError("অনেক বেশি সেকশন")
    lines: list[str] = [f"# {clean_title}", ""]
    for index, raw in enumerate(sections):
        if not isinstance(raw, dict):
            raise ValueError(f"সেকশন {index + 1} একটি অবজেক্ট হতে হবে")
        heading_raw = raw.get("heading", raw.get("title", ""))
        content_raw = raw.get("content", raw.get("body", ""))
        if heading_raw is None:
            heading_raw = ""
        if content_raw is None:
            content_raw = ""
        if not isinstance(heading_raw, str) or not isinstance(content_raw, str):
            raise ValueError(f"সেকশন {index + 1}-এর heading/content টেক্সট হতে হবে")
        heading = heading_raw.strip()
        if heading:
            lines.extend([f"## {heading}", ""])
        body = content_raw.rstrip()
        if body:
            lines.extend([body, ""])
    return "\n".join(lines).rstrip() + "\n"


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    raise ValueError("CSV সেলে শুধু সাধারণ মান (টেক্সট/সংখ্যা) ব্যবহার করা যাবে")


def _build_csv(headers: Any, rows: Any) -> str:
    if not isinstance(headers, (list, tuple)) or not headers:
        raise ValueError("headers একটি অ-খালি তালিকা হতে হবে")
    if len(headers) > _MAX_CSV_COLUMNS:
        raise ValueError("অনেক বেশি কলাম")
    header_cells = [_csv_cell(cell) for cell in headers]
    if not isinstance(rows, (list, tuple)):
        raise ValueError("rows একটি তালিকা হতে হবে")
    if len(rows) > _MAX_CSV_ROWS:
        raise ValueError("অনেক বেশি সারি")
    built_rows: list[list[str]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, (list, tuple)):
            raise ValueError(f"সারি {index + 1} একটি তালিকা হতে হবে")
        if len(row) != len(header_cells):
            raise ValueError(
                f"সারি {index + 1}-এর কলাম সংখ্যা headers-এর সাথে মেলে না "
                f"({len(row)} != {len(header_cells)})"
            )
        built_rows.append([_csv_cell(cell) for cell in row])
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header_cells)
    writer.writerows(built_rows)
    return buffer.getvalue()


def _generate_markdown_impl(root: Path, title: Any, sections: Any) -> str:
    content = _build_markdown(title, sections)
    filename = f"{_slugify(str(title))}.md"
    saved_name, size = _write_document(root, filename, content)
    return f"মার্কডাউন ডকুমেন্ট তৈরি হয়েছে: {saved_name} ({size} বাইট)।"


def _generate_csv_impl(root: Path, headers: Any, rows: Any) -> str:
    content = _build_csv(headers, rows)
    filename = "table.csv"
    saved_name, size = _write_document(root, filename, content)
    return f"CSV ফাইল তৈরি হয়েছে: {saved_name} ({size} বাইট)।"


def _list_sandbox_files_impl(root: Path) -> str:
    resolved = root.expanduser().resolve()
    if not resolved.exists():
        return "স্যান্ডবক্সে কোনো ফাইল নেই।"
    if not resolved.is_dir():
        raise ValueError("স্যান্ডবক্স পাথ একটি ফাইল, ডিরেক্টরি নয়")
    files: list[Path] = []
    for entry in resolved.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        files.append(entry)
    files.sort(key=lambda item: item.name.lower())
    if not files:
        return "স্যান্ডবক্সে কোনো ফাইল নেই।"
    if len(files) > _MAX_LISTED_FILES:
        files = files[:_MAX_LISTED_FILES]
    lines = [f"স্যান্ডবক্স ফাইল ({len(files)}):"]
    for entry in files:
        size = entry.stat().st_size
        lines.append(f"- {entry.name} ({size} বাইট)")
    return "\n".join(lines)


def _read_sandbox_file_impl(root: Path, filename: Any) -> str:
    resolved = root.expanduser().resolve()
    path = _sandbox_path(resolved, filename)
    if path.is_symlink():
        raise ValueError("সিমলিংক ফাইল পড়া যাবে না")
    if not path.is_file():
        raise FileNotFoundError(f"ফাইল পাওয়া যায়নি: {_validate_filename(filename)}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("ফাইল অনুমোদিত সীমার চেয়ে বড়")
    return path.read_text(encoding="utf-8")


def _write_sandbox_file_impl(root: Path, filename: Any, content: Any) -> str:
    if not isinstance(content, str):
        raise ValueError("content অবশ্যই টেক্সট হতে হবে")
    saved_name, size = _write_document(root, _validate_filename(filename), content)
    return f"ফাইল সংরক্ষিত হয়েছে: {saved_name} ({size} বাইট)।"


def _parameters_generate_markdown() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Document title (rendered as the H1 heading)",
            },
            "sections": {
                "type": "array",
                "description": "Ordered sections for the document",
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {
                            "type": "string",
                            "description": "Section heading (rendered as H2)",
                        },
                        "content": {
                            "type": "string",
                            "description": "Section body text",
                        },
                    },
                    "required": ["heading", "content"],
                },
            },
        },
        "required": ["title", "sections"],
    }


def _parameters_generate_csv() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "headers": {
                "type": "array",
                "description": "Column headers",
                "items": {"type": "string"},
            },
            "rows": {
                "type": "array",
                "description": "Table rows; each row is an array of cell values",
                "items": {
                    "type": "array",
                    "items": {"type": ["string", "number", "boolean", "null"]},
                },
            },
        },
        "required": ["headers", "rows"],
    }


def _parameters_read_file() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "File name inside the sandbox (single name, no path)",
            }
        },
        "required": ["filename"],
    }


def _parameters_write_file() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "File name inside the sandbox (single name, no path)",
            },
            "content": {
                "type": "string",
                "description": "UTF-8 text content to write",
            },
        },
        "required": ["filename", "content"],
    }


def build_productivity_tools(sandbox_dir: Path | str | None = None) -> list[Tool]:
    """Build the productivity tools bound to a sandbox directory.

    When ``sandbox_dir`` is ``None`` the tools resolve ``DEFAULT_SANDBOX_DIR``
    on each call (so it stays patchable for tests). Passing a directory (e.g.
    ``tmp_path``) confines every tool in the returned list to that root.
    """
    configured: Path | None = Path(sandbox_dir).expanduser() if sandbox_dir is not None else None

    def _root() -> Path:
        return _sandbox_root(configured)

    async def _run_generate_markdown(title: str, sections: list[dict[str, Any]]) -> str:
        return _generate_markdown_impl(_root(), title, sections)

    async def _run_generate_csv(headers: list[Any], rows: list[list[Any]]) -> str:
        return _generate_csv_impl(_root(), headers, rows)

    async def _run_list_sandbox_files() -> str:
        return _list_sandbox_files_impl(_root())

    async def _run_read_sandbox_file(filename: str) -> str:
        return _read_sandbox_file_impl(_root(), filename)

    async def _run_write_sandbox_file(filename: str, content: str) -> str:
        return _write_sandbox_file_impl(_root(), filename, content)

    return [
        Tool(
            name="generate_markdown",
            description=(
                "Generate a formatted Markdown document from a title and sections, "
                "saved inside the sandbox folder."
            ),
            parameters=_parameters_generate_markdown(),
            run=_run_generate_markdown,
            risk="medium",
            metadata={"sandboxed": True, "writes_file": True},
        ),
        Tool(
            name="generate_csv",
            description=(
                "Generate a CSV file from column headers and rows, saved inside the sandbox folder."
            ),
            parameters=_parameters_generate_csv(),
            run=_run_generate_csv,
            risk="medium",
            metadata={"sandboxed": True, "writes_file": True},
        ),
        Tool(
            name="list_sandbox_files",
            description="List the files currently stored in the sandbox folder.",
            parameters={"type": "object", "properties": {}},
            run=_run_list_sandbox_files,
            risk="low",
            metadata={"sandboxed": True, "writes_file": False},
        ),
        Tool(
            name="read_sandbox_file",
            description="Read a UTF-8 text file from the sandbox folder by name.",
            parameters=_parameters_read_file(),
            run=_run_read_sandbox_file,
            risk="low",
            metadata={"sandboxed": True, "writes_file": False},
        ),
        Tool(
            name="write_sandbox_file",
            description=(
                "Write UTF-8 text content to a file inside the sandbox folder "
                "(policy-controlled; paths outside the sandbox are rejected)."
            ),
            parameters=_parameters_write_file(),
            run=_run_write_sandbox_file,
            risk="medium",
            metadata={"sandboxed": True, "writes_file": True},
        ),
    ]


def build_productivity_registry(sandbox_dir: Path | str | None = None) -> ToolRegistry:
    """Return a registry with the four builtins plus the productivity tools.

    Pass this registry to ``core.tools.mcp_server.build_mcp_server(registry=...)``
    or the agent executor to expose the sandboxed productivity tools. The policy
    allowlist (:mod:`core.tools.policy`) remains authoritative at call time.
    """
    return ToolRegistry([*build_default_tools(), *build_productivity_tools(sandbox_dir)])


_DEFAULT_TOOLS = build_productivity_tools()
generate_markdown: Tool = _DEFAULT_TOOLS[0]
generate_csv: Tool = _DEFAULT_TOOLS[1]
list_sandbox_files: Tool = _DEFAULT_TOOLS[2]
read_sandbox_file: Tool = _DEFAULT_TOOLS[3]
write_sandbox_file: Tool = _DEFAULT_TOOLS[4]
