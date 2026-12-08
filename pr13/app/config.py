import json
import logging
import sys
import tempfile
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["development", "production"] = "development"
    port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: str = "http://localhost:8000"

    ai_provider: Literal["mock", "openai", "gemini", "recorded"] = "mock"
    ai_enabled: bool = True
    mock_failure_mode: Literal["timeout", "rate_limit", "unavailable", "invalid_json", "mid_stream"] | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str = "gemini-2.5-flash"
    prompt_version: str = "v1.1"
    llm_base_url: str = Field(
        default="https://api.openai.com/v1/chat/completions",
        validation_alias=AliasChoices("LLM_BASE_URL", "LLM_API_URL"),
    )
    llm_timeout_seconds: float = Field(default=15.0, gt=0)
    llm_read_timeout_seconds: float = Field(default=5.0, gt=0)
    llm_request_timeout_seconds: float = Field(default=35.0, gt=0)
    retry_max_attempts: int = Field(default=2, ge=1, le=3)
    retry_base_delay_seconds: float = Field(default=0.25, ge=0)
    retry_max_delay_seconds: float = Field(default=3.0, ge=0)
    max_concurrent_provider_calls: int = Field(default=4, ge=1)
    circuit_failure_threshold: int = Field(default=3, ge=1)
    circuit_recovery_seconds: float = Field(default=30.0, gt=0)
    cache_ttl_seconds: float = Field(default=300.0, ge=0)
    cache_max_entries: int = Field(default=1000, ge=0)
    log_file: Path | None = None
    log_max_bytes: int = Field(default=1_000_000, ge=1)
    log_backup_count: int = Field(default=3, ge=0)
    recorded_mode: Literal["replay", "record", "passthrough"] = "replay"
    recorded_upstream: Literal["mock", "openai", "gemini"] = "mock"
    recorded_dir: Path = Path("./recordings")

    demo_token: SecretStr
    rate_limit_per_min: int = Field(default=5, ge=1)
    daily_budget_requests: int = Field(default=50, ge=1)
    daily_provider_calls: int = Field(default=100, ge=1)
    data_dir: Path = Path("./data")
    app_commit: str = Field(
        default="local",
        validation_alias=AliasChoices("APP_COMMIT", "RENDER_GIT_COMMIT"),
    )

    app_name: str = "AI FAQ Assistant"

    @model_validator(mode="after")
    def validate_secrets(self) -> "Settings":
        if not self.demo_token.get_secret_value().strip():
            raise ValueError("DEMO_TOKEN must not be empty")
        needs_real_key = self.ai_provider in {"openai", "gemini"} or (
            self.ai_provider == "recorded"
            and self.recorded_mode != "replay"
            and self.recorded_upstream in {"openai", "gemini"}
        )
        if needs_real_key and (self.llm_api_key is None or not self.llm_api_key.get_secret_value().strip()):
            raise ValueError("LLM_API_KEY is required when a real upstream provider is selected")
        if self.log_file is not None:
            repo_root = Path(__file__).resolve().parent.parent
            if self.log_file.expanduser().resolve().is_relative_to(repo_root):
                raise ValueError("LOG_FILE must be outside the repository")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def mock_mode(self) -> bool:
        return self.ai_provider == "mock"

    @property
    def resolved_log_file(self) -> Path:
        return self.log_file or Path(tempfile.gettempdir()) / "ai-faq-assistant" / "app.jsonl"


class JsonLinesFormatter(logging.Formatter):
    _allowed_fields = (
        "request_id", "provider", "model", "kind", "attempt", "faq_count",
        "estimated_tokens", "user_text_truncated", "category", "sentiment",
        "cache", "breaker_state", "status_code", "retry_delay_ms",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "event": getattr(record, "event", record.name),
        }
        for field in self._allowed_fields:
            value = getattr(record, field, None)
            if isinstance(value, (str, int, float, bool)):
                payload[field] = value
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(
    app_env: str,
    log_file: Path | None = None,
    max_bytes: int = 1_000_000,
    backup_count: int = 3,
) -> None:
    level = logging.INFO if app_env == "production" else logging.DEBUG
    formatter = JsonLinesFormatter()
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(formatter)
    handlers: list[logging.Handler] = [stdout]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        rotating_file = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        rotating_file.setFormatter(formatter)
        handlers.append(rotating_file)
    logging.basicConfig(level=level, handlers=handlers, force=True)


settings = Settings()
configure_logging(
    settings.app_env,
    settings.resolved_log_file,
    settings.log_max_bytes,
    settings.log_backup_count,
)
