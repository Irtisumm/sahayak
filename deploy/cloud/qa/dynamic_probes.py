"""Dynamic probes executed in isolated, network-blocked Python subprocesses.

The harness writes each probe and any synthetic fixture (fake runner, dummy
token file, ledger placeholder) into the caller's empty work directory. Probes
import application code from --release-root read-only, use only temporary
SQLite databases under --work-dir, and install a Python audit hook that blocks
socket DNS/connect events so real Telegram/provider/R2 traffic is impossible.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qa_common import (
    Redactor,
    run_command,
    safe_subprocess_env,
    sha256_file,
    write_json_atomic,
)

PROBE_MARKER = "QA_PROBE_JSON:"

NETWORK_GUARD = r"""
import socket as _qa_socket  # noqa: F401
import sys as _qa_sys

_qa_network_attempts = []


def _qa_audit(event, args):
    if event in ("socket.getaddrinfo", "socket.connect", "socket.connect_ex"):
        _qa_network_attempts.append({"event": event})
        raise RuntimeError(f"network access blocked by QA harness: {event}")


def _qa_install_network_guard():
    _qa_sys.addaudithook(_qa_audit)
"""

PROBE_BOOTSTRAP = r"""
import json
import os
import sys
import asyncio
from pathlib import Path

RELEASE_ROOT = Path(sys.argv[1]).resolve()
WORK_DIR = Path(sys.argv[2]).resolve()
OUT_PATH = Path(sys.argv[3]).resolve()
RELEASE_ROOT_STR = str(RELEASE_ROOT)


def finish(payload):
    payload.setdefault("network_attempts", list(globals().get("_qa_network_attempts", [])))
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("QA_PROBE_DONE")


def fail(exc):
    import traceback

    finish(
        {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "trace": traceback.format_exc(limit=3),
        }
    )
"""

TOPOLOGY_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    run_cwd = WORK_DIR / "topology" / "run_cwd"
    run_cwd.mkdir(parents=True, exist_ok=True)
    os.chdir(run_cwd)
    _qa_install_network_guard()

    from core.config import Settings

    default_settings = Settings(_env_file=None)
    default_polling = default_settings.telegram_mode == "polling"

    # Hostile overrides must not switch the accepted LITE runtime away from
    # SQLite + InlineQueue when it constructs its own settings.
    os.environ["DATABASE_URL"] = "postgresql+asyncpg://hostile:hostile@postgres:5432/sahayak"
    os.environ["REDIS_URL"] = "redis://redis:6379/0"
    os.environ["QUEUE_BACKEND"] = "arq"
    from apps import run_lite
    from core.queue import InlineQueue, build_queue

    lite = run_lite.lite_settings()
    queue = build_queue(lite)
    sqlite_ok = lite.database_url.startswith("sqlite+aiosqlite:///") and ":memory:" not in lite.database_url
    db_under_cwd = Path(lite.database_url.split("///", 1)[-1]).resolve().is_relative_to(run_cwd.resolve())
    finish(
        {
            "ok": bool(
                default_polling
                and lite.queue_backend == "inline"
                and isinstance(queue, InlineQueue)
                and sqlite_ok
                and db_under_cwd
                and lite.telegram_mode == "polling"
            ),
            "default_telegram_mode": default_settings.telegram_mode,
            "database_url_scheme": lite.database_url.split("://", 1)[0],
            "database_url_path_under_workdir": db_under_cwd,
            "queue_backend": lite.queue_backend,
            "queue_class": type(queue).__name__,
            "telegram_mode": lite.telegram_mode,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

PERSISTENCE_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    work = WORK_DIR / "persist"
    run_cwd = work / "run_cwd"
    run_cwd.mkdir(parents=True, exist_ok=True)
    os.chdir(run_cwd)

    from apps import run_lite
    from apps.agent_tasks import AgentTaskConfig
    from core.config import Settings
    from core.db.base import Base
    from core.db.models import Schedule
    from core.db.session import build_session_factory, create_all

    lite = run_lite.lite_settings()
    db_default = lite.database_url.split("///", 1)[-1]
    db_default_under_data = db_default.replace("\\", "/").endswith("data/sahayak.db")

    settings_default = Settings(_env_file=None)
    budget_default = settings_default.llm_budget_state_path
    budget_default_ok = budget_default.replace("\\", "/").endswith("var/llm_budget_state.json")

    config = AgentTaskConfig.from_env()
    results_dir = config.results_dir
    results_default_ok = str(results_dir).replace("\\", "/").endswith("data/agent-tasks")

    tables = set(Base.metadata.tables)
    required_tables = {
        "outbox",
        "memory_facts",
        "memory_episodes",
        "memory_chunks",
        "memory_embeddings",
        "procedural_skills",
        "schedules",
        "settings",
    }
    missing_tables = sorted(required_tables - tables)

    skills_repo_exists = (RELEASE_ROOT / "skills_repo").is_dir()

    async def roundtrip():
        _qa_install_network_guard()
        db_path = work / "persist_probe.db"
        if db_path.exists():
            db_path.unlink()
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        factory = build_session_factory(url)
        await create_all(factory)
        async with factory() as session:
            session.add(
                Schedule(
                    id="qa-persist-schedule",
                    goal="qa durability probe",
                    cron="* * * * *",
                    enabled=True,
                )
            )
            await session.commit()
        bind = factory.kw["bind"]
        await bind.dispose()

        factory2 = build_session_factory(url)
        async with factory2() as session:
            row = await session.get(Schedule, "qa-persist-schedule")
            found = row is not None and row.goal == "qa durability probe"
        await factory2.kw["bind"].dispose()
        import sqlite3

        conn = sqlite3.connect(db_path)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        table_count = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        conn.close()
        return {
            "found_after_reopen": bool(found),
            "integrity": str(integrity),
            "table_count": int(table_count),
            "db_path": str(db_path),
        }

    rt = asyncio.run(roundtrip())
    finish(
        {
            "ok": bool(
                db_default_under_data
                and budget_default_ok
                and results_default_ok
                and not missing_tables
                and skills_repo_exists
                and rt["found_after_reopen"]
                and rt["integrity"] == "ok"
            ),
            "database_default_path": db_default,
            "budget_default_path": budget_default,
            "artifacts_default_dir": str(results_dir),
            "skills_repo_exists": skills_repo_exists,
            "missing_tables": missing_tables,
            "roundtrip": rt,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

OUTBOX_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    work = WORK_DIR / "outbox"
    work.mkdir(parents=True, exist_ok=True)
    os.chdir(work)

    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from sqlalchemy import select

    from core.db.models import Conversation, Message, Outbox, User
    from core.db.session import build_session_factory, create_all
    from core.gateway.outbox import dispatch_outbox

    class FakeTelegram:
        def __init__(self):
            self.sent = []
            self._gate = None

        async def send(self, chat_id, reply):
            await asyncio.sleep(0.05)
            self.sent.append({"chat_id": chat_id, "text": reply.text})
            return str(900 + len(self.sent))

        async def send_document(self, chat_id, path, *, caption=None):
            await asyncio.sleep(0.02)
            self.sent.append({"chat_id": chat_id, "document": str(path), "caption": caption})
            return str(950 + len(self.sent))

        async def aclose(self):
            return None

    async def scenario():
        db_path = work / "outbox.db"
        if db_path.exists():
            db_path.unlink()
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        factory = build_session_factory(url)
        await create_all(factory)
        adapter = FakeTelegram()
        deps = SimpleNamespace(
            session_factory=factory,
            adapters={"telegram": adapter},
            queue=SimpleNamespace(enqueue=lambda *a, **k: None),
        )

        async with factory() as session:
            user = User(display_name="qa", role="owner")
            session.add(user)
            await session.flush()
            conversation = Conversation(channel="telegram", chat_id="qa-chat", user_id=user.id)
            session.add(conversation)
            await session.flush()
            message = Message(
                conversation_id=conversation.id,
                direction="out",
                role="assistant",
                text="claim probe",
            )
            session.add(message)
            await session.flush()
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id="qa-chat",
                    payload={"text": "claim probe", "_message_id": message.id},
                    dedupe_key="qa-claim",
                    status="pending",
                )
            )
            await session.commit()
            message_id = message.id

        results = await asyncio.gather(dispatch_outbox(deps), dispatch_outbox(deps))
        total_sent = sum(results)
        first_adapter_sends = len(adapter.sent)
        async with factory() as session:
            rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
            first_status = rows[0].status
            message = await session.get(Message, message_id)
            stored_mid = message.channel_message_id if message else None

        # Expired "sending" lease must be recovered and sent exactly once.
        async with factory() as session:
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id="qa-chat",
                    payload={"text": "recovered lease"},
                    dedupe_key="qa-recover",
                    status="sending",
                    locked_until=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=5),
                )
            )
            await session.commit()
        try:
            recovered = await dispatch_outbox(deps)
        except Exception as exc:
            recovered = f"error:{type(exc).__name__}: {exc}"
        async with factory() as session:
            recovered_row = await session.scalar(
                select(Outbox).where(Outbox.dedupe_key == "qa-recover")
            )
            recovered_status = recovered_row.status if recovered_row else None

        await factory.kw["bind"].dispose()
        return {
            "total_sent_under_concurrency": int(total_sent),
            "first_adapter_send_count": first_adapter_sends,
            "adapter_send_count_total": len(adapter.sent),
            "first_status": first_status,
            "stored_message_id": stored_mid,
            "recovered_sent": recovered,
            "recovered_status": recovered_status,
        }

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _qa_install_network_guard()
    try:
        data = loop.run_until_complete(scenario())
    finally:
        loop.close()
    finish(
        {
            "ok": bool(
                data["total_sent_under_concurrency"] == 1
                and data["first_adapter_send_count"] == 1
                and data["first_status"] == "sent"
                and data["stored_message_id"]
                and data["recovered_sent"] == 1
                and data["recovered_status"] == "sent"
            ),
            **data,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

BUDGET_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    from pathlib import Path as _P
    import core.api_budget as api_budget
    from core.api_budget import BudgetExceeded, Price, RequestBudget

    _qa_install_network_guard()
    work = WORK_DIR / "budget"
    work.mkdir(parents=True, exist_ok=True)
    prices = {"qwen3.7-flash": Price(0.03, 0.13)}

    def make_budget(state, *, requests=1, output=1000, window=86400.0, expected_auth_id=None):
        return RequestBudget(
            max_requests=requests,
            max_input_tokens=100_000,
            max_output_tokens=output,
            max_cost_usd=0.10,
            deadline_seconds=window,
            rolling_window_seconds=window,
            prices=dict(prices),
            state_path=state,
            expected_auth_id=expected_auth_id,
        )

    clock = [1_700_000_000.0]
    api_budget.time.time = lambda: clock[0]

    # 1) Daily ledger retained across a fresh instance; caps cannot be renewed
    #    by constructing a new budget with different terms.
    state1 = work / "daily_budget.json"
    budget1 = make_budget(state1)
    budget1.verify_ledger()
    reservation = budget1.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=50)
    budget1.reconcile_output(
        "qwen3.7-flash",
        reserved_output=reservation.output_tokens,
        actual_output=25,
        reservation_id=reservation.reservation_id,
    )
    auth_id = budget1.auth_id
    marker_exists = state1.with_suffix(".auth.json").is_file()
    ledger_exists = state1.is_file()

    fresh1 = make_budget(state1, expected_auth_id=auth_id)
    fresh1.verify_ledger()
    retained_used = fresh1.used_requests
    fresh_blocked = False
    try:
        fresh1.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    except BudgetExceeded:
        fresh_blocked = True

    renewed_blocked = False
    try:
        make_budget(state1, requests=5, expected_auth_id=auth_id)
    except BudgetExceeded:
        renewed_blocked = True

    # 2) Capacity returns only as the rolling 60s events age out, not on a
    #    fixed daily reset or process restart.
    state2 = work / "rolling_window.json"
    budget2 = make_budget(state2, requests=1, window=60.0)
    budget2.verify_ledger()
    budget2.reserve("qwen3.7-flash", est_input_tokens=5, max_output_tokens=10)
    fresh2 = make_budget(state2, requests=1, window=60.0, expected_auth_id=budget2.auth_id)
    fresh2.verify_ledger()
    blocked_within_window = False
    try:
        fresh2.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    except BudgetExceeded:
        blocked_within_window = True
    clock[0] += 61.0
    fresh2.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    reopened_request_count = fresh2.used_requests

    finish(
        {
            "ok": bool(
                marker_exists
                and ledger_exists
                and retained_used == 1
                and fresh_blocked
                and renewed_blocked
                and blocked_within_window
                and reopened_request_count == 1
            ),
            "marker_exists": marker_exists,
            "ledger_exists": ledger_exists,
            "retained_used_requests": retained_used,
            "retained_blocks_second_request": fresh_blocked,
            "cap_renewal_rejected": renewed_blocked,
            "blocked_within_window": blocked_within_window,
            "requests_after_window_roll": reopened_request_count,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

E2E_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    work = WORK_DIR / "e2e"
    run_cwd = work / "run_cwd"
    run_cwd.mkdir(parents=True, exist_ok=True)
    os.chdir(run_cwd)

    os.environ.pop("SAHAYAK_BRIDGE_TOKEN", None)

    import hashlib
    import httpx
    from apps import agent_tasks
    from apps.integration_demo import LifecycleHarness
    from apps.worker import handlers
    from core.channels.telegram import TelegramAdapter

    text_requests = []
    document_requests = []
    counter = [1000]

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rstrip("/").split("/")[-1]
        if method == "sendMessage":
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            text_requests.append(body)
            counter[0] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": counter[0]}})
        if method == "sendDocument":
            document_requests.append(
                {
                    "content_type": request.headers.get("content-type", ""),
                    "body": request.content,
                }
            )
            counter[0] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": counter[0]}})
        if method == "getMe":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "QA"}},
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    transport = httpx.MockTransport(handler)

    async def run():
        _qa_install_network_guard()
        db_path = work / "lifecycle.db"
        if db_path.exists():
            db_path.unlink()
        harness = LifecycleHarness(db_path)
        await harness.start()
        # Replace the demo adapter transport with our capturing fake transport.
        harness.deps.adapters["telegram"] = TelegramAdapter(
            "synthetic-token-not-real",
            "https://telegram.invalid",
            transport=transport,
            webhook_secret="synthetic-secret",
        )
        try:
            normal_before = len(text_requests)
            await harness.send("What is 6*7?")
            normal_texts = [
                str((item or {}).get("text", "")) for item in text_requests[normal_before:]
            ]
            normal_reply = normal_texts[-1] if normal_texts else ""

            task_text = "আমার জন্য একটি পোর্টফোলিও ওয়েবসাইট বানাও"
            await harness.send(task_text)
            for _ in range(100):
                pending = tuple(agent_tasks._BACKGROUND_TASKS)
                if not pending:
                    break
                await asyncio.gather(*pending, return_exceptions=True)
            await harness.drain()
            await asyncio.sleep(0.05)
            await harness.drain()

            results_dir = Path(os.environ["SAHAYAK_TASK_RESULTS_DIR"])
            manifests = list(results_dir.glob("*/manifest.json"))
            manifest_data = None
            artifact_sha_ok = False
            artifact_path = None
            if manifests:
                manifest_path = manifests[0]
                manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest_data.get("artifacts"):
                    artifact_path = Path(manifest_data["artifacts"][0]["path"])
                    if artifact_path.is_file():
                        digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
                        artifact_sha_ok = digest == manifest_data["artifacts"][0]["sha256"]

            from sqlalchemy import select
            from core.db.models import Outbox

            async with harness.deps.session_factory() as session:
                rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
                statuses = [row.status for row in rows]
                payloads = [dict(row.payload or {}) for row in rows]

            texts = [str((item or {}).get("text", "")) for item in text_requests]
            ack_present = any(handlers.TASK_ACK in text for text in texts)
            summary_present = any("Synthetic task completed." in text for text in texts)
            doc_bytes = b"".join(item["body"] for item in document_requests)
            artifact_in_doc = bool(
                artifact_path
                and artifact_path.is_file()
                and artifact_path.read_bytes() in doc_bytes
            )
            normal_ok = "42" in normal_reply
            return {
                "db_path": str(db_path),
                "db_under_workdir": db_path.resolve().is_relative_to(work.resolve()),
                "normal_reply_present": bool(normal_reply),
                "normal_reply_has_42": normal_ok,
                "text_requests": len(text_requests),
                "document_requests": len(document_requests),
                "ack_present": ack_present,
                "summary_present": summary_present,
                "artifact_present": bool(manifest_data and artifact_path),
                "artifact_sha_ok": artifact_sha_ok,
                "artifact_delivered_via_fake_transport": artifact_in_doc,
                "outbox_statuses": statuses,
                "outbox_payloads_count": len(payloads),
                "background_tasks_remaining": len(agent_tasks._BACKGROUND_TASKS),
                "fake_llm_mode": harness.deps.settings.llm_mode,
                "bridge_token_env_absent": not bool(os.environ.get("SAHAYAK_BRIDGE_TOKEN")),
            }
        finally:
            await harness.close()

    data = asyncio.run(run())
    finish(
        {
            "ok": bool(
                data["db_under_workdir"]
                and data["normal_reply_has_42"]
                and data["ack_present"]
                and data["summary_present"]
                and data["artifact_present"]
                and data["artifact_sha_ok"]
                and data["artifact_delivered_via_fake_transport"]
                and len(data["outbox_statuses"]) >= 3
                and all(status == "sent" for status in data["outbox_statuses"])
                and data["fake_llm_mode"] == "fake"
                and data["bridge_token_env_absent"]
            ),
            **data,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

R2_PROBE_TEMPLATE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    modules = __MODULES__
    files = __FILES__
    work_r2 = WORK_DIR / "r2"
    work_r2.mkdir(parents=True, exist_ok=True)
    os.chdir(work_r2)
    os.environ.pop("R2_ENABLED", None)
    os.environ.pop("R2_ACCESS_KEY_ID", None)
    os.environ.pop("R2_SECRET_ACCESS_KEY", None)

    from core.config import Settings

    settings = Settings(_env_file=None)
    r2_attrs = {}
    for name in dir(settings):
        if "r2" in name.lower() and not name.startswith("_"):
            try:
                value = getattr(settings, name)
            except Exception:
                continue
            if isinstance(value, (bool, str, int, float, type(None))):
                r2_attrs[name] = value
    any_enabled_true = any(
        key.lower().endswith("enabled") and value is True for key, value in r2_attrs.items()
    )

    _qa_install_network_guard()
    imported = []
    import_errors = []
    for module_name in modules:
        try:
            __import__(module_name)
            imported.append(module_name)
        except Exception as exc:
            import_errors.append(f"{module_name}: {type(exc).__name__}: {exc}")
    if not modules and files:
        pass
    if files:
        import hashlib as _hashlib
        import importlib.util as _ilu

        for rel in files:
            path = (RELEASE_ROOT / rel).resolve()
            if not path.is_file():
                import_errors.append(f"{rel}: missing file")
                continue
            if path.stem == "__init__":
                continue
            mod_name = "qa_r2_file_" + _hashlib.sha1(str(path).encode()).hexdigest()[:12]
            try:
                spec = _ilu.spec_from_file_location(mod_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError("no import spec")
                module = _ilu.module_from_spec(spec)
                _qa_sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                imported.append(rel)
            except Exception as exc:
                import_errors.append(f"{rel}: {type(exc).__name__}: {exc}")

    finish(
        {
            "ok": bool(not any_enabled_true and not import_errors),
            "r2_settings": r2_attrs,
            "any_r2_enabled_true": any_enabled_true,
            "imported": imported,
            "import_errors": import_errors,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

OPTIONAL_DISABLED_PROBE_TEMPLATE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    modules = __MODULES__
    files = __FILES__
    token = __TOKEN__
    prefix = __PREFIX__
    work_opt = WORK_DIR / "optional_disabled"
    work_opt.mkdir(parents=True, exist_ok=True)
    os.chdir(work_opt)
    for key in list(os.environ):
        if key.upper().startswith(prefix):
            os.environ.pop(key, None)

    from core.config import Settings

    settings = Settings(_env_file=None)
    attrs = {}
    for name in dir(settings):
        if token in name.lower() and not name.startswith("_"):
            try:
                value = getattr(settings, name)
            except Exception:
                continue
            if isinstance(value, (bool, str, int, float, type(None))):
                attrs[name] = value
    any_enabled_true = any(
        key.lower().endswith("enabled") and value is True for key, value in attrs.items()
    )

    _qa_install_network_guard()
    imported = []
    import_errors = []
    for module_name in modules:
        try:
            __import__(module_name)
            imported.append(module_name)
        except Exception as exc:
            import_errors.append(f"{module_name}: {type(exc).__name__}: {exc}")
    if files:
        import hashlib as _hashlib
        import importlib.util as _ilu

        for rel in files:
            path = (RELEASE_ROOT / rel).resolve()
            if not path.is_file():
                import_errors.append(f"{rel}: missing file")
                continue
            if path.stem == "__init__":
                continue
            mod_name = "qa_optional_file_" + _hashlib.sha1(str(path).encode()).hexdigest()[:12]
            try:
                spec = _ilu.spec_from_file_location(mod_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError("no import spec")
                module = _ilu.module_from_spec(spec)
                _qa_sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                imported.append(rel)
            except Exception as exc:
                import_errors.append(f"{rel}: {type(exc).__name__}: {exc}")

    finish(
        {
            "ok": bool(
                not any_enabled_true
                and not import_errors
                and not globals().get("_qa_network_attempts")
            ),
            "settings": attrs,
            "any_enabled_true": any_enabled_true,
            "imported": imported,
            "import_errors": import_errors,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

MEMORY_SKILLS_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    work = WORK_DIR / "memory_skills"
    work.mkdir(parents=True, exist_ok=True)
    os.chdir(work)

    from sqlalchemy import select

    from core.db.models import (
        MemoryChunk,
        MemoryEmbedding,
        MemoryEpisode,
        MemoryFact,
        ProceduralSkill,
        User,
    )
    from core.db.session import build_session_factory, create_all

    async def scenario():
        _qa_install_network_guard()
        db_path = work / "memory_skills.db"
        if db_path.exists():
            db_path.unlink()
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        factory = build_session_factory(url)
        await create_all(factory)
        async with factory() as session:
            user = User(display_name="qa-memory", role="owner")
            session.add(user)
            await session.flush()
            fact = MemoryFact(
                user_id=user.id,
                key="qa_fact",
                value="qa_value",
                value_type="text",
                confidence=0.9,
                status="active",
                dedupe_hash="qa-memory-fact-dedupe",
            )
            session.add(fact)
            await session.flush()
            episode = MemoryEpisode(
                user_id=user.id,
                kind="event",
                summary="qa memory episode",
                salience=0.5,
                dedupe_hash="qa-memory-episode-dedupe",
            )
            session.add(episode)
            await session.flush()
            session.add(
                MemoryChunk(
                    user_id=user.id,
                    chunk_type="note",
                    content="qa memory chunk",
                    keywords="qa",
                )
            )
            session.add(
                MemoryEmbedding(
                    user_id=user.id,
                    target_kind="fact",
                    target_id=fact.id,
                    model_id="qa-embedding",
                    dim=2,
                    vector=[0.1, 0.2],
                    content_hash="qa-embedding-hash",
                )
            )
            session.add(
                ProceduralSkill(
                    user_id=user.id,
                    name="qa-skill",
                    trigger_patterns=["qa"],
                    steps_or_tools=["tool"],
                    description="qa procedural skill",
                    success_count=1,
                )
            )
            await session.commit()
            ids = {"fact": fact.id, "episode": episode.id}
        await factory.kw["bind"].dispose()

        factory2 = build_session_factory(url)
        async with factory2() as session:
            fact_row = await session.get(MemoryFact, ids["fact"])
            episode_row = await session.get(MemoryEpisode, ids["episode"])
            counts = {}
            for name, model in (
                ("memory_facts", MemoryFact),
                ("memory_episodes", MemoryEpisode),
                ("memory_chunks", MemoryChunk),
                ("memory_embeddings", MemoryEmbedding),
                ("procedural_skills", ProceduralSkill),
            ):
                counts[name] = len((await session.execute(select(model))).scalars().all())
        await factory2.kw["bind"].dispose()

        skills_dir = work / "skills_repo"
        skills_dir.mkdir(parents=True, exist_ok=True)
        skill_path = skills_dir / "SKILL.md"
        skill_bytes = b"---\nname: qa-skill\n---\nSynthetic persistent skill.\n"
        skill_path.write_bytes(skill_bytes)
        reopened_skill = skill_path.read_bytes() == skill_bytes

        import sqlite3

        connection = sqlite3.connect(db_path)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        connection.close()
        return {
            "memory_fact_survived": fact_row is not None and fact_row.value == "qa_value",
            "memory_episode_survived": episode_row is not None
            and episode_row.summary == "qa memory episode",
            "memory_chunk_survived": counts["memory_chunks"] == 1,
            "memory_embedding_survived": counts["memory_embeddings"] == 1,
            "procedural_skill_survived": counts["procedural_skills"] == 1,
            "skill_file_survived": reopened_skill,
            "db_integrity": str(integrity),
            "counts": counts,
        }

    data = asyncio.run(scenario())
    finish(
        {
            "ok": bool(
                data["memory_fact_survived"]
                and data["memory_episode_survived"]
                and data["memory_chunk_survived"]
                and data["memory_embedding_survived"]
                and data["procedural_skill_survived"]
                and data["skill_file_survived"]
                and data["db_integrity"] == "ok"
            ),
            **data,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

DISABLED_ENTRY_POINTS_PROBE = (
    r"""
"""
    + NETWORK_GUARD
    + PROBE_BOOTSTRAP
    + r"""
try:
    check_beacon = __CHECK_BEACON__
    check_cloudflare = __CHECK_CLOUDFLARE__
    work_dis = WORK_DIR / "disabled_entrypoints"
    work_dis.mkdir(parents=True, exist_ok=True)
    os.chdir(work_dis)
    missing = work_dis / "does-not-exist"
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _qa_install_network_guard()
    beacon_result = None
    beacon_error = None
    cloudflare_result = None
    cloudflare_error = None
    if check_beacon:
        try:
            from core.publishing.beacon import BeaconConfig, publish_generated_site

            beacon_result = loop.run_until_complete(
                publish_generated_site(missing, config=BeaconConfig(enabled=False))
            )
        except BaseException as exc:  # noqa: BLE001
            beacon_error = f"{type(exc).__name__}: {exc}"
    if check_cloudflare:
        try:
            from core.cloudflare.config import CloudflarePublishConfig
            from core.cloudflare.publish import publish_public_site

            cloudflare_result = loop.run_until_complete(
                publish_public_site(missing, config=CloudflarePublishConfig(enabled=False))
            )
        except BaseException as exc:  # noqa: BLE001
            cloudflare_error = f"{type(exc).__name__}: {exc}"
    loop.close()
    attempts = list(globals().get("_qa_network_attempts", []))
    finish(
        {
            "ok": bool(
                not attempts
                and (not check_beacon or (beacon_result is None and beacon_error is None))
                and (
                    not check_cloudflare
                    or (cloudflare_result is None and cloudflare_error is None)
                )
            ),
            "beacon_disabled_returned_none": beacon_result is None,
            "beacon_error": beacon_error,
            "cloudflare_disabled_returned_none": cloudflare_result is None,
            "cloudflare_error": cloudflare_error,
        }
    )
except BaseException as exc:  # noqa: BLE001
    fail(exc)
"""
)

SCHEMA_PROBE = r"""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

RELEASE_ROOT = Path(sys.argv[1]).resolve()
DB_PATH = Path(sys.argv[2]).resolve()
OUT_PATH = Path(sys.argv[3]).resolve()

try:
    from core.db.session import build_session_factory, create_all

    async def main():
        if DB_PATH.exists():
            DB_PATH.unlink()
        url = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"
        factory = build_session_factory(url)
        await create_all(factory)
        await factory.kw["bind"].dispose()

    asyncio.run(main())
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE qa_canary (id INTEGER PRIMARY KEY, note TEXT NOT NULL)")
    conn.execute("INSERT INTO qa_canary (note) VALUES ('survives-backup-restore')")
    conn.commit()
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    conn.close()
    OUT_PATH.write_text(
        json.dumps(
            {
                "ok": integrity == "ok" and tables > 0,
                "path": str(DB_PATH),
                "integrity": integrity,
                "tables": tables,
            }
        ),
        encoding="utf-8",
    )
except BaseException as exc:  # noqa: BLE001
    OUT_PATH.write_text(
        json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), encoding="utf-8"
    )
"""

FAKE_RUNNER = r'''#!/usr/bin/env python3
"""Synthetic Hermes acceptance-runner stand-in for local QA E2E tests.

Pure standard library. It never opens the token file or ledger, never touches the
network, and writes exactly one artifact plus a manifest into --results-dir.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--custom-prompt", default="")
    parser.add_argument("--task-slug", required=True)
    parser.add_argument("--results-dir", required=True)
    parser.add_argument("--token-file", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--timeout", default="")
    parser.add_argument("--ledger", default="")
    args, _unknown = parser.parse_known_args()

    slug = args.task_slug
    if "/" in slug or "\\" in slug or slug in {"", ".", ".."}:
        print("invalid slug", file=sys.stderr)
        return 2
    results_dir = Path(args.results_dir).resolve()
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    artifact = task_dir / "artifact.txt"
    artifact.write_text(
        f"Sahayak synthetic task artifact for {slug}.\nPrompt: {args.custom_prompt[:200]}\n",
        encoding="utf-8",
    )
    data = artifact.read_bytes()
    manifest = {
        "ok": True,
        "summary": "Synthetic task completed.",
        "artifacts": [
            {
                "path": str(artifact.resolve()),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
        "spend": {"requests": 0},
    }
    (task_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("synthetic runner ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass(slots=True)
class ProbeContext:
    release_root: Path
    work_dir: Path
    python: Path
    redactor: Redactor

    @property
    def probe_dir(self) -> Path:
        path = self.work_dir / "_probes"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def run_script(
        self,
        name: str,
        script: str,
        *,
        args: list[str] | None = None,
        cwd_subdir: str | None = None,
        env_extra: dict[str, str] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        script_path = self.probe_dir / f"{name}.py"
        script_path.write_text(script, encoding="utf-8")
        out_path = self.probe_dir / f"{name}.result.json"
        if out_path.exists():
            out_path.unlink()
        cwd = self.work_dir
        if cwd_subdir:
            cwd = self.work_dir / cwd_subdir
            cwd.mkdir(parents=True, exist_ok=True)
        argv = [
            str(self.python),
            str(script_path),
            str(self.release_root),
            str(self.work_dir),
            str(out_path),
        ]
        if args:
            argv.extend(args)
        env = safe_subprocess_env(self.release_root, extra=env_extra)
        result = run_command(argv, cwd=cwd, env=env, timeout=timeout)
        data: dict[str, Any] = {}
        if out_path.is_file():
            try:
                data = json.loads(out_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                data = {"ok": False, "error": f"invalid probe JSON: {exc}"}
        else:
            data = {
                "ok": False,
                "error": f"probe produced no result file (rc={result.returncode})",
                "stdout": self.redactor.redact(result.stdout[-1200:]),
                "stderr": self.redactor.redact(result.stderr[-2000:]),
            }
        if result.timed_out:
            data["ok"] = False
            data["error"] = "probe timed out"
        if result.returncode != 0 and data.get("ok"):
            data["ok"] = False
            data["error"] = f"probe exited rc={result.returncode}"
        data["_rc"] = result.returncode
        if not data.get("ok") and "stderr" not in data:
            data["stderr"] = self.redactor.redact(result.stderr[-1200:])
        return data

    def probe(self, name: str, script: str, **kwargs: Any) -> dict[str, Any]:
        return self.run_script(name, script, **kwargs)


def prepare_e2e_fixtures(ctx: ProbeContext, *, python: Path) -> dict[str, str]:
    """Create synthetic runner/token/ledger fixtures inside --work-dir only."""
    root = ctx.work_dir / "e2e_fixtures"
    root.mkdir(parents=True, exist_ok=True)
    runner = root / "fake_runner.py"
    runner.write_text(FAKE_RUNNER, encoding="utf-8")
    token_file = root / "synthetic_bridge.token"
    token_file.write_text("synthetic-test-token-never-read-by-app\n", encoding="utf-8")
    results_dir = root / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    ledger = root / "synthetic_ledger.json"
    ledger.write_text("{}\n", encoding="utf-8")
    extra: dict[str, str] = {
        "SAHAYAK_ACCEPTANCE_RUNNER": str(runner.resolve()),
        "SAHAYAK_BRIDGE_TOKEN_FILE": str(token_file.resolve()),
        "SAHAYAK_TASK_RESULTS_DIR": str(results_dir.resolve()),
        "SAHAYAK_TASK_LEDGER": str(ledger.resolve()),
    }
    if os.name == "posix":
        bindir = root / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        shim = bindir / "py"
        shim.write_text(f'#!/bin/sh\nexec "{python}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        extra["PATH"] = str(bindir.resolve()) + os.pathsep + os.environ.get("PATH", "")
    return extra


def run_optional_disabled_probe(
    ctx: ProbeContext,
    *,
    name: str,
    modules: list[str],
    files: list[str],
    token: str,
    env_prefix: str,
) -> dict[str, Any]:
    script = (
        OPTIONAL_DISABLED_PROBE_TEMPLATE.replace("__MODULES__", repr(modules))
        .replace("__FILES__", repr(files))
        .replace("__TOKEN__", repr(token))
        .replace("__PREFIX__", repr(env_prefix))
    )
    return ctx.probe(name, script, timeout=90.0)


def run_r2_probe(
    ctx: ProbeContext, modules: list[str], files: list[str] | None = None
) -> dict[str, Any]:
    script = R2_PROBE_TEMPLATE.replace("__MODULES__", repr(modules)).replace(
        "__FILES__", repr(files or [])
    )
    return ctx.probe("r2_probe", script, timeout=90.0)


def run_memory_skills_probe(ctx: ProbeContext) -> dict[str, Any]:
    return ctx.probe("memory_skills_probe", MEMORY_SKILLS_PROBE, timeout=120.0)


def run_disabled_entrypoints_probe(
    ctx: ProbeContext, *, check_beacon: bool, check_cloudflare: bool
) -> dict[str, Any]:
    script = DISABLED_ENTRY_POINTS_PROBE.replace("__CHECK_BEACON__", repr(check_beacon)).replace(
        "__CHECK_CLOUDFLARE__", repr(check_cloudflare)
    )
    return ctx.probe("disabled_entrypoints_probe", script, timeout=90.0)


def run_schema_probe(ctx: ProbeContext, db_path: Path) -> dict[str, Any]:
    script_path = ctx.probe_dir / "schema_probe.py"
    script_path.write_text(SCHEMA_PROBE, encoding="utf-8")
    out_path = ctx.probe_dir / "schema_probe.result.json"
    if out_path.exists():
        out_path.unlink()
    env = safe_subprocess_env(ctx.release_root)
    result = run_command(
        [str(ctx.python), str(script_path), str(ctx.release_root), str(db_path), str(out_path)],
        cwd=ctx.work_dir,
        env=env,
        timeout=90.0,
    )
    data: dict[str, Any]
    if out_path.is_file():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            data = (
                dict(loaded)
                if isinstance(loaded, dict)
                else {"ok": False, "error": "schema probe JSON was not an object"}
            )
        except ValueError as exc:
            data = {"ok": False, "error": f"invalid schema probe JSON: {exc}"}
    else:
        data = {
            "ok": False,
            "error": f"schema probe produced no result (rc={result.returncode})",
            "stderr": ctx.redactor.redact(result.stderr[-1000:]),
        }
    return data


def run_disposable_backup_rehearsal(ctx: ProbeContext) -> dict[str, Any]:
    """Independently rehearse online backup + integrity + disposable restore."""
    import sqlite3

    rehearsal = ctx.work_dir / "backup_rehearsal"
    rehearsal.mkdir(parents=True, exist_ok=True)
    live_db = rehearsal / "live.db"
    backup_db = rehearsal / "backup.db"
    restored_db = rehearsal / "restored_disposable.db"

    schema = run_schema_probe(ctx, live_db)
    if not schema.get("ok"):
        return {"ok": False, "error": "unable to create release-schema temp DB", "schema": schema}

    # Online backup (sqlite backup API) + integrity verification.
    src = sqlite3.connect(live_db)
    dst = sqlite3.connect(backup_db)
    src.backup(dst)
    dst.close()
    src.close()
    check = sqlite3.connect(backup_db)
    integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
    canary = check.execute("SELECT note FROM qa_canary").fetchone()
    check.close()
    backup_sha = sha256_file(backup_db)

    # Mutate the live DB (simulating post-backup drift), then restore the backup
    # into a separate disposable file. The live file is never overwritten here.
    live = sqlite3.connect(live_db)
    live.execute("UPDATE qa_canary SET note='mutated-after-backup'")
    live.commit()
    live.close()

    src2 = sqlite3.connect(backup_db)
    dst2 = sqlite3.connect(restored_db)
    src2.backup(dst2)
    dst2.close()
    src2.close()
    restored = sqlite3.connect(restored_db)
    restored_integrity = restored.execute("PRAGMA integrity_check").fetchone()[0]
    restored_canary = restored.execute("SELECT note FROM qa_canary").fetchone()
    restored.close()

    live_check = sqlite3.connect(live_db)
    live_note = live_check.execute("SELECT note FROM qa_canary").fetchone()
    live_check.close()

    result = {
        "ok": bool(
            schema.get("ok")
            and integrity == "ok"
            and restored_integrity == "ok"
            and canary == ("survives-backup-restore",)
            and restored_canary == ("survives-backup-restore",)
            and live_note == ("mutated-after-backup",)
            and len(backup_sha) == 64
        ),
        "backup_integrity": integrity,
        "restored_integrity": restored_integrity,
        "backup_canary": canary[0] if canary else None,
        "restored_canary": restored_canary[0] if restored_canary else None,
        "live_note_after_mutation": live_note[0] if live_note else None,
        "backup_sha256": backup_sha,
        "disposable_restore_path": str(restored_db),
        "live_path": str(live_db),
    }
    write_json_atomic(rehearsal / "rehearsal.json", result)
    return result


def write_linux_lock_probe() -> str:
    return str(Path(__file__).resolve().parent / "probes" / "linux_single_instance_probe.py")


def python_has_project_deps(python: Path) -> tuple[bool, str]:
    env = safe_subprocess_env(Path.cwd())
    result = run_command(
        [
            str(python),
            "-c",
            "import sqlalchemy, aiosqlite, pydantic_settings, structlog, httpx; print('deps-ok')",
        ],
        cwd=Path.cwd(),
        env=env,
        timeout=30.0,
    )
    ok = result.returncode == 0 and "deps-ok" in result.stdout
    detail = (
        (result.stdout + result.stderr).strip().splitlines()[-1]
        if (result.stdout + result.stderr).strip()
        else "no output"
    )
    return ok, detail


def clean_work_dir_fixtures(work_dir: Path) -> None:
    # Reserved for callers that want to remove large temporary probe outputs.
    # The harness intentionally preserves evidence in the work directory.
    _ = shutil
    _ = sys
