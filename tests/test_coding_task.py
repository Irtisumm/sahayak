"""Integration tests for /build task delivery (offline, fake LLM)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from apps import coding_task
from core.db.models import Outbox
from tests.conftest import SpyingQueue

_SITE = {
    "files": {
        "index.html": (
            '<!doctype html><html><head><link rel="stylesheet" href="styles.css">'
            "</head><body><h1>Demo</h1><script src=\"script.js\"></script></body></html>"
        ),
        "styles.css": "body { font-family: sans-serif; }\n",
        "script.js": "document.body.dataset.ready = '1';\n",
    }
}
_SITE_V2 = {
    "files": {
        "index.html": (
            '<!doctype html><html><head><link rel="stylesheet" href="styles.css">'
            "</head><body><h1>Demo v2</h1><script src=\"script.js\"></script></body></html>"
        ),
    }
}


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    runner = tmp_path / "runner" / "run_acceptance.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("# fake\n", encoding="utf-8")
    token = tmp_path / "bridge.token"
    token.write_text("synthetic-token", encoding="utf-8")
    results = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results))
    monkeypatch.delenv("SAHAYAK_TASK_LEDGER", raising=False)
    return results


class _FakeLLM:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = list(payloads)
        self.calls = 0

    async def complete(self, *_args, **_kwargs):
        payload = self.payloads[min(self.calls, len(self.payloads) - 1)]
        self.calls += 1
        return SimpleNamespace(text=json.dumps(payload))


async def _outbox_payloads(deps) -> list[dict[str, object]]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
        return [dict(row.payload or {}) for row in rows]


def test_parse_build_command() -> None:
    assert coding_task.parse_build_command("/build new a portfolio") == (None, "a portfolio")
    assert coding_task.parse_build_command("/build my-site make it blue") == (
        "my-site",
        "make it blue",
    )


async def test_build_creates_version_and_followup_creates_version_two(
    fake_deps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    fake_deps.llm = _FakeLLM([_SITE, _SITE_V2])
    fake_deps.queue = SpyingQueue()

    await coding_task._run_build(
        fake_deps, "12345", None, "Build a simple demo website", "build-one"
    )
    payloads = await _outbox_payloads(fake_deps)
    assert [p.get("type", "text") for p in payloads] == ["text", "text", "document"]
    assert str(payloads[0]["text"]) == coding_task.BUILD_ACK
    assert "সংস্করণ: 1" in str(payloads[1]["text"])
    zip_path = Path(str(payloads[2]["path"]))
    with zipfile.ZipFile(zip_path) as archive:
        assert "index.html" in archive.namelist()

    project_id = "build-a-simple-demo-website"
    await coding_task._run_build(
        fake_deps, "12345", project_id, "Change the heading to Demo v2", "build-two"
    )
    payloads = await _outbox_payloads(fake_deps)
    assert "সংস্করণ: 2" in str(payloads[-2]["text"])
    zip_path = Path(str(payloads[-1]["path"]))
    with zipfile.ZipFile(zip_path) as archive:
        assert "Demo v2" in archive.read("index.html").decode()
        assert "styles.css" in archive.namelist()
