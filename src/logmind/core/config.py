"""
LogMind Core Configuration — Pydantic Settings

Supports both PostgreSQL and MySQL via DATABASE_URL.
All sensitive values loaded from environment variables.
"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent

class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────
    app_name: str = "logmind"
    app_env: Literal["development", "staging", "production"] = "development"
    debug: bool = True
    secret_key: str = "change-me-in-production"
    public_app_url: str = ""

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
    es_hosts: str = "http://localhost:9200"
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

    # ── OIDC SSO ─────────────────────────────────────────
    oidc_enabled: bool = False
    oidc_issuer: str = ""              # e.g. https://sso.example.com
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = ""        # e.g. https://logmind.example.com/api/v1/auth/oidc/callback
    oidc_scopes: str = "openid email profile"
    oidc_auto_register: bool = True    # Auto-create user on first OIDC login

    # ── Global Nginx / Ingress Access Patrol ─────────────
    # This patrol is intentionally independent from the business_line table.
    http_access_patrol_enabled: bool = False

    # ── Automated Security Probing & Block-Bypass Patrol ──
    security_patrol_enabled: bool = False
    security_patrol_p0_only: bool = True
    security_patrol_window_minutes: int = 5
    security_patrol_cooldown_minutes: int = 60
    security_patrol_webhook_url: str = ""
    security_patrol_allowlist_ips: str = ""
    security_patrol_financial_domains: str = ""
    security_patrol_internal_domains: str = ""
    security_patrol_trading_domains: str = ""
    security_patrol_ingress_domains: str = ""
    security_patrol_spa_fallback_domains: str = ""
    security_patrol_ignored_hosts: str = ""
    security_patrol_ingress_node_prefixes: str = "ingress"
    security_patrol_extra_sensitive_paths: str = ""
    security_patrol_extra_ingress_terms: str = ""
    security_patrol_trading_scraper_terms: str = ""
    security_patrol_ingress_index: str = "ingress-nginx-master-external-log*"
    security_patrol_nginx_index: str = "nginx-log-json*"
    # Optional JSON array of additional data-source patrol targets, e.g.:
    # [{"name":"cs","data_source_id":"...","index":"...","source":"ingress","webhook_url":"..."}]
    security_patrol_extra_sources: str = ""
    security_patrol_bruteforce_threshold: int = 50
    security_patrol_bruteforce_p0_threshold: int = 500
    security_patrol_exploit_threshold: int = 5
    security_patrol_financial_probe_threshold: int = 5
    security_patrol_financial_probe_p0_threshold: int = 30
    security_patrol_min_exposure_body_bytes: int = 128
    security_patrol_live_verify_enabled: bool = True
    security_patrol_financial_verify_400_threshold: int = 20
    security_patrol_financial_write_err_threshold: int = 10
    security_patrol_financial_write_hits_threshold: int = 50
    security_patrol_financial_callback_err_threshold: int = 10
    security_patrol_trading_scraper_p1_threshold: int = 300
    security_patrol_trading_scraper_p0_threshold: int = 1500
    http_access_notification_enabled: bool = False
    # WeCom is an interruption channel: keep ordinary P1 candidates in the
    # backend and notify only critical-role or clearly severe incidents.
    http_access_critical_notifications_only: bool = True
    http_access_recovery_notification_enabled: bool = False
    http_access_ai_enabled: bool = True
    http_access_indexes: str = (
        "nginx-log-json,ingress-nginx-master-external-log"
    )
    http_access_allowed_suffixes: str = ""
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
    # P1 risks are accumulated into a digest at most once per this interval.
    # P0 uses an independent short lease and remains real-time.
    http_access_notification_cooldown_minutes: int = 30
    http_access_repeat_notification_minutes: int = 240
    http_access_max_route_candidate_sites: int = 20
    # Nginx primarily fronts C# and static sites, so use a deliberately higher
    # 4xx threshold than Kubernetes Ingress/Java application interfaces.
    http_access_nginx_4xx_min_count: int = 100
    http_access_nginx_4xx_min_rate: float = 0.30
    http_access_ingress_4xx_min_count: int = 20
    http_access_ingress_4xx_min_rate: float = 0.10
    http_access_route_baseline_min_samples: int = 6
    http_access_route_baseline_min_days: int = 3
    http_access_route_baseline_rate_multiplier: float = 2.0
    http_access_route_baseline_rate_delta: float = 0.10
    # Latency must represent broad user impact, not one slow one-minute bucket.
    http_access_latency_nginx_min_p95_ms: int = 3000
    http_access_latency_ingress_min_p95_ms: int = 2500
    http_access_latency_min_success_count: int = 200
    http_access_latency_min_slow_count: int = 50
    http_access_latency_min_slow_rate: float = 0.10
    http_access_latency_severe_p95_ms: int = 10000
    http_access_latency_severe_min_slow_count: int = 20
    http_access_latency_confirm_windows: int = 4
    http_access_latency_general_min_p95_ms: int = 10000
    http_access_latency_general_min_slow_count: int = 100
    http_access_latency_general_min_slow_rate: float = 0.20
    http_access_run_history_limit: int = 288
    http_access_max_notification_sites: int = 5
    http_access_sample_size: int = 20
    http_access_repo_cache_dir: str = "/var/lib/logmind/repos"
    http_access_repo_sync_minutes: int = 30
    http_access_repo_shallow_depth: int = 200
    http_access_git_ca_file: str = ""
    http_access_source_to_ai_enabled: bool = False
    # ── HTTP Access Network Attack / Probe Detection ────
    http_access_attack_detection_enabled: bool = True
    http_access_attack_min_probe_hits: int = 30
    http_access_attack_min_unique_paths: int = 10
    http_access_attack_min_exploit_hits: int = 20
    http_access_attack_cc_ip_min_requests: int = 1500
    http_access_attack_cc_ip_share_threshold: float = 0.25
    http_access_attack_bruteforce_min_hits: int = 100
    http_access_attack_cooldown_minutes: int = 30
    http_access_attack_allowlist_ips: str = ""  # Comma-separated trusted IPs/CIDRs (e.g. "203.0.113.10,198.51.100.0/24")
    http_access_attack_cross_site_min_sites: int = 4
    http_access_attack_cross_site_min_probe_hits: int = 40
    http_access_attack_internal_host_prefixes: str = ""  # Comma-separated internal host prefixes (e.g. "interface.,internal.")
    http_access_attack_internal_min_hits: int = 20
    http_access_attack_internal_min_write_hits: int = 3
    http_access_attack_internal_baseline_days: int = 14
    http_access_attack_internal_baseline_min_days: int = 3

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

    # ── CI/CD Webhook ───────────────────────────────────────
    # HMAC-SHA256 secret for /api/v1/changes/webhook/{tenant_id}.
    # Production rejects unsigned CI webhook requests when this is empty.
    ci_webhook_secret: str = ""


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
    analysis_concrete_fault_enabled: bool = True
    analysis_concrete_fault_shadow: bool = False
    analysis_event_fingerprint_mode: Literal["shadow", "enabled"] = "shadow"
    analysis_patrol_overlap_minutes: int = 2
    analysis_patrol_max_catchup_minutes: int = 60
    pipeline_error_cooldown_minutes: int = 240
    analysis_fingerprint_enabled: bool = True
    analysis_fingerprint_ttl_hours: int = 6
    analysis_agent_max_steps: int = 2
    analysis_agent_enabled: bool = True
    analysis_min_notification_priority: str = "P0"

    # ── Tiered Fast Patrol & Two-Phase Flash Alert ──────
    analysis_fast_patrol_enabled: bool = True
    analysis_fast_patrol_interval_seconds: int = 60
    analysis_fast_patrol_min_weight: int = 8
    analysis_fast_patrol_window_minutes: int = 2
    analysis_flash_alert_enabled: bool = False
    analysis_flash_alert_core_only: bool = True
    analysis_flash_alert_cooldown_minutes: int = 15

    # ── Auto-Discovery ──────────────────────────────────
    auto_discover_enabled: bool = True
    auto_discover_index_prefix: str = "master-"
    auto_discover_interval_minutes: int = 30
    auto_discover_default_language: str = "java"
    auto_discover_default_severity: str = "error"

    # ── Adaptive Log Sampling ────────────────────────────
    analysis_sampling_default_budget: int = 150
    analysis_sampling_min_budget: int = 20
    analysis_sampling_max_budget: int = 300

    # ── Change-Point Detection ───────────────────────────
    analysis_changepoint_enabled: bool = True
    analysis_changepoint_threshold: float = 3.0   # Z-score threshold for spike detection
    analysis_changepoint_window_hours: int = 4     # Rolling baseline window

    # ── Semantic Dedup (Phase 3) ──────────────────────────
    analysis_semantic_dedup_enabled: bool = True
    analysis_semantic_dedup_threshold: float = 0.92
    analysis_semantic_dedup_ttl_hours: int = 168  # 7 days (was 24h)
    analysis_embedding_cache_ttl_seconds: int = 3600

    # ── Embedding API Retry Configuration ─────────────────
    embedding_retry_enabled: bool = True
    embedding_retry_max_attempts: int = 3
    embedding_retry_initial_wait: float = 1.0
    embedding_retry_max_wait: float = 10.0
    embedding_retry_multiplier: float = 2.0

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
        "analysis_patrol_overlap_minutes",
        "analysis_patrol_max_catchup_minutes",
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
        "http_access_latency_nginx_min_p95_ms",
        "http_access_latency_ingress_min_p95_ms",
        "http_access_latency_min_success_count",
        "http_access_latency_min_slow_count",
        "http_access_latency_severe_p95_ms",
        "http_access_latency_severe_min_slow_count",
        "http_access_latency_confirm_windows",
        "http_access_latency_general_min_p95_ms",
        "http_access_latency_general_min_slow_count",
        "http_access_run_history_limit",
        "http_access_max_notification_sites",
        "http_access_sample_size",
        "http_access_repo_sync_minutes",
        "http_access_repo_shallow_depth",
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
        "http_access_latency_min_slow_rate",
        "http_access_latency_general_min_slow_rate",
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

    @field_validator("secret_key", "jwt_secret_key", "encryption_key")
    @classmethod
    def reject_default_keys(cls, v: str, info) -> str:
        """Prevent production deployment with placeholder keys."""
        if (
            v.startswith(("change-me", "dev-"))
            and os.getenv("APP_ENV") == "production"
        ):
            raise ValueError(
                f"{info.field_name} must be changed from default value "
                f"in production! Current value starts with '{v[:12]}...'"
            )
        return v


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
