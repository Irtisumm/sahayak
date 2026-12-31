"""Controlled Provider A -> Provider B workflow through the real Telegram handler.

Two synthetic OpenAI-compatible endpoints are served through an injected
``httpx.MockTransport``; synthetic credentials live only in the encrypted vault.
The test drives the actual message handler, provider administration, approval,
credential, selection, routing and shared budget interfaces.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog.testing
from scripts.sahayak_secret import run_cli
from sqlalchemy import select

from apps import integration_demo
from apps.provider_admin import (
    ProviderAdmin,
    ProviderMetadata,
    approved_pricing_catalog,
    build_provider_admin,
)
from core.db.models import (
    Approval,
    AuditLog,
    Event,
    Message,
    Secret,
    Setting,
    User,
)
from core.db.models import ProviderConfig as ProviderConfigRow
from core.models.provider_registry import EndpointResolution

OWNER_TELEGRAM = integration_demo.OWNER_TELEGRAM_ID
MASTER_KEY_HEX = bytes(range(32)).hex()
SECRET_A = "synthetic-provider-a-credential-only"
SECRET_B = "synthetic-provider-b-credential-only"
REF_A = "secret://provider-a-key"
REF_B = "secret://provider-b-key"
MODEL_A = "gpt-4o-mini"
MODEL_B = "gemini-3.5-flash-lite"
REPLY_A = "greeting-from-provider-a"
REPLY_B = "greeting-from-provider-b"
APPROVAL_RE = re.compile(r"apr_[0-9a-f]{32}")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ControlledProvider:
    """Minimal OpenAI-compatible fixture with a request log."""

    def __init__(self, host: str, reply: str) -> None:
        self.host = host
        self.reply = reply
        self.fail = False
        self.requests: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append(
            {
                "host": request.url.host,
                "path": request.url.path,
                "auth": request.headers.get("authorization"),
                "body": body,
            }
        )
        if self.fail:
            return httpx.Response(503, json={"error": "fixture unavailable"})
        messages = body.get("messages", [])
        probe = any("provider-check-ok" in str(m.get("content", "")) for m in messages)
        content = "provider-check-ok" if probe else self.reply
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        )

    @property
    def completions(self) -> list[dict[str, Any]]:
        return [
            item
            for item in self.requests
            if not any(
                "provider-check-ok" in str(m.get("content", ""))
                for m in item["body"].get("messages", [])
            )
        ]


def _harness(
    tmp_path: Path,
    db_path: Path,
    budget_path: Path,
) -> integration_demo.LifecycleHarness:
    instance = integration_demo.LifecycleHarness(db_path)
    instance.settings = instance.settings.model_copy(
        update={
            "master_encryption_key": MASTER_KEY_HEX,
            "llm_budget_max_requests": 50,
            "llm_budget_max_input_tokens": 1_000_000,
            "llm_budget_max_output_tokens": 100_000,
            "llm_budget_max_cost_usd": 10.0,
            "llm_budget_rolling_window_seconds": 86_400.0,
            "llm_budget_state_path": str(budget_path),
        }
    )
    return instance


async def _start(
    tmp_path: Path,
    db_path: Path,
    budget_path: Path,
    transport: Callable[[httpx.Request], httpx.Response],
    *,
    reset_schema: bool,
) -> integration_demo.LifecycleHarness:
    instance = _harness(tmp_path, db_path, budget_path)
    await instance.start(reset_schema=reset_schema)
    instance.deps.provider_http_transport = httpx.MockTransport(transport)
    instance.deps.provider_endpoint_validator = lambda _host: EndpointResolution(
        dnssec_validated=True, addresses=("93.184.216.34",)
    )
    return instance


def _metadata(name: str, model: str, base_url: str) -> ProviderMetadata:
    pricing = approved_pricing_catalog()[("custom", model)]
    return ProviderMetadata(
        name=name,
        provider_type="custom",
        base_url=base_url,
        model_id=model,
        capabilities=("chat",),
        context_window=8192,
        max_output_tokens=512,
        timeout_seconds=5.0,
        concurrency_limit=2,
        pricing=pricing,
    )


async def _store_credential(
    instance: integration_demo.LifecycleHarness, owner_id: str, reference: str, value: str
) -> None:
    output = io.StringIO()
    code = await run_cli(
        [
            "store",
            "--owner",
            owner_id,
            "--label",
            f"fixture-{reference.rsplit('/', 1)[-1]}",
            "--reference",
            reference,
        ],
        settings=instance.deps.settings,
        session_factory_builder=lambda _url: instance.deps.session_factory,
        stdin=io.StringIO(),
        stdout=output,
        secret_reader=lambda _prompt: value,
    )
    assert code == 0, output.getvalue()


async def _owner_uuid(instance: integration_demo.LifecycleHarness) -> str:
    async with instance.deps.session_factory() as session:
        owner = await session.scalar(select(User))
        assert owner is not None
        return str(owner.id)


def _approval_id(reply: str) -> str:
    match = APPROVAL_RE.search(reply)
    assert match is not None, reply
    return match.group(0)


async def _register_and_activate(
    admin: ProviderAdmin, actor: str, metadata: ProviderMetadata, secret_ref: str
) -> str:
    candidate = await admin.register_candidate(actor, metadata, secret_ref=secret_ref)
    validated = await admin.validate_candidate(actor, candidate.id)
    assert validated.status == "validated"
    approval = await admin.propose_activation(actor, candidate.id)
    activated = await admin.decide_activation(actor, approval.id, "approve")
    assert activated is not None and activated.status == "active"
    return candidate.id


async def test_provider_a_to_b_workflow_with_restart_recovery_and_budget(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider_a = ControlledProvider("api.provider-a.com", REPLY_A)
    provider_b = ControlledProvider("api.provider-b.com", REPLY_B)

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.host == provider_a.host:
            return provider_a.handle(request)
        if request.url.host == provider_b.host:
            return provider_b.handle(request)
        return httpx.Response(404, json={"error": "unknown fixture host"})

    db_path = tmp_path / "provider-ab.sqlite3"
    budget_path = tmp_path / "llm_budget_state.json"
    instance = await _start(tmp_path, db_path, budget_path, transport, reset_schema=True)

    with structlog.testing.capture_logs() as captured_logs:
        try:
            owner_id = await _owner_uuid(instance)
            await _store_credential(instance, owner_id, REF_A, SECRET_A)
            await _store_credential(instance, owner_id, REF_B, SECRET_B)

            admin = build_provider_admin(instance.deps)

            # Provider A is the initial approved, explicitly selected route.
            metadata_a = _metadata("Provider A", MODEL_A, "https://api.provider-a.com/v1")
            a_id = await _register_and_activate(
                admin, OWNER_TELEGRAM, metadata_a, "vault://provider-a-key"
            )
            await admin.select_active(OWNER_TELEGRAM, a_id)

            status_turn = await instance.send("What AI provider and model are you currently using?")
            assert status_turn.replies
            assert "Provider A" in status_turn.replies[-1]
            assert MODEL_A in status_turn.replies[-1]

            setup_turn = await instance.send(
                "I want to configure and use a different OpenAI-compatible AI provider."
            )
            assert setup_turn.replies
            assert "sahayak_secret.py" in setup_turn.replies[-1]
            assert "/provider add" in setup_turn.replies[-1]

            first = await instance.send("Say a friendly greeting to the user.")
            assert first.replies and REPLY_A in first.replies[-1]
            assert len(provider_a.completions) == 1
            assert provider_a.requests[-1]["auth"] == f"Bearer {SECRET_A}"
            assert not provider_b.requests

            # Owner registers Provider B through the real Telegram command handler.
            add_reply = (
                await instance.send(
                    "/provider add name=ProviderB provider_type=custom "
                    "base_url=https://api.provider-b.com/v1 "
                    f"model={MODEL_B} secret_ref=vault://provider-b-key"
                )
            ).replies
            assert add_reply and (
                "ProviderB" in add_reply[-1] or "registered" in add_reply[-1].lower()
            )

            async with instance.deps.session_factory() as session:
                row_b = await session.scalar(
                    select(ProviderConfigRow).where(ProviderConfigRow.name == "ProviderB")
                )
            assert row_b is not None
            b_id = str(row_b.id)

            # Validate B (synthetic probe only), then propose its exact activation.
            validate_reply = (await instance.send(f"/provider validate {b_id}")).replies
            assert validate_reply and "validat" in validate_reply[-1].lower()
            assert len(provider_b.requests) == 1  # only the synthetic probe

            propose_reply = (await instance.send(f"/provider activate {b_id}")).replies
            assert propose_reply
            b_approval = _approval_id(propose_reply[-1])
            assert provider_b.fail is False

            # Unauthorized activation is denied by the trusted owner gate...
            with pytest.raises(PermissionError):
                await admin.decide_activation("999999", b_approval, "approve")
            # ...and an unauthorized Telegram sender cannot consume the approval.
            await instance.send(f"/provider approve {b_approval}", sender_id="999999")
            async with instance.deps.session_factory() as session:
                approval_row = await session.get(Approval, b_approval)
                b_row = await session.get(ProviderConfigRow, row_b.id)
            assert approval_row is not None and approval_row.status == "pending"
            assert b_row is not None and b_row.lifecycle_state == "validated"

            # Exact owner approval activates B; A becomes fallback.
            approve_reply = (await instance.send(f"/provider approve {b_approval}")).replies
            assert approve_reply and "activ" in approve_reply[-1].lower()
            async with instance.deps.session_factory() as session:
                states = {
                    str(row.id): row.lifecycle_state
                    for row in (await session.scalars(select(ProviderConfigRow))).all()
                }
            assert states[b_id] == "active"
            assert states[a_id] == "fallback"

            use_reply = (await instance.send(f"/provider use {b_id}")).replies
            assert use_reply and b_id in use_reply[-1] and "llm.mode=auto" in use_reply[-1]
            async with instance.deps.session_factory() as session:
                selected = await session.get(Setting, f"owner:{owner_id}:llm.active_provider")
                mode = await session.get(Setting, "llm.mode")
            assert selected is not None and selected.value == b_id
            assert mode is not None and mode.value == "auto"

            # The next eligible inference reaches Provider B (provider route).
            b_before = len(provider_b.completions)
            a_before = len(provider_a.completions)
            second = await instance.send("Say another friendly greeting to the user.")
            assert second.replies and REPLY_B in second.replies[-1]
            assert len(provider_b.completions) == b_before + 1
            assert provider_b.completions[-1]["auth"] == f"Bearer {SECRET_B}"
            assert len(provider_a.completions) == a_before

            used_before_restart = instance.deps.provider_budget.used_requests
            assert used_before_restart >= 2
        finally:
            await instance.close()

        # ── simulated restart on the same SQLite file and budget ledger ──
        restarted = await _start(tmp_path, db_path, budget_path, transport, reset_schema=False)
        try:
            admin_after = build_provider_admin(restarted.deps)
            current = await admin_after.current_provider(OWNER_TELEGRAM)
            assert current is not None and current.id == b_id
            assert restarted.deps.provider_budget.used_requests == used_before_restart

            b_before = len(provider_b.completions)
            persisted = await restarted.send("Say one more friendly greeting please.")
            assert persisted.replies and REPLY_B in persisted.replies[-1]
            assert len(provider_b.completions) == b_before + 1
            assert len(provider_a.completions) == a_before

            # Provider B failure: no silent switch to A, request still counted.
            provider_b.fail = True
            b_before_failure = len(provider_b.completions)
            a_before_failure = len(provider_a.completions)
            failed = await restarted.send("Say a greeting after the provider fails.")
            assert failed.replies
            assert REPLY_A not in "\n".join(failed.replies)
            assert len(provider_b.completions) == b_before_failure + 1
            assert len(provider_a.completions) == a_before_failure
            still_selected = await admin_after.current_provider(OWNER_TELEGRAM)
            assert still_selected is not None and still_selected.id == b_id

            # Authorized rollback: restore fallback Provider A only with fresh approval.
            recover_propose = (await restarted.send(f"/provider rollback {a_id}")).replies
            assert recover_propose and "Rollback" in recover_propose[-1]
            a_approval = _approval_id(recover_propose[-1])
            recover_approve = (await restarted.send(f"/provider approve {a_approval}")).replies
            assert recover_approve and "activ" in recover_approve[-1].lower()
            async with restarted.deps.session_factory() as session:
                states = {
                    str(row.id): row.lifecycle_state
                    for row in (await session.scalars(select(ProviderConfigRow))).all()
                }
            assert states[a_id] == "active"
            assert states[b_id] == "fallback"
            recover_use = (await restarted.send(f"/provider use {a_id}")).replies
            assert recover_use

            recovered = await restarted.send("Say a greeting after recovery.")
            assert recovered.replies and REPLY_A in recovered.replies[-1]
            assert len(provider_a.completions) == a_before_failure + 1
            assert len(provider_b.completions) == b_before_failure + 1

            # Budget ledger records both provider model paths across restart.
            ledger = json.loads(budget_path.read_text(encoding="utf-8"))
            models = {
                event["model"] for event in ledger["events"] if event.get("kind") == "reservation"
            }
            assert {MODEL_A, MODEL_B} <= models
            assert restarted.deps.provider_budget.used_requests > used_before_restart
            restarted.deps.provider_budget.verify_ledger()

            async with restarted.deps.session_factory() as session:
                texts = [
                    *(row.text or "" for row in (await session.scalars(select(Message))).all()),
                    *(str(row.payload) for row in (await session.scalars(select(Approval))).all()),
                    *(str(row.details) for row in (await session.scalars(select(AuditLog))).all()),
                ]
                for secret in await session.scalars(select(Secret)):
                    assert secret.ciphertext is not None
                    assert SECRET_A.encode() not in secret.ciphertext
                    assert SECRET_B.encode() not in secret.ciphertext
        finally:
            await restarted.close()

    # ── credential security evidence ──
    assert provider_a.requests  # probes and completions ran
    assert provider_b.requests
    for entry in provider_a.requests:
        assert entry["auth"] == f"Bearer {SECRET_A}"
        assert SECRET_B not in json.dumps(entry)
        assert SECRET_A not in json.dumps(entry["body"])
    for entry in provider_b.requests:
        assert entry["auth"] == f"Bearer {SECRET_B}"
        assert SECRET_A not in json.dumps(entry)
        assert SECRET_B not in json.dumps(entry["body"])

    for text in texts:
        assert SECRET_A not in text
        assert SECRET_B not in text
    assert SECRET_A not in caplog.text
    assert SECRET_B not in caplog.text
    assert SECRET_A not in repr(captured_logs)
    assert SECRET_B not in repr(captured_logs)
    assert SECRET_A not in budget_path.read_text(encoding="utf-8")
    assert SECRET_B not in budget_path.read_text(encoding="utf-8")


async def test_provider_commands_reject_raw_credentials_and_unknown_pricing(
    tmp_path: Path,
) -> None:
    provider_a = ControlledProvider("api.provider-a.com", REPLY_A)

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.host == provider_a.host:
            return provider_a.handle(request)
        return httpx.Response(404, json={"error": "unknown fixture host"})

    db_path = tmp_path / "provider-commands.sqlite3"
    budget_path = tmp_path / "budget.json"
    instance = await _start(tmp_path, db_path, budget_path, transport, reset_schema=True)
    try:
        reply = (
            await instance.send(
                "/provider add name=BadCred provider_type=custom "
                "base_url=https://api.provider-a.com/v1 model=gpt-4o-mini "
                "api_key=synthetic-raw-secret-value"
            )
        ).replies
        assert reply and "Credential" in reply[-1]
        assert "synthetic-raw-secret-value" not in reply[-1]

        unknown_pricing = (
            await instance.send(
                "/provider add name=UnknownModel provider_type=custom "
                "base_url=https://api.provider-a.com/v1 model=unpriced-model "
                "secret_ref=vault://provider-a-key"
            )
        ).replies
        assert unknown_pricing and "pricing" in unknown_pricing[-1].lower()

        help_reply = (await instance.send("/provider help")).replies
        assert help_reply and "/provider validate" in help_reply[-1]

        async with instance.deps.session_factory() as session:
            rows = (await session.scalars(select(ProviderConfigRow))).all()
            stored_messages = (await session.scalars(select(Message))).all()
            stored_events = (await session.scalars(select(Event))).all()
        assert rows == []
        # The rejected raw credential must never persist or re-enter chat history.
        server_artifact = json.dumps(
            [
                *(str(row.text or "") for row in stored_messages),
                *(str(row.content or {}) for row in stored_messages),
                *(str(row.payload or {}) for row in stored_events),
            ]
        )
        assert "synthetic-raw-secret-value" not in server_artifact

        # Unknown senders cannot read provider metadata over Telegram.
        stranger = await instance.send("/provider list", sender_id="999999")
        assert all("Provider A" not in text for text in stranger.replies)
    finally:
        await instance.close()
