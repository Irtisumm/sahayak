"""Application settings, loaded from the environment / a local ``.env`` file.

Source of truth: ``docs/work-orders/PROJECT_PLAN.md`` section 9.4 and the Step 2
work order section B1. Every field maps to ``.env.example``.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for Sahayak."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "dev"

    # Service connections (hosts reference docker-compose service names).
    database_url: str = "postgresql+asyncpg://sahayak:sahayak@postgres:5432/sahayak"
    redis_url: str = "redis://redis:6379/0"

    # Telegram (primary channel).
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    owner_telegram_id: str = ""
    telegram_mode: Literal["polling", "webhook"] = "polling"
    telegram_api_base: str = "https://api.telegram.org"
    public_base_url: str | None = None

    # WhatsApp (disabled | cloud | baileys) — not used in this step.
    whatsapp_mode: str = "disabled"
    whatsapp_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = ""

    # Queue / worker.
    queue_backend: Literal["arq", "inline"] = "arq"

    # LLM routing. ``auto`` prefers an explicitly authorized cloud endpoint
    # (e.g. Token Harbor via LLM_CLOUD_BASE_URL=https://tokenharbor.ai/v1,
    # LLM_MODEL_CLOUD=openai/qwen3.7-flash, LLM_ALLOW_CLOUD=true) and uses the
    # optional local Ollama runtime only when no cloud route is configured.
    llm_mode: Literal["auto", "local", "cloud", "fake"] = "auto"
    # Local Ollama is an optional supported runtime, never a cloud dependency.
    # `ollama_chat` (not `ollama`) routes to Ollama's /api/chat endpoint, which keeps
    # qwen3's ``thinking`` reasoning out of the visible content. The plain ``ollama``
    # provider (/api/generate) can return empty content on thinking models.
    llm_model_fast: str = "ollama_chat/gemma3:4b"  # alias "fast" (non-thinking: fast on CPU)
    llm_model_smart: str = "ollama_chat/gemma3:4b"  # alias "smart"
    # Provider-independent LiteLLM model id, e.g. "openai/qwen3.7-flash" for an
    # OpenAI-compatible endpoint or "openrouter/<id>". Used only when cloud is
    # explicitly allowed and a key is configured.
    llm_model_cloud: str | None = None
    # Provider-independent cloud endpoint. When set, the cloud path uses THIS
    # base URL + key instead of the OpenRouter default, so OpenAI-compatible
    # endpoints (Token Harbor, OpenAI, Gemini's OpenAI-compat, a local vLLM, …)
    # work without a code change. Left None -> LiteLLM's default routing for the
    # model prefix.
    llm_cloud_base_url: str | None = None
    # env LLM_CLOUD_API_KEY; never hardcoded, never rendered in Settings reprs.
    llm_cloud_api_key: str = Field(default="", repr=False)
    # EXPLICIT cloud authorization. A key alone must never enable outbound calls;
    # the owner opts in per environment (env LLM_ALLOW_CLOUD=true).
    llm_allow_cloud: bool = False
    # Bounded output: clamp any caller-provided max_tokens so a single request
    # cannot run away with cost/context.
    llm_max_output_tokens: int = Field(default=1024, ge=1, le=8192)
    llm_max_retries: int = Field(default=1, ge=0, le=3)  # bounded, never unbounded
    # Mandatory cloud budget: reservations are consumed at the transmission
    # boundary (LLMClient), permanently, before any request leaves the host.
    llm_budget_max_requests: int = Field(default=3, ge=1)
    llm_budget_max_input_tokens: int = Field(default=100_000, ge=1)
    llm_budget_max_output_tokens: int = Field(default=4_000, ge=1)
    llm_budget_max_cost_usd: float = Field(default=0.01, ge=0)
    llm_budget_minutes: float = Field(default=10.0, gt=0)
    # 0 keeps the legacy fixed deadline (llm_budget_minutes). A positive value
    # enables permanent rolling-window enforcement with no fixed expiry.
    llm_budget_rolling_window_seconds: float = Field(default=0.0, ge=0.0, le=86_400.0)
    # Persistent ledger location: without it a restart would reset the budget.
    llm_budget_state_path: str = "var/llm_budget_state.json"
    llm_timeout_seconds: float = Field(default=180.0, gt=0)  # cold model load on CPU can exceed 60s
    # Local Ollama server (Chat/Generate API). Defaults to the standard localhost port.
    ollama_base_url: str = "http://localhost:11434"

    # Chat / memory.
    short_term_messages: int = Field(default=20, ge=1)
    # Step 4: how many recent turns are injected into the LLM prompt (context)
    memory_context_messages: int = Field(default=10, ge=1)
    # Step 4: how many recent turns are retained per conversation (storage)
    memory_max_messages: int = Field(default=20, ge=1)
    # Phase 02: local semantic memory (BGE-M3 via Ollama). Disabled by default so
    # the deterministic keyword+structured path is always the safe baseline.
    memory_semantic_enabled: bool = False
    memory_embedding_model: str = "bge-m3:latest"
    memory_embedding_dim: int = Field(default=1024, ge=1)
    # Interactive latency budget for a WHOLE retrieval call. If semantic scoring
    # cannot finish inside it, retrieval falls back to structured+keyword.
    memory_interactive_budget_ms: int = Field(default=800, ge=50)
    # Separate, generous timeout for cold model load / background indexing — never
    # applied to an interactive reply.
    memory_embed_timeout_seconds: float = Field(default=90.0, gt=0)
    bot_reply_language: str = "bn"
    owner_name: str = "মালিক"
    # Owner's local timezone used by get_current_time and the system prompt.
    # Validated as an IANA zone at construction — an invalid value fails fast
    # with a clear message instead of breaking the clock tool at runtime.
    local_timezone: str = "Asia/Dhaka"

    @field_validator("local_timezone")
    @classmethod
    def _validate_iana_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo

        candidate = value.strip()
        if not candidate:
            raise ValueError("LOCAL_TIMEZONE খালি রাখা যাবে না (যেমন: Asia/Dhaka)")
        try:
            ZoneInfo(candidate)
        except Exception as exc:
            raise ValueError(
                f"LOCAL_TIMEZONE='{value}' একটি বৈধ IANA টাইমজোন নয় "
                f"(যেমন: Asia/Dhaka, Asia/Kolkata) — {exc}"
            ) from exc
        return candidate

    # Model / security secrets (kept out of Settings reprs).
    openrouter_api_key: str = Field(default="", repr=False)
    master_encryption_key: str = Field(default="", repr=False)
    jwt_secret: str = Field(default="", repr=False)

    # Agent guardrails.
    max_task_iterations: int = Field(default=15, ge=1)
    max_task_seconds: int = Field(default=600, ge=1)
    daily_token_budget: int = Field(default=2_000_000, ge=1)

    # Optional Hermes acceptance-runner integration (disabled until configured).
    sahayak_acceptance_runner: str = ""
    sahayak_bridge_token_file: str = ""
    sahayak_task_results_dir: str = "data/agent-tasks"
    sahayak_task_ledger: str = ""
    # Phase 5 defaults remain direct-bridge networking. The VPS profile selects
    # the reviewed internal network, fixed proxies, and a persistent skills path.
    sahayak_task_network: str = "bridge"
    sahayak_task_bridge_url: str = "http://host.docker.internal:8791/v1"
    sahayak_task_research_proxy: str = ""
    sahayak_task_skills_dir: str = ""
    # Worker wall-clock budget; apps/agent_tasks.py clamps it to 300..3600.
    sahayak_task_timeout_seconds: float = 1800.0

    # Optional R2 artifact archive/recovery. SecretStr keeps credentials out of
    # Settings reprs; the R2 adapter unwraps them only when explicitly enabled.
    sahayak_r2_enabled: bool = False
    sahayak_r2_endpoint: str = ""
    sahayak_r2_bucket: str = ""
    sahayak_r2_prefix: str = "sahayak/artifacts"
    sahayak_r2_region: str = "auto"
    sahayak_r2_access_key_id: SecretStr = SecretStr("")
    sahayak_r2_secret_access_key: SecretStr = SecretStr("")
    sahayak_r2_max_artifact_bytes: int = Field(default=25 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    sahayak_r2_timeout_seconds: float = Field(default=30.0, ge=1, le=300)
    sahayak_r2_max_retries: int = Field(default=3, ge=0, le=5)
    sahayak_r2_retry_backoff_seconds: float = Field(default=0.5, ge=0, le=30)

    # Durable scheduled triggers. They reuse the Lite inbox and InlineQueue;
    # enabling this never enables a second agent runtime or outbound provider.
    sahayak_scheduler_enabled: bool = False
    sahayak_scheduler_poll_seconds: float = Field(default=5.0, ge=0.1, le=3600)
    sahayak_scheduler_lease_seconds: float = Field(default=900.0, ge=5, le=86400)
    sahayak_scheduler_retry_seconds: float = Field(default=30.0, ge=1, le=86400)
    sahayak_scheduler_execution_timeout_seconds: float = Field(default=30.0, ge=1, le=3600)
    sahayak_scheduler_max_attempts: int = Field(default=6, ge=1, le=100)

    # Candidate skill capture (Master Plan B.4). Writes immutable candidate
    # packs under <results_dir>/skill-candidates/ only — that directory is
    # never synced to workers; promotion is an owner-reviewed copy into
    # skills_repo/.
    sahayak_skill_capture_enabled: bool = True

    # Observability.
    log_level: str = "INFO"
    log_json: bool = True


@lru_cache
def get_settings() -> Settings:
    """Return a cached :class:`Settings` instance (env is read once per process)."""
    return Settings()
