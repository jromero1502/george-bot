"""Centralized configuration read from environment variables (app settings in Azure,
local.settings.json locally). Import `settings` — don't read os.environ elsewhere.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required app setting: {name}")
    return value or ""


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    # Cosmos DB
    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", required=True))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "george"))
    # Only set locally, against the Cosmos DB Emulator. In Azure this is absent
    # and repositories/cosmos.py falls back to DefaultAzureCredential (managed identity).
    cosmos_key: str = field(default_factory=lambda: _env("COSMOS_KEY"))

    # Telegram
    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN", required=True))
    telegram_webhook_secret: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_SECRET", required=True))
    telegram_webhook_path: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_PATH", required=True))

    # LLM providers
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY", required=True))
    anthropic_model: str = field(default_factory=lambda: _env("ANTHROPIC_MODEL", "claude-haiku-5-5"))
    # Esfuerzo de razonamiento del chat (low|medium|high|...). Vacío = el default del modelo.
    chat_effort: str = field(default_factory=lambda: _env("ANTHROPIC_CHAT_EFFORT", "low"))
    groq_api_key: str = field(default_factory=lambda: _env("GROQ_API_KEY", required=True))
    groq_stt_model: str = field(default_factory=lambda: _env("GROQ_STT_MODEL", "whisper-large-v3-turbo"))

    # OCR for Telegram photos (george/document_intelligence.py). No key setting —
    # same managed-identity-only pattern as Cosmos (disableLocalAuth: true on the
    # resource); locally, DefaultAzureCredential falls back to `az login`, which
    # needs the same RBAC grant documented in CLAUDE.md for Cosmos.
    document_intelligence_endpoint: str = field(
        default_factory=lambda: _env("DOCUMENT_INTELLIGENCE_ENDPOINT", required=True)
    )

    # Key Vault holding per-tenant Google OAuth credentials (george/google_auth.py).
    # Optional: empty makes the Google tools say "not configured" rather than
    # breaking startup. Same managed-identity-only auth as Cosmos.
    key_vault_uri: str = field(default_factory=lambda: _env("KEY_VAULT_URI"))

    # Multi-tenant platform
    default_timezone: str = field(default_factory=lambda: _env("DEFAULT_TIMEZONE", "America/Bogota"))
    # The platform operator's chat — role=platform_admin in `chats`, receives
    # poison-queue alerts. Not tied to any one tenant/business (see
    # george.tools.tenants for how tenants get created).
    platform_admin_chat_id: str = field(default_factory=lambda: _env("PLATFORM_ADMIN_CHAT_ID", required=True))
    history_turns: int = field(default_factory=lambda: _env_int("HISTORY_TURNS", 12))

    # When true, telegram.py logs outbound messages instead of calling the
    # Telegram API — lets the whole pipeline run against a fake/absent bot.
    dry_run: bool = field(default_factory=lambda: _env_bool("DRY_RUN", False))

    # Queue names (kept in sync with infra/modules/storage.bicep)
    queue_incoming: str = "george-incoming"
    queue_reminders: str = "george-reminders"
    queue_actions: str = "george-actions"


settings = Settings()

# Anthropic list prices (USD per million tokens: input, output), per the
# claude-api skill's cached model table. Used only to estimate costUsd on audit
# records — not billed against, so a stale constant here is low-risk. Haiku 5.5
# is the <=100K-prompt rate card ($0.50/$2.50 beyond that; George's prompts are
# ~15-35K tokens).
MODEL_PRICES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
}
_FALLBACK_PRICES = MODEL_PRICES_USD_PER_MTOK["claude-haiku-5-5"]


# Prompt caching, relative to the input price (5-minute cache).
_CACHE_READ_FACTOR = 0.1
_CACHE_WRITE_FACTOR = 1.25


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model: str | None = None,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """`input_tokens` is what the API reports: it EXCLUDES cached tokens, which
    come in their own two counters."""
    input_price, output_price = MODEL_PRICES_USD_PER_MTOK.get(model or settings.anthropic_model, _FALLBACK_PRICES)
    billed_input = input_tokens + cache_read_tokens * _CACHE_READ_FACTOR + cache_write_tokens * _CACHE_WRITE_FACTOR
    return (billed_input / 1_000_000) * input_price + (output_tokens / 1_000_000) * output_price
