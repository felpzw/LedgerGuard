from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_name: str = "LedgerGuard"
    app_env: str = "development"
    log_level: str = "INFO"

    # Database
    database_url: str = "postgresql://ledgerguard:ledgerguard@localhost:5432/ledgerguard"
    db_pool_min_size: int = Field(default=1, ge=1)
    db_pool_max_size: int = Field(default=10, ge=1)

    # Webhook & admin security
    webhook_hmac_secret: str = "dev-insecure-hmac-secret-change-me"
    webhook_max_timestamp_skew_seconds: int = Field(default=300, ge=1)
    admin_api_key: str = "dev-admin-key-change-me"

    # Guardrails & policy gate
    auto_approve_limit: Decimal = Decimal("5000.00")
    bank_change_cooldown_days: int = Field(default=7, ge=0)
    max_auto_approve_risk_score: int = Field(default=25, ge=0, le=100)
    min_auto_approve_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    rag_min_similarity: float = Field(default=0.65, ge=0.0, le=1.0)
    rag_top_k: int = Field(default=5, ge=1, le=20)
    llm_timeout_seconds: float = Field(default=15.0, gt=0.0)
    llm_model: str = "gpt-4o-mini"
    llm_api_key: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_base_url: str = "https://api.openai.com/v1"

    # HITL channels
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_webhook_secret: str = "dev-telegram-secret-change-me"
    slack_bot_token: str = ""
    slack_channel_id: str = ""
    slack_signing_secret: str = "dev-slack-secret-change-me"
    hitl_token_ttl_seconds: int = Field(default=86400, ge=60)

    # ERP
    erp_base_url: str = ""
    erp_api_key: str = ""
    erp_timeout_seconds: float = Field(default=15.0, gt=0.0)

    # Worker
    worker_poll_interval_seconds: float = Field(default=0.5, gt=0.0)
    worker_batch_size: int = Field(default=10, ge=1, le=100)


@lru_cache
def get_settings() -> Settings:
    return Settings()
