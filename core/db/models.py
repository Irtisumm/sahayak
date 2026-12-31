"""SQLAlchemy ORM models — the full schema (22 tables).

Covers every table with DDL in PROJECT_PLAN.md 6.3 (19 tables) plus the three
added in Step 2 (`conversations`, `messages`, `settings`).

Types are **dialect-portable** so ``Base.metadata.create_all`` works on both
Postgres and SQLite (LITE MODE):

- UUID columns use the generic ``Uuid`` (native UUID on PG, CHAR(32) on SQLite)
  with a Python-side ``uuid.uuid4`` default (the Postgres migration adds a
  ``gen_random_uuid()`` server default).
- JSON columns are ``JSON().with_variant(JSONB, "postgresql")``.
- ``embedding`` is ``Vector(768).with_variant(JSON, "sqlite")``.

Descending / partial / HNSW indexes are created in the Alembic migrations, not
here, and are Postgres-only (the SQLite path uses ``create_all`` and skips them).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
    case,
    func,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base

_JSON = JSON().with_variant(JSONB(), "postgresql")
_EMBEDDING = Vector(768).with_variant(JSON(), "sqlite")
# SQLite only auto-increments an `INTEGER PRIMARY KEY` (rowid alias), so the
# surrogate bigint PKs use INTEGER on SQLite and BIGINT on Postgres.
_BIGPK = BigInteger().with_variant(Integer, "sqlite")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'member', 'viewer')", name="ck_users_role"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    locale: Mapped[str | None] = mapped_column(Text, default="bn")
    timezone: Mapped[str | None] = mapped_column(Text, default="Asia/Kuala_Lumpur")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ChannelIdentity(Base):
    __tablename__ = "channel_identities"
    __table_args__ = (
        CheckConstraint(
            "channel IN ('telegram', 'whatsapp', 'web')", name="ck_channel_identities_channel"
        ),
        UniqueConstraint("channel", "channel_user_id", name="uq_channel_identities_channel"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    allowed: Mapped[bool | None] = mapped_column(Boolean, default=True)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("channel", "channel_message_id", name="uq_events_channel_message"),
        CheckConstraint(
            "status IN ('pending', 'processed', 'ignored', 'failed')", name="ck_events_status"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    channel_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Any] = mapped_column(_JSON, nullable=False)
    status: Mapped[str | None] = mapped_column(Text, default="pending")
    # Durable processing claim (Phase 01B Task A): a lease token written
    # atomically while a worker processes this event. A pending event whose
    # token is null or whose lease has expired is re-enqueued by recovery; the
    # token is retained so a stale worker cannot finalize a reassigned claim.
    claim_token: Mapped[str | None] = mapped_column(Text)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("channel", "chat_id", name="uq_conversations_channel_chat"),
        CheckConstraint(
            "channel IN ('telegram', 'whatsapp', 'web')", name="ck_conversations_channel"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    context_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("direction IN ('in', 'out')", name="ck_messages_direction"),
        CheckConstraint("role IN ('user', 'assistant', 'system')", name="ck_messages_role"),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    content: Mapped[Any] = mapped_column(_JSON, nullable=False, default=dict)
    event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("events.id"))
    task_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id"))
    channel_message_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'planning', 'running', 'waiting_approval', "
            "'verifying', 'succeeded', 'failed', 'cancelled', 'awaiting_input')",
            name="ck_tasks_status",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # 'tsk_' + ULID
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    parent_task_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id"))
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("events.id"))
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    plan: Mapped[Any] = mapped_column(_JSON)
    result: Mapped[Any] = mapped_column(_JSON)
    error: Mapped[Any] = mapped_column(_JSON)
    reply_channel: Mapped[str | None] = mapped_column(Text)
    reply_chat_id: Mapped[str | None] = mapped_column(Text)
    token_usage: Mapped[Any] = mapped_column(_JSON, default=dict)
    # Immutable provider route snapshot for task-level model pinning; never store credentials.
    provider_selection: Mapped[Any | None] = mapped_column(_JSON)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_task_steps_task_seq"),
        CheckConstraint(
            "kind IN ('thought', 'tool', 'critic', 'final')", name="ck_task_steps_kind"
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(Text, ForeignKey("tasks.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[Any] = mapped_column(_JSON, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ToolCall(Base):
    __tablename__ = "tool_calls"

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    step_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("task_steps.id", ondelete="CASCADE")
    )
    tool_name: Mapped[str] = mapped_column(Text, nullable=False)
    args: Mapped[Any] = mapped_column(_JSON)
    output: Mapped[Any] = mapped_column(_JSON)  # truncated; large outputs go to artifacts
    risk: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('action', 'skill_change', 'prompt_change')", name="ck_approvals_kind"
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')", name="ck_approvals_status"
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # 'apr_...'
    task_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id"))
    proposal_id: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Any] = mapped_column(_JSON)
    status: Mapped[str | None] = mapped_column(Text, default="pending")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Memory(Base):
    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint(
            "type IN ('fact', 'preference', 'episode', 'lesson')", name="ck_memories_type"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[Any] = mapped_column(_EMBEDDING)
    importance: Mapped[float | None] = mapped_column(Float, default=0.5)
    source: Mapped[str | None] = mapped_column(Text)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Skill(Base):
    __tablename__ = "skills"
    __table_args__ = (
        CheckConstraint("origin IN ('manual', 'teach', 'reflection')", name="ck_skills_origin"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # slug
    description: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[Any] = mapped_column(_EMBEDDING)
    active_version: Mapped[int | None] = mapped_column(Integer)
    enabled: Mapped[bool | None] = mapped_column(Boolean, default=True)
    origin: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SkillVersion(Base):
    __tablename__ = "skill_versions"

    skill_id: Mapped[str] = mapped_column(
        Text, ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    git_commit: Mapped[str] = mapped_column(Text, nullable=False)
    manifest: Mapped[Any] = mapped_column(_JSON, nullable=False)
    test_report: Mapped[Any] = mapped_column(_JSON)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SkillRun(Base):
    __tablename__ = "skill_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["skill_id", "version"],
            ["skill_versions.skill_id", "skill_versions.version"],
            name="fk_skill_runs_skill_version",
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    skill_id: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int | None] = mapped_column(Integer)
    task_id: Mapped[str | None] = mapped_column(Text, ForeignKey("tasks.id"))
    success: Mapped[bool | None] = mapped_column(Boolean)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Demonstration(Base):
    __tablename__ = "demonstrations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('recording', 'processing', 'proposed', 'done', 'aborted')",
            name="ck_demonstrations_status",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str | None] = mapped_column(Text, default="recording")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class DemoEvent(Base):
    __tablename__ = "demo_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('text', 'screenshot', 'browser_trace', 'file')", name="ck_demo_events_kind"
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    demo_id: Mapped[str] = mapped_column(Text, ForeignKey("demonstrations.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[Any] = mapped_column(_JSON, nullable=False)


class Reflection(Base):
    __tablename__ = "reflections"

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(Text, ForeignKey("tasks.id"), unique=True)
    outcome: Mapped[str | None] = mapped_column(Text)
    analysis: Mapped[Any] = mapped_column(_JSON)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ImprovementProposal(Base):
    __tablename__ = "improvement_proposals"
    __table_args__ = (
        CheckConstraint(
            "source_kind IN ('demo', 'reflection', 'user_feedback')",
            name="ck_improvement_proposals_source_kind",
        ),
        CheckConstraint(
            "status IN ('draft', 'testing', 'awaiting_approval', 'applied', 'rejected')",
            name="ck_improvement_proposals_status",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_kind: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str | None] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    diff: Mapped[str | None] = mapped_column(Text)
    test_report: Mapped[Any] = mapped_column(_JSON)
    status: Mapped[str | None] = mapped_column(Text, default="draft")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Schedule(Base):
    __tablename__ = "schedules"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    cron: Mapped[str | None] = mapped_column(Text)
    run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool | None] = mapped_column(Boolean, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Secret(Base):
    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_secrets_user_name"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(Text, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed', 'dead')",
            name="ck_outbox_status",
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    channel: Mapped[str | None] = mapped_column(Text)
    chat_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[Any] = mapped_column(_JSON, nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True)
    status: Mapped[str | None] = mapped_column(Text, default="pending")
    attempts: Mapped[int | None] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(_JSON, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    actor: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str | None] = mapped_column(Text)
    details: Mapped[Any] = mapped_column(_JSON)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class UserPreference(Base):
    """Learned per-user preferences (Step 4): ``আমার নাম X``, ``আমি Y-এ থাকি``.

    Key/value, one row per (user, key); the chat system prompt renders these as
    ``User info: নাম=রহিম, শহর=ঢাকা``. Strictly user-scoped (no cross-user access).
    """

    __tablename__ = "user_prefs"
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_user_prefs_user_key"),)

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    # Provenance: which user message this fact came from, and how sure we are.
    source_text: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(default=1.0)
    # Forgetting boundary (Phase 01B Task B): when this key was last forgotten
    # and then relearned, historical content created BEFORE this instant that
    # mentions the key is treated as superseded and filtered from retrieval.
    forgotten_before_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ForgottenFact(Base):
    """Deletion marker (tombstone) for forgotten personal facts (Phase 01).

    Stores ONLY the normalized fact key — never the forgotten value — so old
    messages, chunks and summaries can be suppressed from retrieval while the
    forgotten information itself is not retained. Cleared when the owner
    explicitly relearns the fact.
    """

    __tablename__ = "forgotten_facts"
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_forgotten_facts_user_key"),)

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(Text, nullable=False)
    forgotten_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MemoryChunk(Base):
    """Longer-term episodic memory for hybrid RAG (Step 5).

    Important conversation turns, user facts and notes are stored as searchable
    chunks (keyword-scored offline retrieval — no external vector server).
    """

    __tablename__ = "memory_chunks"
    __table_args__ = (
        CheckConstraint(
            "chunk_type IN ('conversation', 'fact', 'note', 'doc')",
            name="ck_memory_chunks_type",
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chunk_type: Mapped[str] = mapped_column(Text, nullable=False, default="conversation")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    keywords: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ProceduralSkill(Base):
    """Reusable procedural skill (Step 5): trigger → tool steps, learned from use.

    Distinct from the git-versioned ``Skill`` library above — that is *what a
    skill does when authored as code*, this is a lightweight user routine.
    """

    __tablename__ = "procedural_skills"

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    trigger_patterns: Mapped[Any] = mapped_column(_JSON, default=list)
    steps_or_tools: Mapped[Any] = mapped_column(_JSON, default=list)
    description: Mapped[str | None] = mapped_column(Text)
    success_count: Mapped[int | None] = mapped_column(default=0)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MemoryFact(Base):
    """Structured, typed, lifecycle-aware personal fact (Phase 02).

    The durable semantic-memory store. Superseding does NOT overwrite in place:
    the old row gets ``status='superseded'`` + ``superseded_by`` so history stays
    auditable and a correction is reversible. Forgotten rows get
    ``status='forgotten'`` (``forgotten_facts`` remains the key-only tombstone).
    ``dedupe_hash`` makes repeat ingestion of the same (key, value) idempotent.
    """

    __tablename__ = "memory_facts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'superseded', 'forgotten', 'expired')",
            name="ck_memory_facts_status",
        ),
        # Exactly ONE active value per (user, key): a partial unique index keeps
        # concurrent writers from creating duplicate active rows, while still
        # allowing historical superseded/forgotten rows with the same hash.
        Index(
            "uq_memory_facts_active_key",
            "user_id",
            "key",
            unique=True,
            sqlite_where=text("status = 'active'"),
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(Text, nullable=False)  # canonical key
    value: Mapped[str] = mapped_column(Text, nullable=False)
    value_type: Mapped[str] = mapped_column(Text, nullable=False, default="text")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.9)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    language: Mapped[str | None] = mapped_column(Text)  # bn | en | mixed
    # Provenance
    source_message_id: Mapped[int | None] = mapped_column(_BIGPK)
    source_text: Mapped[str | None] = mapped_column(Text)
    source_kind: Mapped[str | None] = mapped_column(Text)  # explicit_user | inferred
    # Lifecycle
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_by: Mapped[int | None] = mapped_column(_BIGPK)
    dedupe_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MemoryEpisode(Base):
    """Episodic memory: an important event, outcome or learned experience.

    Bounded growth is enforced by the store (dedupe on ``dedupe_hash`` plus a
    per-user cap that evicts the lowest-salience, oldest episodes).
    """

    __tablename__ = "memory_episodes"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('event', 'task_outcome', 'project', 'lesson', 'experience')",
            name="ck_memory_episodes_kind",
        ),
        UniqueConstraint("user_id", "dedupe_hash", name="uq_memory_episodes_dedupe"),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="event")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    salience: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    keywords: Mapped[str | None] = mapped_column(Text)
    source_message_id: Mapped[int | None] = mapped_column(_BIGPK)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dedupe_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MemoryEmbedding(Base):
    """Versioned vector index entry for a fact or episode (Phase 02B).

    Keyed by ``model_id`` so a model change is a *reindex*, never a silent
    mismatch: retrieval only uses vectors whose ``model_id`` and ``dim`` match the
    active provider, and stale rows are ignored until reindexed. The vector is
    stored as JSON (dialect-portable) because retrieval runs locally at a bounded
    scale; no external vector database is involved.
    """

    __tablename__ = "memory_embeddings"
    __table_args__ = (
        CheckConstraint("target_kind IN ('fact', 'episode')", name="ck_memory_embeddings_kind"),
        UniqueConstraint(
            "user_id",
            "target_kind",
            "target_id",
            "model_id",
            name="uq_memory_embeddings_target",
        ),
    )

    id: Mapped[int] = mapped_column(_BIGPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_kind: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[int] = mapped_column(_BIGPK, nullable=False)
    model_id: Mapped[str] = mapped_column(Text, nullable=False)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[Any] = mapped_column(_JSON, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ProviderConfig(Base):
    """Provider metadata and limits; credential material lives only in ``secrets``."""

    __tablename__ = "provider_configs"
    __table_args__ = (
        UniqueConstraint("name", name="uq_provider_configs_name"),
        CheckConstraint(
            "provider_type IN ('llm', 'embedding', 'image', 'audio', 'rerank', 'other', 'custom')",
            name="ck_provider_configs_provider_type",
        ),
        CheckConstraint(
            "auth_method IN ('none', 'secret_ref')",
            name="ck_provider_configs_auth_method",
        ),
        CheckConstraint(
            "lifecycle_state IN ('registered', 'pending_validation', 'validated', 'active', "
            "'fallback', 'disabled', 'unhealthy', 'revoked')",
            name="ck_provider_configs_lifecycle_state",
        ),
        CheckConstraint(
            "validation_status IN ('unvalidated', 'valid', 'invalid', 'error')",
            name="ck_provider_configs_validation_status",
        ),
        CheckConstraint("context_window_tokens > 0", name="ck_provider_configs_context_window"),
        CheckConstraint("max_output_tokens > 0", name="ck_provider_configs_max_output"),
        CheckConstraint(
            "max_output_tokens <= context_window_tokens",
            name="ck_provider_configs_output_within_context",
        ),
        CheckConstraint("timeout_seconds > 0", name="ck_provider_configs_timeout"),
        CheckConstraint("max_concurrency > 0", name="ck_provider_configs_concurrency"),
        CheckConstraint(
            "fallback_order IS NULL OR fallback_order >= 0",
            name="ck_provider_configs_fallback_order",
        ),
        CheckConstraint("config_version > 0", name="ck_provider_configs_version"),
        CheckConstraint(
            "price_input_per_million IS NULL OR price_input_per_million >= 0",
            name="ck_provider_configs_price_input",
        ),
        CheckConstraint(
            "price_output_per_million IS NULL OR price_output_per_million >= 0",
            name="ck_provider_configs_price_output",
        ),
        CheckConstraint(
            "pricing_model IN ('token', 'fixed_subscription')",
            name="ck_provider_configs_pricing_model",
        ),
        CheckConstraint(
            "(pricing_model = 'token' AND fixed_cost_usd IS NULL "
            "AND included_input_tokens IS NULL AND included_output_tokens IS NULL) OR "
            "(pricing_model = 'fixed_subscription' AND price_input_per_million IS NULL "
            "AND price_output_per_million IS NULL AND fixed_cost_usd IS NOT NULL "
            "AND fixed_cost_usd > 0 AND included_input_tokens IS NOT NULL "
            "AND included_input_tokens >= 0 AND included_output_tokens IS NOT NULL "
            "AND included_output_tokens >= 1)",
            name="ck_provider_configs_pricing_terms",
        ),
        CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unhealthy')",
            name="ck_provider_configs_health_status",
        ),
        Index("ix_provider_configs_status_owner", "lifecycle_state", "owner_id"),
        Index(
            "uq_provider_configs_one_active_per_owner",
            "owner_id",
            unique=True,
            sqlite_where=text("lifecycle_state = 'active'"),
            postgresql_where=text("lifecycle_state = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    provider_type: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    auth_method: Mapped[str] = mapped_column(Text, nullable=False, default="none")
    secret_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("secrets.id", ondelete="SET NULL")
    )
    capabilities: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)
    context_window_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    timeout_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    price_input_per_million: Mapped[float | None] = mapped_column(Float)
    price_output_per_million: Mapped[float | None] = mapped_column(Float)
    pricing_model: Mapped[str] = mapped_column(
        Text, nullable=False, default="token", server_default="token"
    )
    fixed_cost_usd: Mapped[float | None] = mapped_column(Float)
    included_input_tokens: Mapped[int | None] = mapped_column(Integer)
    included_output_tokens: Mapped[int | None] = mapped_column(Integer)
    price_currency: Mapped[str] = mapped_column(Text, nullable=False, default="USD")
    price_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    price_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False, default="registered")
    fallback_order: Mapped[int | None] = mapped_column(Integer)
    config_hash: Mapped[str] = mapped_column(Text, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    validation_status: Mapped[str] = mapped_column(Text, nullable=False, default="unvalidated")
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    validation_result: Mapped[Any | None] = mapped_column(_JSON)
    health_status: Mapped[str] = mapped_column(Text, nullable=False, default="unknown")
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProviderConfigHistory(Base):
    """Append-only safe metadata snapshot for a provider configuration change."""

    __tablename__ = "provider_config_history"
    __table_args__ = (
        UniqueConstraint(
            "provider_config_id", "config_version", name="uq_provider_config_history_version"
        ),
        CheckConstraint("config_version > 0", name="ck_provider_config_history_version"),
        Index("ix_provider_config_history_config_created", "provider_config_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    provider_config_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("provider_configs.id", ondelete="RESTRICT"), nullable=False
    )
    safe_metadata: Mapped[Any] = mapped_column(_JSON, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("approvals.id"))
    config_hash: Mapped[str] = mapped_column(Text, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class IntegrationConfig(Base):
    """Integration metadata and permissions; credential material is secret-referenced."""

    __tablename__ = "integration_configs"
    __table_args__ = (
        UniqueConstraint("name", name="uq_integration_configs_name"),
        CheckConstraint(
            "integration_type IN ('api', 'mcp', 'cloud', 'browser', 'storage', 'messaging', 'other')",
            name="ck_integration_configs_type",
        ),
        CheckConstraint(
            "auth_method IN ('none', 'secret_ref')",
            name="ck_integration_configs_auth_method",
        ),
        CheckConstraint(
            "lifecycle_state IN ('inactive', 'active', 'disabled', 'revoked')",
            name="ck_integration_configs_lifecycle_state",
        ),
        CheckConstraint(
            "validation_status IN ('unvalidated', 'valid', 'invalid', 'error')",
            name="ck_integration_configs_validation_status",
        ),
        CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unhealthy')",
            name="ck_integration_configs_health_status",
        ),
        CheckConstraint("timeout_seconds > 0", name="ck_integration_configs_timeout"),
        CheckConstraint("max_concurrency > 0", name="ck_integration_configs_concurrency"),
        CheckConstraint(
            "max_request_bytes IS NULL OR max_request_bytes > 0",
            name="ck_integration_configs_request_bytes",
        ),
        CheckConstraint(
            "max_response_bytes IS NULL OR max_response_bytes > 0",
            name="ck_integration_configs_response_bytes",
        ),
        CheckConstraint(
            "fallback_order IS NULL OR fallback_order >= 0",
            name="ck_integration_configs_fallback_order",
        ),
        CheckConstraint("config_version > 0", name="ck_integration_configs_version"),
        Index("ix_integration_configs_status_owner", "lifecycle_state", "owner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    integration_type: Mapped[str] = mapped_column(Text, nullable=False)
    namespace: Mapped[str | None] = mapped_column(Text)
    allowed_tools: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)
    max_request_bytes: Mapped[int | None] = mapped_column(Integer)
    max_response_bytes: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str | None] = mapped_column(Text)
    provider_config_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("provider_configs.id", ondelete="SET NULL")
    )
    base_url: Mapped[str | None] = mapped_column(Text)
    auth_method: Mapped[str] = mapped_column(Text, nullable=False, default="none")
    secret_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("secrets.id", ondelete="SET NULL")
    )
    capabilities: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)
    selected_operations: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)
    permissions: Mapped[Any] = mapped_column(_JSON, nullable=False, default=list)
    limits: Mapped[Any] = mapped_column(_JSON, nullable=False, default=dict)
    approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False, default="inactive")
    approved_hash: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fallback_order: Mapped[int | None] = mapped_column(Integer)
    config_hash: Mapped[str] = mapped_column(Text, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    validation_status: Mapped[str] = mapped_column(Text, nullable=False, default="unvalidated")
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    validation_result: Mapped[Any | None] = mapped_column(_JSON)
    health_status: Mapped[str] = mapped_column(Text, nullable=False, default="unknown")
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IntegrationUsageWindow(Base):
    """Durable per-integration request budget counter for atomic reservations."""

    __tablename__ = "integration_usage_windows"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "window_start", name="uq_integration_usage_window_start"
        ),
        CheckConstraint("used_requests >= 0", name="ck_integration_usage_used_nonnegative"),
        CheckConstraint("request_limit > 0", name="ck_integration_usage_limit_positive"),
        CheckConstraint("used_requests <= request_limit", name="ck_integration_usage_within_limit"),
        Index("ix_integration_usage_window_lookup", "integration_id", "window_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    integration_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("integration_configs.id", ondelete="CASCADE"), nullable=False
    )
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    request_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


async def reserve_integration_usage(
    session: AsyncSession,
    *,
    integration_id: uuid.UUID,
    owner_id: uuid.UUID,
    expected_config_hash: str,
    max_requests: int,
    window_seconds: int,
    now: datetime | None = None,
) -> bool:
    """Conditionally reserve one request inside the caller's transaction.

    The no-op UPDATE acquires a row lock on the integration configuration in
    Postgres and a write reservation in SQLite. A disable/revoke UPDATE to that
    same row therefore serializes with new reservations. A reservation committed
    before disable may finish in flight; reservations starting after disable
    commits are rejected. The caller must hold and commit/rollback the transaction.
    """
    if not session.in_transaction():
        raise RuntimeError("usage reservation requires an active transaction")
    if max_requests <= 0 or window_seconds <= 0 or not expected_config_hash:
        raise ValueError("usage reservation bounds or config hash are invalid")
    integration_uuid = integration_id
    owner_uuid = owner_id
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("usage reservation time must be timezone-aware")
    window_epoch = int(current_time.timestamp()) // window_seconds * window_seconds
    window_start = datetime.fromtimestamp(window_epoch, tz=UTC)

    lock_result = await session.execute(
        update(IntegrationConfig)
        .where(
            IntegrationConfig.id == integration_uuid,
            IntegrationConfig.owner_id == owner_uuid,
            IntegrationConfig.lifecycle_state == "active",
            IntegrationConfig.approved_hash == expected_config_hash,
            IntegrationConfig.config_hash == expected_config_hash,
        )
        .values(approved_hash=IntegrationConfig.approved_hash)
        .returning(IntegrationConfig.id)
    )
    if lock_result.scalar_one_or_none() is None:
        return False

    table = IntegrationUsageWindow
    insert_values = {
        "id": uuid.uuid4(),
        "integration_id": integration_uuid,
        "window_start": window_start,
        "used_requests": 1,
        "request_limit": max_requests,
        "updated_at": current_time,
    }
    dialect_name = session.get_bind().dialect.name
    from sqlalchemy.sql.dml import Insert

    insert_statement: Insert
    if dialect_name == "sqlite":
        insert_statement = sqlite_insert(table).values(**insert_values)
    elif dialect_name == "postgresql":
        insert_statement = postgresql_insert(table).values(**insert_values)
    else:
        raise RuntimeError("usage reservation is supported only on SQLite and Postgres")

    existing_limit = table.request_limit
    incoming_limit = insert_statement.excluded.request_limit
    statement = insert_statement.on_conflict_do_update(
        index_elements=[table.integration_id, table.window_start],
        set_={
            "used_requests": table.used_requests + 1,
            "request_limit": case(
                (existing_limit <= incoming_limit, existing_limit), else_=incoming_limit
            ),
            "updated_at": current_time,
        },
        where=and_(
            table.used_requests < existing_limit,
            table.used_requests < incoming_limit,
        ),
    ).returning(table.id)
    reservation_result = await session.execute(statement)
    return reservation_result.scalar_one_or_none() is not None


class IntegrationConfigHistory(Base):
    """Append-only safe metadata snapshot for an integration configuration change."""

    __tablename__ = "integration_config_history"
    __table_args__ = (
        UniqueConstraint(
            "integration_config_id", "config_version", name="uq_integration_config_history_version"
        ),
        CheckConstraint("config_version > 0", name="ck_integration_config_history_version"),
        Index(
            "ix_integration_config_history_config_created", "integration_config_id", "created_at"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    integration_config_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("integration_configs.id", ondelete="RESTRICT"), nullable=False
    )
    safe_metadata: Mapped[Any] = mapped_column(_JSON, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    approval_id: Mapped[str | None] = mapped_column(Text, ForeignKey("approvals.id"))
    config_hash: Mapped[str] = mapped_column(Text, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
