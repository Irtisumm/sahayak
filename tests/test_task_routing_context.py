"""Tests for owner-scoped task-routing context (Phase 06 Agent 3).

Disposable SQLite databases only; no network, no credentials, no schema changes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from apps.memory import forget_fact, save_preferences
from apps.task_routing_context import (
    RoutingContext,
    build_router_context_for_owner,
    build_routing_context,
)
from core.config import Settings
from core.db.models import Conversation, Message, Task, User
from core.db.session import create_all
from core.deps import Deps
from core.security.auth import AuthService

OWNER = "555001"
OTHER = "555002"


def _settings(db_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token="test-token",
        telegram_api_base="https://api.telegram.org",
        telegram_webhook_secret="test-secret",
        owner_telegram_id=OWNER,
        memory_context_messages=10,
        _env_file=None,
    )


async def _deps(tmp_path: Path, name: str = "routing_context.db") -> Deps:
    deps = Deps(_settings(tmp_path / name))
    await create_all(deps.session_factory)
    async with deps.session_factory() as session:
        await AuthService().ensure_owner(session, telegram_id=OWNER, display_name="Owner")
        await session.commit()
    return deps


async def _owner_id(deps: Deps) -> uuid.UUID:
    async with deps.session_factory() as session:
        user_id = await session.scalar(select(User.id).where(User.role == "owner"))
    assert isinstance(user_id, uuid.UUID)
    return user_id


async def _seed_prefs(
    deps: Deps, user_id: uuid.UUID, prefs: dict[str, str], source_text: str | None = None
) -> None:
    async with deps.session_factory() as session:
        await save_preferences(session, user_id, prefs, source_text=source_text)
        await session.commit()


async def _seed_conversation(
    deps: Deps,
    user_id: uuid.UUID,
    exchanges: list[tuple[str, str]],
    *,
    chat_id: str = "chat-1",
) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    async with deps.session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                user_id=user_id,
                channel="telegram",
                chat_id=chat_id,
                last_message_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        await session.flush()
        for role, content in exchanges:
            session.add(
                Message(
                    conversation_id=conversation_id,
                    direction="in" if role == "user" else "out",
                    role=role,
                    text=content,
                    content={"text": content},
                )
            )
        await session.commit()
    return conversation_id


async def _add_user(deps: Deps, display_name: str = "Other") -> uuid.UUID:
    async with deps.session_factory() as session:
        user = User(display_name=display_name, role="member")
        session.add(user)
        await session.flush()
        user_id = user.id
        await session.commit()
    return user_id


# ── Bengali + English context ───────────────────────────────────────────────


async def test_bengali_and_english_context(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(
        deps,
        uid,
        {"নাম": "রহিম", "শহর": "ঢাকা"},
        source_text="আমার নাম রহিম, আমি ঢাকায় থাকি",
    )
    await _seed_prefs(
        deps, uid, {"favorite_food": "biryani"}, source_text="My favorite food is biryani"
    )
    await _seed_prefs(deps, uid, {"city": "Dhaka"}, source_text="I live in Dhaka")

    bengali = await build_routing_context(deps, "আমার নাম কী?")
    assert bengali.text == "আমার নাম কী?"
    assert "রহিম" in bengali.profile
    assert "রহিম" in bengali.rendered
    # The unasked location must not be dumped into this routing context.
    assert "ঢাকা" not in bengali.profile

    english = await build_routing_context(deps, "What is my favorite food?")
    assert "biryani" in english.profile
    assert "biryani" in english.rendered

    # Cross-language: a Bengali query reaches the English-keyed city fact.
    cross_language = await build_routing_context(deps, "আমি কোথায় থাকি?")
    assert "Dhaka" in cross_language.rendered


# ── Irrelevant query does not inject unrelated facts ────────────────────────


async def test_irrelevant_query_does_not_inject_unrelated_facts(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(deps, uid, {"নাম": "রহিম"})
    await _seed_prefs(deps, uid, {"favorite_food": "mango"})
    await _seed_conversation(
        deps,
        uid,
        [("user", "My favorite fruit is mango"), ("assistant", "Noted.")],
    )

    context = await build_routing_context(deps, "What is the weather in London?")

    assert context.rendered == ""
    assert "mango" not in context.rendered
    assert "mango" not in context.profile
    assert "mango" not in context.relevant_memory
    assert "mango" not in context.recent_conversation
    assert "রহিম" not in context.rendered


# ── Follow-up includes useful recent context ────────────────────────────────


async def test_followup_message_includes_recent_context(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(deps, uid, {"favorite_fruit": "mango"})
    await _seed_conversation(
        deps,
        uid,
        [
            ("user", "My favorite fruit is mango"),
            ("assistant", "Noted."),
        ],
    )

    context = await build_routing_context(deps, "What about that?")

    assert "mango" in context.recent_conversation
    assert "My favorite fruit is mango" in context.recent_conversation
    assert "mango" in context.rendered
    # Pronoun resolution enriches the memory retrieval query, so the relevant
    # fact also lands in the memory section.
    assert "mango" in context.relevant_memory


# ── Owner isolation ─────────────────────────────────────────────────────────


async def test_owner_isolation(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    owner_id = await _owner_id(deps)
    other_id = await _add_user(deps)
    await _seed_prefs(deps, owner_id, {"name": "OwnerSecret"})
    await _seed_prefs(deps, other_id, {"name": "OtherSecret"})
    await _seed_conversation(
        deps,
        other_id,
        [("user", "The other owner's private note is OtherOnlyNote")],
        chat_id="other-chat",
    )

    owner_context = await build_routing_context(deps, "What is my name?")
    assert "OwnerSecret" in owner_context.rendered
    assert "OtherSecret" not in owner_context.rendered
    assert "OtherOnlyNote" not in owner_context.rendered

    other_context = await build_router_context_for_owner(deps, other_id, "What is my name?")
    assert "OtherSecret" in other_context.rendered
    assert "OwnerSecret" not in other_context.rendered

    # Passing another owner's conversation_id must not leak its messages.
    async with deps.session_factory() as session:
        other_conversation = await session.scalar(
            select(Conversation.id).where(Conversation.user_id == other_id)
        )
    assert other_conversation is not None
    rejected = await build_router_context_for_owner(
        deps,
        owner_id,
        "What about that?",
        conversation_id=other_conversation,
    )
    assert "OtherOnlyNote" not in rejected.rendered


# ── DB failure fallback ─────────────────────────────────────────────────────


async def test_db_failure_returns_empty_context() -> None:
    class _BrokenFactory:
        def __call__(self) -> object:
            raise RuntimeError("database unavailable")

    deps = SimpleNamespace(
        settings=SimpleNamespace(owner_telegram_id=OWNER, memory_context_messages=10),
        session_factory=_BrokenFactory(),
    )

    context = await build_routing_context(deps, "Plan my project")

    assert isinstance(context, RoutingContext)
    assert context.text == "Plan my project"
    assert context.profile == ""
    assert context.relevant_memory == ""
    assert context.recent_conversation == ""
    assert context.rendered == ""


# ── Size bound ──────────────────────────────────────────────────────────────


async def test_context_respects_size_bound(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(deps, uid, {"project": "A" * 600})
    exchanges: list[tuple[str, str]] = []
    for index in range(12):
        exchanges.append(("user", f"project detail {index} " + "B" * 300))
        exchanges.append(("assistant", f"acknowledged {index} " + "C" * 300))
    await _seed_conversation(deps, uid, exchanges)

    bounded = await build_routing_context(deps, "Tell me more about that project", max_chars=300)
    assert len(bounded.rendered) <= 300
    assert len(bounded.profile) <= 300
    assert len(bounded.relevant_memory) <= 300
    assert len(bounded.recent_conversation) <= 300

    default_bounded = await build_routing_context(deps, "Tell me more about that project")
    assert len(default_bounded.rendered) <= 4000

    zero = await build_routing_context(deps, "Anything", max_chars=0)
    assert zero.rendered == ""


# ── Forgetting, supersession and secret material ────────────────────────────


async def test_respects_forgotten_superseded_and_secret_material(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(deps, uid, {"name": "OldName"})
    await _seed_prefs(deps, uid, {"name": "NewName"})
    await _seed_prefs(deps, uid, {"codename": "Nilpakhi-729"})
    await _seed_prefs(deps, uid, {"api_key": "sk-live-1234567890abcdef"})
    await _seed_conversation(
        deps,
        uid,
        [
            ("user", "My name is OldName"),
            ("user", "My password is hunter2"),
        ],
    )
    async with deps.session_factory() as session:
        await forget_fact(session, uid, "codename")
        await session.commit()

    name_context = await build_routing_context(deps, "What is my name?")
    assert "NewName" in name_context.rendered
    assert "OldName" not in name_context.rendered

    codename_context = await build_routing_context(deps, "What is my codename?")
    assert "Nilpakhi-729" not in codename_context.rendered

    secret_context = await build_routing_context(deps, "What is my api key?")
    assert "sk-live-1234567890abcdef" not in secret_context.rendered

    followup = await build_routing_context(deps, "What about that?")
    assert "hunter2" not in followup.rendered


# ── Wrapper accepts an open AsyncSession ────────────────────────────────────


async def test_router_context_for_owner_accepts_session(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _owner_id(deps)
    await _seed_prefs(deps, uid, {"city": "Dhaka"})

    async with deps.session_factory() as session:
        context = await build_router_context_for_owner(session, uid, "What is my city?")
    assert "Dhaka" in context.rendered


@pytest.mark.parametrize("text", ["", "hello"])
async def test_short_texts_are_safe(tmp_path: Path, text: str) -> None:
    deps = await _deps(tmp_path)
    context = await build_routing_context(deps, text)
    assert context.text == text
    assert len(context.rendered) <= 4000


async def _seed_task(
    deps: Deps,
    user_id: uuid.UUID,
    task_id: str,
    goal: str,
    *,
    status: str = "succeeded",
    result: dict[str, Any] | None = None,
    user_override: uuid.UUID | None = None,
) -> None:
    async with deps.session_factory() as session:
        session.add(
            Task(
                id=task_id,
                user_id=user_override or user_id,
                goal=goal,
                status=status,
                plan={},
                error={},
                result=result,
            )
        )
        await session.commit()


async def test_recent_tasks_recalled_and_owner_scoped(tmp_path: Path) -> None:
    deps = await _deps(tmp_path, "routing_tasks.db")
    uid = await _owner_id(deps)
    await _seed_task(
        deps,
        uid,
        "tsk_research_1",
        "Research Sundarbans mangrove loss",
        result={"artifacts": [{"path": "/tmp/report.md"}]},
    )
    await _seed_task(deps, uid, "tsk_website_1", "Build portfolio website", status="running")

    # A different owner's task must never leak into the owner's context.
    async with deps.session_factory() as session:
        other = User(
            id=uuid.uuid4(),
            display_name="Member",
            role="member",
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    assert other_id is not None
    await _seed_task(deps, other_id, "tsk_other_1", "Other owner task")

    context = await build_routing_context(deps, "continue the research")
    assert "[Recent Tasks]" in context.rendered
    assert "Sundarbans" in context.recent_tasks
    assert "portfolio website" in context.recent_tasks
    assert "1 artifacts" in context.recent_tasks
    assert "Other owner task" not in context.recent_tasks
    assert "Other owner task" not in context.rendered


async def test_project_context_rendered_from_workspace(tmp_path: Path, monkeypatch) -> None:
    from apps import project_workspace

    deps = await _deps(tmp_path, "routing_projects.db")
    fake_config = SimpleNamespace(results_dir=tmp_path / "results")
    monkeypatch.setattr(
        "apps.coding_task.AgentTaskConfig.from_env",
        classmethod(lambda cls, settings: fake_config),
    )
    project_workspace.create_project("555001", "Mangrove Report", root=tmp_path / "projects")

    context = await build_routing_context(deps, "add a section to the report")
    assert context.project_context != ""
    assert "[Active Project]" in context.rendered
    assert "Mangrove Report" in context.rendered


async def test_new_sections_absent_without_data(tmp_path: Path) -> None:
    deps = await _deps(tmp_path, "routing_empty.db")
    context = await build_routing_context(deps, "hello")
    assert context.project_context == ""
    assert context.recent_tasks == ""
    assert "[Active Project]" not in context.rendered
    assert "[Recent Tasks]" not in context.rendered
