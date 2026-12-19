"""Natural-language owner controls."""

from __future__ import annotations

from types import SimpleNamespace

from apps import approval_workflow, natural_language


async def test_natural_bengali_approval_and_replay(fake_deps, monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr("apps.agent_tasks.agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        "apps.agent_tasks.schedule_agent_task",
        lambda _deps, _chat, prompt: scheduled.append(prompt),
    )
    await approval_workflow.create_form_approval(
        fake_deps, "12345", "https://httpbin.org/forms/post", ["name=Alice"]
    )
    reply = await natural_language.handle_owner_text(fake_deps, "12345", "তোমাকে অনুমতি দিলাম")
    assert reply is not None and "অনুমোদিত" in reply
    assert len(scheduled) == 1 and "httpbin.org" in scheduled[0]
    replay = await natural_language.handle_owner_text(fake_deps, "12345", "approve")
    assert replay is None  # no pending approval remains; normal chat resumes
    assert len(scheduled) == 1


async def test_ambiguous_multiple_approvals_ask_for_one(fake_deps, monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr("apps.agent_tasks.agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        "apps.agent_tasks.schedule_agent_task",
        lambda _deps, _chat, prompt: scheduled.append(prompt),
    )
    await approval_workflow.create_form_approval(
        fake_deps, "12345", "https://httpbin.org/forms/post", ["name=A"]
    )
    await approval_workflow.create_form_approval(
        fake_deps, "12345", "https://httpbin.org/forms/post", ["name=B"]
    )
    reply = await natural_language.handle_owner_text(fake_deps, "12345", "go ahead")
    assert reply is not None and "কোনটি" in reply
    assert scheduled == []


async def test_natural_language_pause_resume_cancel_single_task(fake_deps, monkeypatch) -> None:
    live = [SimpleNamespace(slug="task-live", status="running", goal="demo task")]
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr("apps.agent_tasks.active_agent_tasks", lambda _chat: tuple(live))

    async def pause(_deps, _chat, slug):
        calls.append(("pause", slug))
        return True

    async def resume(_deps, _chat, slug):
        calls.append(("resume", slug))
        return SimpleNamespace(status="resumed", slug=slug)

    async def cancel(_deps, _chat, slug):
        calls.append(("cancel", slug))
        return True

    monkeypatch.setattr("apps.agent_tasks.pause_agent_task", pause)
    monkeypatch.setattr("apps.agent_tasks.resume_agent_task", resume)
    monkeypatch.setattr("apps.agent_tasks.cancel_agent_task", cancel)

    paused = await natural_language.handle_owner_text(fake_deps, "12345", "একটু থামাও")
    assert paused is not None and "থামানো" in paused
    resumed = await natural_language.handle_owner_text(fake_deps, "12345", "চালিয়ে যাও")
    assert resumed is not None and "আবার চালু" in resumed
    cancelled = await natural_language.handle_owner_text(
        fake_deps, "12345", "কাজটা বাতিল করো"
    )
    assert cancelled is not None and "বাতিল" in cancelled
    assert calls == [("pause", "task-live"), ("resume", "task-live"), ("cancel", "task-live")]


async def test_non_owner_and_plain_chat_are_not_intercepted(fake_deps) -> None:
    assert await natural_language.handle_owner_text(fake_deps, "99999", "approve") is None
    assert await natural_language.handle_owner_text(fake_deps, "12345", "আজ আবহাওয়া কেমন?") is None
