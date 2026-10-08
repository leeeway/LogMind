"""
LogMind Core Configuration — Pydantic Settings

Supports both PostgreSQL and MySQL via DATABASE_URL.
All sensitive values loaded from environment variables.
"""

from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────
    app_name: str = "logmind"
    app_env: Literal["development", "staging", "production"] = "development"
    debug: bool = True
    secret_key: str = "change-me-in-production"

    # ── Database ─────────────────────────────────────────
    database_url: str = "postgresql+asyncpg://logmind:logmind@localhost:5432/logmind"
    database_echo: bool = False
    database_pool_size: int = 20
    database_max_overflow: int = 10

    @property
    def database_dialect(self) -> str:
        """Detect database dialect from URL."""
        if "mysql" in self.database_url:
            return "mysql"
        return "postgresql"

    @property
    def effective_patrol_interval_minutes(self) -> int:
        return self.analysis_patrol_interval_minutes

    @property
    def effective_anomaly_window_minutes(self) -> int:
        return self.analysis_anomaly_window_minutes

    @property
    def effective_lookback_minutes(self) -> int:
        return self.analysis_lookback_minutes

    # ── Redis ────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379/0"

    # ── Celery ───────────────────────────────────────────
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    patrol_max_queue_depth: int = 50
    patrol_inflight_ttl_seconds: int = 600

    # ── Elasticsearch ────────────────────────────────────
    es_hosts: str = "http://192.0.2.101:9200"
    es_username: str = ""
    es_password: str = ""
    es_verify_certs: bool = False
    es_request_timeout: int = 30

    @property
    def es_hosts_list(self) -> list[str]:
        return [h.strip() for h in self.es_hosts.split(",")]

    # ── JWT Auth ─────────────────────────────────────────
    jwt_secret_key: str = "change-me-jwt-secret"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 480

    # ── Encryption (API Key storage) ─────────────────────
    encryption_key: str = "change-me-use-Fernet-generate-key"

    # ── WeChat Work ──────────────────────────────────────
    wechat_webhook_url: str = ""
    wechat_enabled: bool = False

    # ── Global Nginx / Ingress Access Patrol ─────────────
    http_access_patrol_enabled: bool = False
    http_access_notification_enabled: bool = False
    http_access_recovery_notification_enabled: bool = False
    http_access_ai_enabled: bool = True
    http_access_indexes: str = (
        "nginx-log-json,ingress-nginx-master-external-log"
    )
    http_access_allowed_suffixes: str = "example.com,example.net,example.io,example.org"
    http_access_window_minutes: int = 5
    http_access_webhook_url: str = ""
    http_access_tenant_id: str = ""
    http_access_metrics_index: str = "logmind-http-access-metrics-v1"
    http_access_route_metrics_index: str = (
        "logmind-http-access-route-metrics-v1"
    )
    http_access_metrics_retention_days: int = 90
    http_access_baseline_days: int = 7
    http_access_baseline_slot_minutes: int = 60
    http_access_dedup_minutes: int = 30
    http_access_notification_cooldown_minutes: int = 60
    http_access_repeat_notification_minutes: int = 240
    http_access_max_route_candidate_sites: int = 20
    http_access_nginx_4xx_min_count: int = 100
    http_access_nginx_4xx_min_rate: float = 0.30
    http_access_ingress_4xx_min_count: int = 20
    http_access_ingress_4xx_min_rate: float = 0.10
    http_access_route_baseline_min_samples: int = 6
    http_access_route_baseline_min_days: int = 3
    http_access_route_baseline_rate_multiplier: float = 2.0
    http_access_route_baseline_rate_delta: float = 0.10
    http_access_run_history_limit: int = 288
    http_access_max_notification_sites: int = 5
    http_access_sample_size: int = 20

    @property
    def http_access_index_list(self) -> tuple[str, ...]:
        return tuple(
            item.strip()
            for item in self.http_access_indexes.split(",")
            if item.strip()
        )

    @property
    def http_access_allowed_suffix_list(self) -> tuple[str, ...]:
        return tuple(
            item.strip().lower().lstrip(".")
            for item in self.http_access_allowed_suffixes.split(",")
            if item.strip()
        )

    # ── MinIO ────────────────────────────────────────────
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "logmind"
    minio_secret_key: str = "logmind123456"
    minio_bucket: str = "logmind-docs"
    minio_secure: bool = False

    # ── AI Analysis Cost Control ─────────────────────────
    analysis_severity_threshold: str = "error"
    analysis_max_logs_per_task: int = 500
    analysis_daily_task_limit: int = 100
    analysis_cooldown_minutes: int = 5  # Legacy name; use analysis_patrol_interval_minutes
    analysis_patrol_interval_minutes: int = 5
    analysis_anomaly_window_minutes: int = 5
    analysis_lookback_minutes: int = 10
    analysis_agent_max_steps: int = 2
    analysis_agent_enabled: bool = True
    analysis_min_notification_priority: str = "P0"

    # ── Auto-Discovery ──────────────────────────────────
    auto_discover_enabled: bool = True
    auto_discover_index_prefix: str = "master-"
    auto_discover_interval_minutes: int = 30
    auto_discover_default_language: str = "java"
    auto_discover_default_severity: str = "error"

    @field_validator("analysis_severity_threshold")
    @classmethod
    def validate_severity(cls, v: str) -> str:
        allowed = {"debug", "info", "warning", "error", "critical"}
        if v.lower() not in allowed:
            raise ValueError(f"severity must be one of {allowed}")
        return v.lower()

    @field_validator("analysis_min_notification_priority")
    @classmethod
    def validate_notification_priority(cls, v: str) -> str:
        allowed = {"p0", "p1", "p2"}
        if v.lower() not in allowed:
            raise ValueError(f"minimum notification priority must be one of {allowed}")
        return v.upper()

    @field_validator(
        "analysis_cooldown_minutes",
        "analysis_patrol_interval_minutes",
        "analysis_anomaly_window_minutes",
        "analysis_lookback_minutes",
        "http_access_window_minutes",
        "http_access_metrics_retention_days",
        "http_access_baseline_days",
        "http_access_baseline_slot_minutes",
        "http_access_dedup_minutes",
        "http_access_notification_cooldown_minutes",
        "http_access_repeat_notification_minutes",
        "http_access_max_route_candidate_sites",
        "http_access_nginx_4xx_min_count",
        "http_access_ingress_4xx_min_count",
        "http_access_route_baseline_min_samples",
        "http_access_route_baseline_min_days",
        "http_access_run_history_limit",
        "http_access_max_notification_sites",
        "http_access_sample_size",
    )
    @classmethod
    def validate_positive_minutes(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("minute settings must be greater than 0")
        return v

    @field_validator(
        "http_access_nginx_4xx_min_rate",
        "http_access_ingress_4xx_min_rate",
        "http_access_route_baseline_rate_delta",
    )
    @classmethod
    def validate_http_access_rate(cls, v: float) -> float:
        if not 0 < v <= 1:
            raise ValueError("HTTP access rate thresholds must be in (0, 1]")
        return v

    @field_validator("http_access_route_baseline_rate_multiplier")
    @classmethod
    def validate_http_access_multiplier(cls, v: float) -> float:
        if v <= 1:
            raise ValueError("HTTP access baseline multiplier must be > 1")
        return v


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
