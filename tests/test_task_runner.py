"""TaskRunner: async task execution, progress, artifacts, failures, cancellation.

Everything runs on the in-memory SQLite fixture with ``llm_mode="fake"`` and a
mocked Telegram transport — no real inference, no network, no production state.
"""

from __future__ import annotations

import asyncio
import hashlib
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import select

from apps.task_runner import (
    ERROR_REPLY,
    PROGRESS_CANCELLED,
    PROGRESS_DELIVERING,
    PROGRESS_STARTED,
    Artifact,
    TaskRunner,
)
from core.config import Settings
from core.db.models import Message, Outbox
from core.models.llm_router import LLMClient, LLMResult
from tests.conftest import OWNER_ID, bootstrap_owner


class FailingLLM(LLMClient):
    """Deterministic model stub that raises a generic defect (no inference)."""

    async def complete(
        self,
        alias: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 800,
        mode_override: str | None = None,
    ) -> LLMResult:
        raise RuntimeError("model exploded")


class BlockingLLM(LLMClient):
    """Model stub that blocks until cancelled (for cancellation tests)."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(
        self,
        alias: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 800,
        mode_override: str | None = None,
    ) -> LLMResult:
        self.started.set()
        await self.release.wait()
        return LLMResult(
            text="never", model="blocking", input_tokens=0, output_tokens=0, latency_ms=0
        )


def _sent_texts(mock: Any) -> list[str]:
    return [str(item.get("text", "")) for item in mock.sent]


async def _outbox_rows(deps: Any) -> list[Outbox]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
    return list(rows)


async def test_task_executes_through_chat_pipeline_with_fake_llm(fake_deps, mock) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    runner = TaskRunner(deps)
    assert runner.list_tasks() == []

    # chat_id omitted -> defaults to the configured owner Telegram id.
    result = await runner.run("Prepare the weekly status summary")

    assert result.status == "completed"
    assert result.error is None
    assert result.task_id.startswith("tsk_")
    assert result.result is not None
    assert "[fake]" in result.result
    assert "Prepare the weekly status summary" in result.result

    record = runner.get_task(result.task_id)
    assert record is not None
    assert record.status == "completed"
    assert record.chat_id == OWNER_ID
    assert record.started_at is not None
    assert record.finished_at is not None
    assert record.progress == [PROGRESS_STARTED, PROGRESS_DELIVERING]
    assert runner.list_tasks() == [record]

    async with deps.session_factory() as session:
        messages = (await session.execute(select(Message).order_by(Message.id))).scalars().all()
    assert [m.direction for m in messages] == ["in", "out"]
    assert messages[0].text == "Prepare the weekly status summary"
    assert messages[1].text == result.result

    rows = await _outbox_rows(deps)
    assert [row.status for row in rows] == ["sent", "sent", "sent"]
    assert all(row.channel == "telegram" and row.chat_id == OWNER_ID for row in rows)
    assert _sent_texts(mock)[-1] == result.result


async def test_progress_updates_reach_callback_and_outbox(fake_deps, mock) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    runner = TaskRunner(deps)
    seen: list[str] = []
    statuses: list[str] = []
    task_id = ""

    async def on_progress(text: str) -> None:
        seen.append(text)
        record = runner.get_task(task_id)
        assert record is not None
        statuses.append(record.status)

    task_id = await runner.submit(
        "Prepare the monthly report", chat_id=OWNER_ID, progress_callback=on_progress
    )
    record = await runner.wait(task_id)

    assert record is not None
    assert record.status == "completed"
    assert seen == [PROGRESS_STARTED, PROGRESS_DELIVERING]
    assert statuses == ["running", "running"]

    rows = await _outbox_rows(deps)
    texts = [str((row.payload or {}).get("text", "")) for row in rows]
    assert texts[:2] == [PROGRESS_STARTED, PROGRESS_DELIVERING]
    assert len(texts) == 3
    assert all(row.status == "sent" for row in rows)
    sent = _sent_texts(mock)
    assert sent[:2] == [PROGRESS_STARTED, PROGRESS_DELIVERING]
    assert sent[2] == record.result


async def test_artifacts_delivered_as_documents_and_messages(
    fake_deps, mock, tmp_path: Path
) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    report_path = tmp_path / "report.txt"
    report_path.write_text("weekly numbers", encoding="utf-8")
    artifacts = [
        Artifact.from_path(report_path),
        Artifact.from_content("summary.txt", "line one\nline two"),
    ]
    runner = TaskRunner(deps)

    result = await runner.run("Compile the report", chat_id=OWNER_ID, artifacts=artifacts)

    assert result.status == "completed"
    assert len(result.artifacts) == 2
    assert len(mock.sent_documents) == 1
    body = mock.sent_documents[0]["body"]
    assert b'name="document"; filename="report.txt"' in body
    assert b"weekly numbers" in body
    sent = _sent_texts(mock)
    assert all(str(report_path) not in text for text in sent)
    content_message = next(text for text in sent if "summary.txt" in text)
    assert "line one\nline two" in content_message
    assert result.result is not None
    assert sent[-1] == result.result
    assert sent.index(content_message) < sent.index(result.result)

    rows = await _outbox_rows(deps)
    assert all(row.status == "sent" for row in rows)
    assert len(rows) == 5  # 2 progress + 2 artifacts + final text summary
    document = rows[2].payload
    assert document == {
        "type": "document",
        "path": str(report_path.resolve()),
        "caption": "report.txt",
    }
    assert rows[4].payload["text"] == result.result


async def test_directory_artifact_is_zipped_with_deterministic_temp_name(
    fake_deps, mock, tmp_path: Path
) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    directory = tmp_path / "portfolio"
    (directory / "assets").mkdir(parents=True)
    (directory / "index.html").write_text("<h1>Portfolio</h1>", encoding="utf-8")
    (directory / "assets" / "site.css").write_text("body { color: navy; }", encoding="utf-8")
    source = directory.resolve()
    runner = TaskRunner(deps)

    result = await runner.run(
        "Build the portfolio",
        chat_id=OWNER_ID,
        artifacts=[Artifact.from_path(directory, caption="Website archive")],
    )

    assert result.status == "completed"
    rows = await _outbox_rows(deps)
    documents = [row.payload for row in rows if row.payload.get("type") == "document"]
    assert len(documents) == 1
    archive = Path(documents[0]["path"])
    digest = hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:16]
    assert archive.is_absolute()
    assert archive.name == f"sahayak-portfolio-{digest}.zip"
    assert documents[0]["caption"] == "Website archive"
    with zipfile.ZipFile(archive) as zipped:
        filenames = {name for name in zipped.namelist() if not name.endswith("/")}
        assert filenames == {"index.html", "assets/site.css"}
        assert zipped.read("index.html") == b"<h1>Portfolio</h1>"
    await asyncio.to_thread(archive.unlink)
    assert len(mock.sent_documents) == 1
    assert result.result is not None
    assert _sent_texts(mock)[-1] == result.result


async def test_missing_artifact_fails_task_honestly(fake_deps, mock, tmp_path: Path) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    missing = tmp_path / "does-not-exist.txt"
    runner = TaskRunner(deps)

    result = await runner.run(
        "Attach the missing report",
        chat_id=OWNER_ID,
        artifacts=[Artifact.from_path(missing)],
    )

    assert result.status == "failed"
    assert result.result is None
    assert result.error is not None and "does-not-exist.txt" in result.error
    sent = _sent_texts(mock)
    assert sent[-1] == ERROR_REPLY
    assert PROGRESS_STARTED in sent
    rows = await _outbox_rows(deps)
    assert all(row.status == "sent" for row in rows)


async def test_failure_sends_honest_error_and_marks_task_failed(fake_deps, mock) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    deps.llm = FailingLLM(deps.settings)
    runner = TaskRunner(deps)

    result = await runner.run("Write a long analysis", chat_id=OWNER_ID)

    assert result.status == "failed"
    assert result.result is None
    assert result.error is not None and "model exploded" in result.error
    assert result.progress == [PROGRESS_STARTED]
    record = runner.get_task(result.task_id)
    assert record is not None and record.status == "failed"

    sent = _sent_texts(mock)
    assert sent[-1] == ERROR_REPLY
    assert PROGRESS_STARTED in sent
    rows = await _outbox_rows(deps)
    texts = [str((row.payload or {}).get("text", "")) for row in rows]
    assert texts == [PROGRESS_STARTED, ERROR_REPLY]
    assert all(row.status == "sent" for row in rows)


async def test_cancel_running_task_marks_cancelled_and_notifies(fake_deps, mock) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    llm = BlockingLLM(deps.settings)
    deps.llm = llm
    seen: list[str] = []
    runner = TaskRunner(deps)

    task_id = await runner.submit(
        "Produce the quarterly analysis",
        chat_id=OWNER_ID,
        progress_callback=seen.append,
    )
    await asyncio.wait_for(llm.started.wait(), timeout=5.0)
    record = runner.get_task(task_id)
    assert record is not None
    assert record.status == "running"

    assert await runner.cancel(task_id) is True
    finished = await runner.wait(task_id)
    assert finished is not None
    assert finished.status == "cancelled"
    assert finished.result is None
    assert finished.finished_at is not None
    assert seen == [PROGRESS_STARTED]
    assert await runner.cancel(task_id) is False
    assert await runner.cancel("tsk_unknown") is False

    sent = _sent_texts(mock)
    assert PROGRESS_STARTED in sent
    assert sent[-1] == PROGRESS_CANCELLED


async def test_cancel_pending_task_never_executes(fake_deps, mock) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    runner = TaskRunner(deps)

    task_id = await runner.submit("Prepare something", chat_id=OWNER_ID)
    # submit does not yield to the event loop, so the task is still queued.
    pending = runner.get_task(task_id)
    assert pending is not None
    assert pending.status == "pending"

    assert await runner.cancel(task_id) is True
    record = await runner.wait(task_id)
    assert record is not None
    assert record.status == "cancelled"
    assert record.started_at is None
    assert record.result is None
    assert _sent_texts(mock) == [PROGRESS_CANCELLED]
    async with deps.session_factory() as session:
        assert (await session.execute(select(Message))).scalars().all() == []
