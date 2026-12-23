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
    cancelled = await natural_language.handle_owner_text(fake_deps, "12345", "কাজটা বাতিল করো")
    assert cancelled is not None and "বাতিল" in cancelled
    assert calls == [("pause", "task-live"), ("resume", "task-live"), ("cancel", "task-live")]


async def test_non_owner_and_plain_chat_are_not_intercepted(fake_deps) -> None:
    assert await natural_language.handle_owner_text(fake_deps, "99999", "approve") is None
    assert await natural_language.handle_owner_text(fake_deps, "12345", "আজ আবহাওয়া কেমন?") is None


async def test_capability_admin_preview_never_saves_or_activates(fake_deps, monkeypatch) -> None:
    from apps import capability_admin

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("preview must not invoke persistence, approval, probes, or activation")

    monkeypatch.setattr(capability_admin, "propose_provider_activation", forbidden)
    reply = await natural_language.handle_owner_text(
        fake_deps,
        "12345",
        "add provider named Northstar provider_type=custom base_url=https://api.example.com/v1 model=gpt-4o-mini",
    )
    assert reply is not None
    assert "প্রয়োজনীয় তথ্যের উত্তর দিন" in reply
    assert "auth_method" in reply
    assert "vault" in reply


async def test_capability_activation_preview_is_explicitly_non_executing(
    fake_deps, monkeypatch
) -> None:
    from apps import capability_admin

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("activation preview must never activate")

    monkeypatch.setattr(capability_admin, "decide_capability_approval", forbidden)
    reply = await natural_language.handle_owner_text(
        fake_deps, "12345", "activate provider named Northstar"
    )
    assert reply is not None
    assert "অনুমোদন" in reply
    assert "কোনো activation অনুমোদন তৈরি করা হয়নি" in reply
    assert "কোনো পরিবর্তন করা হয়নি" in reply


async def test_capability_operations_without_exact_target_ask_questions(fake_deps) -> None:
    for command in (
        "test provider",
        "activate provider",
        "disable integration",
        "revoke provider",
    ):
        reply = await natural_language.handle_owner_text(fake_deps, "12345", command)
        assert reply is not None
        assert "কোনো operation করা হয়নি" in reply
        assert "Which capability" in reply


async def test_capability_list_and_unsupported_operations_report_no_mutation(fake_deps) -> None:
    for command in (
        "list providers",
        "test provider named Northstar",
        "disable integration named inventory",
        "revoke provider named Northstar",
    ):
        reply = await natural_language.handle_owner_text(fake_deps, "12345", command)
        assert reply is not None
        assert "কোনো পরিবর্তন করা হয়নি" in reply


async def test_capability_raw_secret_is_rejected_and_not_echoed(fake_deps) -> None:
    secret = "unlisted-raw-credential-value-4821"
    reply = await natural_language.handle_owner_text(
        fake_deps,
        "12345",
        "add provider named Northstar api_key=" + secret,
    )
    assert reply is not None
    assert "Credentials are not accepted" in reply
    assert "secret_ref" in reply
    assert secret not in reply


async def test_capability_add_never_mutates_incomplete_or_complete_data(
    fake_deps, monkeypatch
) -> None:
    from apps import capability_admin

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("chat add must never persist or propose without a supported service")

    monkeypatch.setattr(capability_admin, "propose_provider_activation", forbidden)
    complete_metadata = (
        "add provider named Northstar provider_type=custom "
        "base_url=https://api.example.com/v1 model=gpt-4o-mini auth_method=none"
    )
    incomplete = await natural_language.handle_owner_text(
        fake_deps, "12345", "add provider named Northstar"
    )
    assert incomplete is not None and "প্রয়োজনীয় তথ্য" in incomplete
    complete = await natural_language.handle_owner_text(fake_deps, "12345", complete_metadata)
    assert complete is not None
    assert "সংরক্ষণের operation" in complete
    assert "সংরক্ষণ করা হয়নি" in complete


async def test_malformed_capability_command_asks_for_clarification(fake_deps) -> None:
    reply = await natural_language.handle_owner_text(
        fake_deps, "12345", "add and activate providers and integrations"
    )
    assert reply is not None
    assert "স্পষ্ট করুন" in reply
    assert "Which single operation" in reply
    assert "provider or an integration" in reply


async def test_capability_intents_are_owner_only_and_plain_chat_is_unchanged(fake_deps) -> None:
    assert await natural_language.handle_owner_text(fake_deps, "99999", "list providers") is None
    assert await natural_language.handle_owner_text(fake_deps, "12345", "আজ আবহাওয়া কেমন?") is None


async def test_current_provider_question_reports_trusted_route(fake_deps) -> None:
    reply = await natural_language.handle_owner_text(
        fake_deps, "12345", "What AI provider and model are you currently using?"
    )
    assert reply is not None
    assert "legacy" in reply
    assert "মডেল" in reply or "model" in reply.casefold()
    assert "নির্বাচিত নেই" in reply


async def test_configure_different_provider_explains_secure_onboarding(fake_deps) -> None:
    reply = await natural_language.handle_owner_text(
        fake_deps,
        "12345",
        "I want to configure and use a different OpenAI-compatible AI provider.",
    )
    assert reply is not None
    assert "sahayak_secret.py" in reply
    assert "/provider add" in reply
    assert "Telegram" in reply
    assert "এখনো কোনো প্রোভাইডার তৈরি, যাচাই বা সক্রিয় করা হয়নি" in reply
