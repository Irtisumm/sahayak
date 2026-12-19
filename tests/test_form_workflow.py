"""Natural-language form preparation and approval handoff."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from apps import form_workflow

INCIDENT = (
    "https://httpbin.org/forms/post ওয়েবসাইটে Alice নাম দিয়ে একটি test form "
    "পূরণ করো। সাবমিট করার আগে আমার অনুমতি নাও।"
)


def test_detect_form_request_uses_url_and_dynamic_name_hint() -> None:
    detected = form_workflow.detect_form_request(INCIDENT)
    assert detected is not None
    url, hints = detected
    assert url == "https://httpbin.org/forms/post"
    assert hints["name"] == "Alice"
    assert form_workflow.detect_form_request("https://example.com/about") is None
    assert form_workflow.detect_form_request("শুধু কথা বলি") is None


async def test_natural_form_request_starts_preparation_not_generic_task(
    fake_deps, monkeypatch
) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    async def start(_deps, _chat, url, hints):
        calls.append((url, hints))
        return "preparing"

    monkeypatch.setattr(form_workflow, "start_form_preparation", start)
    from apps import natural_language

    reply = await natural_language.handle_owner_text(fake_deps, "12345", INCIDENT)
    assert reply == "preparing"
    assert calls and calls[0][0] == "https://httpbin.org/forms/post"


async def test_preparation_result_creates_scoped_approval(
    fake_deps, tmp_path: Path, monkeypatch
) -> None:
    slug = "task-prep"
    task_dir = tmp_path / slug
    task_dir.mkdir(parents=True)
    plan = task_dir / "form_plan.json"
    plan.write_text(
        json.dumps(
            {
                "url": "https://httpbin.org/forms/post",
                "submitted": False,
                "fields": [{"name": "custname", "value": "Alice"}],
            }
        ),
        encoding="utf-8",
    )
    snapshot = SimpleNamespace(
        status="succeeded",
        artifacts=({"path": str(plan), "verified": True, "size": 10, "sha256": "a" * 64},),
    )
    captured: list[tuple[str, dict[str, str]]] = []

    async def snapshot_fn(_deps, _slug, _chat):
        return snapshot

    async def approval(_deps, _chat, url, fields):
        captured.append((url, fields))
        return SimpleNamespace(id="apr_test")

    monkeypatch.setattr(form_workflow.task_records, "snapshot", snapshot_fn)
    monkeypatch.setattr(form_workflow.approval_workflow, "create_form_approval_fields", approval)
    await form_workflow._finalize_preparation(
        fake_deps, "12345", slug, "https://httpbin.org/forms/post", tmp_path
    )
    assert captured == [("https://httpbin.org/forms/post", {"custname": "Alice"})]
