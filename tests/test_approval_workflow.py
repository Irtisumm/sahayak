"""Owner approval workflow for browser form submission."""
from __future__ import annotations

from sqlalchemy import select

from apps import approval_workflow
from core.db.models import Approval, Outbox


async def test_form_approval_is_exact_one_time_and_owner_scoped(fake_deps, monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr("apps.agent_tasks.agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        "apps.agent_tasks.schedule_agent_task",
        lambda _deps, _chat, prompt: scheduled.append(prompt),
    )
    approval = await approval_workflow.create_form_approval(
        fake_deps,
        "12345",
        "https://httpbin.org/forms/post",
        ["custname=Alice", "custemail=alice@example.test"],
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Approval, approval.id)
        outbox = (
            await session.scalars(
                select(Outbox).where(Outbox.dedupe_key == f"approval:{approval.id}:request")
            )
        ).one()
    assert row is not None and row.status == "pending"
    assert outbox.payload["buttons"][0][0]["callback_data"].endswith(":approve")
    assert "https://httpbin.org/forms/post" in outbox.payload["text"]

    denied = await approval_workflow.handle_approval_callback(
        fake_deps, "99999", f"{approval_workflow.CALLBACK_PREFIX}{approval.id}:approve"
    )
    assert "আপনার জন্য নয়" in denied
    assert scheduled == []

    result = await approval_workflow.handle_approval_callback(
        fake_deps, "12345", f"{approval_workflow.CALLBACK_PREFIX}{approval.id}:approve"
    )
    assert "অনুমোদিত" in result
    assert len(scheduled) == 1
    assert "https://httpbin.org/forms/post" in scheduled[0]
    assert "custname=Alice" in scheduled[0]

    replay = await approval_workflow.handle_approval_callback(
        fake_deps, "12345", f"{approval_workflow.CALLBACK_PREFIX}{approval.id}:approve"
    )
    assert "ইতিমধ্যে" in replay
    assert len(scheduled) == 1
    async with fake_deps.session_factory() as session:
        assert (await session.get(Approval, approval.id)).status == "approved"


async def test_reject_never_schedules_a_submission(fake_deps, monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr("apps.agent_tasks.agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        "apps.agent_tasks.schedule_agent_task",
        lambda _deps, _chat, prompt: scheduled.append(prompt),
    )
    approval = await approval_workflow.create_form_approval(
        fake_deps, "12345", "https://httpbin.org/forms/post", ["name=Alice"]
    )
    reply = await approval_workflow.handle_approval_callback(
        fake_deps, "12345", f"{approval_workflow.CALLBACK_PREFIX}{approval.id}:reject"
    )
    assert "জমা দেওয়া হয়নি" in reply
    assert scheduled == []
    async with fake_deps.session_factory() as session:
        assert (await session.get(Approval, approval.id)).status == "rejected"
