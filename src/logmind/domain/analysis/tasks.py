"""
Analysis Domain — Celery Async Tasks

Handles:
- Async log analysis execution (with AI toggle)
- AI-off mode: fetch + preprocess + direct webhook notification
- AI-on mode: full 8-stage pipeline
- Scheduled log patrol (cost-controlled)
- Old task cleanup
"""

import json
import re
from datetime import datetime, timedelta, timezone

from logmind.core.async_task import run_async
from logmind.core.celery_app import celery_app
from logmind.core.exceptions import AllProvidersFailedError, PipelineError
from logmind.core.logging import get_logger

# Severity → confidence mapping for self-learning storage
_SEVERITY_CONFIDENCE_MAP = {"critical": 0.95, "warning": 0.8, "info": 0.6}


def _compute_top_confidence(analysis_results: list[dict]) -> float:
    """Compute confidence score from the top severity in analysis results."""
    top_sev = max(
        (r.get("severity", "info") for r in analysis_results),
        key=lambda s: _SEVERITY_CONFIDENCE_MAP.get(s, 0.5),
        default="info",
    )
    return _SEVERITY_CONFIDENCE_MAP.get(top_sev, 0.7)

# Register Celery tasks defined in other modules so autodiscover picks them up
import logmind.domain.analysis.analysis_indexer  # noqa: F401 — registers index_analysis_result task

logger = get_logger(__name__)

_EMPTY_LOG_SUMMARY_MARKERS = (
    "(No logs found matching the query)",
    "... (truncated)",
    "... (更多日志请登录平台查看)",
    "... (middle events omitted) ...",
    "...(middle events omitted)...",
    "(middle events omitted)",
)
_SUMMARY_WORD_RE = re.compile(r"[A-Za-z\u4e00-\u9fff]{3,}")
_MAX_ALERT_ISSUE_CHARS = 350
_MAX_ALERT_LOCATION_SUMMARY_CHARS = 1600
_MAX_INCIDENT_LOCATION_SUMMARY_CHARS = 1200


@celery_app.task(
    bind=True,
    name="logmind.domain.analysis.tasks.run_analysis_task",
    max_retries=2,
    default_retry_delay=60,
    acks_late=True,
    soft_time_limit=300,  # 5 minutes — raises SoftTimeLimitExceeded
    time_limit=360,       # 6 minutes — hard kill
)
def run_analysis_task(self, task_id: str):
    """
    Async Celery task: Execute a log analysis pipeline.

    Time limits:
      - soft_time_limit=300s: raises SoftTimeLimitExceeded, allowing graceful cleanup
      - time_limit=360s: hard kill if soft limit handler hangs
    """
    from celery.exceptions import SoftTimeLimitExceeded

    logger.info("celery_task_started", task_id=task_id)
    try:
        run_async(_execute_analysis(task_id))
    except SoftTimeLimitExceeded:
        logger.error("celery_task_timeout", task_id=task_id)
        # Mark task as failed in DB
        run_async(_mark_task_timeout(task_id))
    except Exception as exc:
        if _is_retryable_analysis_error(exc):
            max_retries = getattr(self, "max_retries", 2)
            if self.request.retries >= max_retries:
                logger.error(
                    "analysis_task_retry_exhausted",
                    task_id=task_id,
                    retries=self.request.retries,
                    error=str(exc),
                )
                run_async(_mark_task_failed(task_id, str(exc)))
                raise

            logger.warning(
                "analysis_task_retrying",
                task_id=task_id,
                retry=self.request.retries + 1,
                error=str(exc),
            )
            raise self.retry(exc=exc)
        raise


# ── Cost Estimation ──────────────────────────────────────

@celery_app.task(name="logmind.domain.analysis.tasks.retry_analysis_notifications")
def retry_analysis_notifications():
    run_async(_retry_analysis_notifications())


async def _retry_analysis_notifications():
    from sqlalchemy import select
    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import LogAnalysisTask
    async with get_db_context() as session:
        ids = list((await session.scalars(select(LogAnalysisTask.id).where(
            LogAnalysisTask.status == "notification_pending",
        ).order_by(LogAnalysisTask.updated_at).limit(100))).all())
    for task_id in ids:
        retry_analysis_notification.delay(task_id)


@celery_app.task(name="logmind.domain.analysis.tasks.retry_analysis_notification", soft_time_limit=300, time_limit=360)
def retry_analysis_notification(task_id):
    from logmind.domain.analysis.delivery import deliver
    try:
        run_async(deliver(task_id))
    except Exception as exc:
        logger.warning("notification_retry_failed", task_id=task_id, error=type(exc).__name__)


# Per-1K-token pricing (USD). Keyed by model name prefix.
# Conservative estimates; update when provider pricing changes.
_MODEL_PRICING: dict[str, dict[str, float]] = {
    "gpt-4o":       {"input": 0.005,  "output": 0.015},
    "gpt-4":        {"input": 0.03,   "output": 0.06},
    "gpt-3.5":      {"input": 0.0005, "output": 0.0015},
    "claude-3-opus": {"input": 0.015, "output": 0.075},
    "claude-3-sonnet": {"input": 0.003, "output": 0.015},
    "claude-3-haiku": {"input": 0.00025, "output": 0.00125},
    "deepseek":     {"input": 0.0014, "output": 0.0028},
    "gemini":       {"input": 0.0005, "output": 0.0015},
    "qwen":         {"input": 0.002,  "output": 0.006},
}
_DEFAULT_PRICE = {"input": 0.002, "output": 0.006}  # Fallback


def _estimate_cost_usd(token_usage, provider_config_id: str = "") -> float:
    """
    Estimate API cost in USD from token usage.

    Attempts to load the model name from provider_config_id to match pricing.
    Falls back to default rate. Returns 0.0 on any error (never crashes).
    """
    if not token_usage:
        return 0.0
    try:
        model_name = ""
        if provider_config_id:
            try:
                from logmind.domain.provider.manager import provider_manager
                entry = provider_manager._cache.get(provider_config_id)
                if entry:
                    model_name = entry.config.default_model.lower()
            except Exception:
                pass

        # Find matching price tier
        pricing = _DEFAULT_PRICE
        for prefix, rates in _MODEL_PRICING.items():
            if prefix in model_name:
                pricing = rates
                break

        cost = (
            (token_usage.prompt_tokens / 1000.0) * pricing["input"]
            + (token_usage.completion_tokens / 1000.0) * pricing["output"]
        )
        return round(cost, 6)
    except Exception:
        return 0.0


def _normalize_error_summary(summary: str) -> str:
    """Strip placeholder markers and whitespace from direct-log alert summaries."""
    normalized = (summary or "").strip()
    for marker in _EMPTY_LOG_SUMMARY_MARKERS:
        normalized = normalized.replace(marker, "")
    return normalized.strip()


def _is_meaningful_error_summary(summary: str) -> bool:
    """Reject empty or obviously truncated summary fragments."""
    normalized = _normalize_error_summary(summary)
    if not normalized:
        return False
    if len(normalized) < 24:
        return False
    if normalized.endswith(":") and len(normalized) < 80:
        return False
    return bool(_SUMMARY_WORD_RE.search(normalized))


_LOG_CONTEXT_PREFIX_RE = re.compile(
    r"^\[[^\]]+\]\s*\[(DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\](?:\s*\[[^\]]+\])*\s*"
)
_THREAD_TRACE_PREFIX_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+)?(?:\[[^\]]+\]\s*){1,3}(?:DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)?\s*"
)


def _clean_error_summary_line(line: str) -> str:
    """Clean redundant metadata from a log line for cleaner alert readability."""
    cleaned = line.strip()
    # Strip LogMind preprocessed prefix: [ts] [LEVEL] [context] [occurrences]
    cleaned = _LOG_CONTEXT_PREFIX_RE.sub("", cleaned)
    # Strip inner thread/trace/timestamp prefix if present
    cleaned = _THREAD_TRACE_PREFIX_RE.sub("", cleaned)
    return cleaned.strip() or line.strip()


def _extract_raw_message_key(line: str) -> str:
    """Extract a key for deduplicating identical log messages."""
    cleaned = _strip_volatile_log_context(_clean_error_summary_line(line))
    return _UUID_RE.sub("{uuid}", cleaned)


_CALL_SITE_EXTRACT_RE = re.compile(
    r"\b((?:[a-zA-Z_][a-zA-Z0-9_]*\.)+[a-zA-Z_][a-zA-Z0-9_$]+)"
    r"(?:\s*\[([a-zA-Z0-9_$.]+)(?::\d+)?\])?\s*[-–:]\s*(.*)$"
)
_GO_CALL_SITE_EXTRACT_RE = re.compile(
    r"(?:^|\s)(?:[\w./-]+\.)\(\*?([A-Za-z_][A-Za-z0-9_]*)\)\s*"
    r"\[([A-Za-z_][A-Za-z0-9_]*):(\d+)\]\s*[-–:]\s*(.*)$"
)
_VOLATILE_LOG_CONTEXT_RE = re.compile(
    r"\[(?=[^\]]*(?:request_?id|trace_?id|span_?id|correlation_?id))[^\]]*\]\s*",
    re.IGNORECASE,
)
_VOLATILE_ID_RE = re.compile(
    r"\b(?:request_?id|trace_?id|span_?id|correlation_?id)\s*[:=]\s*"
    r"[A-Za-z0-9._:-]+",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_HIGH_CONFIDENCE_FALLBACK_FAULT_RE = re.compile(
    r"(?:\b(?:exception|error|panic|fatal|deadlock|outofmemory|oom)\b|"
    r"\b(?:timed?\s*out|timeout|connection\s+(?:refused|reset)|"
    r"broken\s+pipe|no\s+route\s+to\s+host|unknown\s+host)\b|"
    r"\b(?:sqlstate|redisconnectionexception|jedisexception)\b|"
    r"\b(?:failed\s+to|failure|upload\s+failed)\b|"
    r"\bHTTP/\d(?:\.\d)?\s+5\d{2}\b|"
    r'"(?:status|statusCode|code)"\s*:\s*5\d{2}\b|'
    r"(?:Caused by:|Traceback \(most recent|\.cs:line\s+\d+|\.java:\d+))",
    re.IGNORECASE,
)


def _strip_volatile_log_context(text: str) -> str:
    from logmind.domain.analysis.sensitive_masker import mask_sensitive

    cleaned = _VOLATILE_LOG_CONTEXT_RE.sub("", text or "")
    cleaned = _VOLATILE_ID_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,-;")
    return mask_sensitive(cleaned)


def _format_clean_summary_item(cleaned: str) -> str:
    """Format a log line into a readable, concise summary item without deep framework dump."""
    go_match = _GO_CALL_SITE_EXTRACT_RE.search(cleaned)
    if go_match:
        receiver, method, line, msg = go_match.groups()
        message = _compact_text(_strip_volatile_log_context(msg), 180)
        return f"{receiver}.{method}:{line} - {message}"
    m = _CALL_SITE_EXTRACT_RE.search(cleaned)
    if m:
        cls, method, msg = m.groups()
        loc = f"{cls}.{method}" if method and not method.startswith(cls) else (method or cls)
        # Keep enough of the actual message after volatile request metadata.
        msg_compact = _compact_text(_strip_volatile_log_context(msg), 180)
        return f"{loc} - {msg_compact}"
    return _compact_text(_strip_volatile_log_context(cleaned), 220)


def _clean_error_summary(summary: str, max_lines: int = 5) -> str:
    """
    Clean, deduplicate, and limit direct error log summary lines.

    Strips redundant framework tags, extracts concise caller locations,
    and aggregates repeating log messages with occurrence counts.
    """
    lines = [line.strip() for line in (summary or "").split("\n") if line.strip()]
    if not lines:
        return ""

    # Count occurrences and keep order
    seen: dict[str, dict] = {}
    for line in lines:
        cleaned = _clean_error_summary_line(line)
        if not cleaned:
            continue
        key = _extract_raw_message_key(cleaned)
        if key in seen:
            seen[key]["count"] += 1
        else:
            seen[key] = {"line": line, "cleaned": cleaned, "count": 1}

    result_lines = []
    for item in list(seen.values())[:max_lines]:
        cleaned = item["cleaned"]
        count = item["count"]
        formatted = _format_clean_summary_item(cleaned)
        if count > 1:
            result_lines.append(f"• (重复 {count} 次) {formatted}")
        else:
            result_lines.append(f"• {formatted}")

    omitted = len(lines) - sum(item["count"] for item in list(seen.values())[:max_lines])
    if omitted > 0 or len(seen) > max_lines:
        result_lines.append(f"... (其余 {max(omitted, 1)} 条相似/省略日志请登录平台查看)")

    return "\n".join(result_lines)


def _filter_direct_notification_noise(summary: str) -> tuple[str, int]:
    """Remove known non-fault business lines before sending direct log alerts."""
    from logmind.domain.log.business_noise import classify_line

    kept_lines: list[str] = []
    filtered_count = 0

    for line in (summary or "").split("\n"):
        stripped = line.strip()
        if not stripped:
            continue

        is_noise, _ = classify_line(stripped)
        if is_noise:
            filtered_count += 1
            continue

        kept_lines.append(line)

    return "\n".join(kept_lines).strip(), filtered_count


def _contains_high_confidence_fallback_fault(summary: str) -> bool:
    """Only page on deterministic system-fault evidence when AI is unavailable."""
    return bool(_HIGH_CONFIDENCE_FALLBACK_FAULT_RE.search(summary or ""))



def _is_retryable_analysis_error(exc: Exception) -> bool:
    """Return True for transient connection or transport failures."""
    from elastic_transport import ConnectionError as ESConnectionError
    from elastic_transport import ConnectionTimeout as ESConnectionTimeout
    from elastic_transport import TransportError as ESTransportError
    from sqlalchemy.exc import DBAPIError, OperationalError

    retryable_types = (
        ConnectionResetError,
        ConnectionError,
        TimeoutError,
        OSError,
        DBAPIError,
        OperationalError,
        ESConnectionError,
        ESConnectionTimeout,
        ESTransportError,
    )

    seen: set[int] = set()
    current: BaseException | None = exc
    while current and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, retryable_types):
            return True
        if isinstance(current, PipelineError):
            detail = getattr(current, "detail", {}) or {}
            error_text = str(detail.get("error", "")).lower()
            if any(
                marker in error_text
                for marker in (
                    "connection reset by peer",
                    "connection timed out",
                    "timed out",
                    "temporarily unavailable",
                    "server disconnected",
                )
            ):
                return True
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return False


def _compact_text(text: str, max_chars: int) -> str:
    """Collapse markdown-ish text into one line and trim to a notification-safe size."""
    compacted = re.sub(r"\s+", " ", (text or "").strip())
    if len(compacted) <= max_chars:
        return compacted
    return compacted[: max_chars - 1].rstrip() + "…"


def _normalize_alert_text_for_compare(text: str) -> str:
    cleaned = re.sub(r"[（(]\s*评分\s*\d+%?\s*[)）]\s*$", "", (text or "").strip())
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", cleaned.lower())


def _is_redundant_alert_text(candidate: str, reference: str) -> bool:
    candidate_norm = _normalize_alert_text_for_compare(candidate)
    reference_norm = _normalize_alert_text_for_compare(reference)
    if not candidate_norm or not reference_norm:
        return False
    if candidate_norm == reference_norm:
        return True

    shorter, longer = sorted((candidate_norm, reference_norm), key=len)
    if len(shorter) >= 40 and shorter in longer:
        return True
    # Independently truncated issue/cause strings often share the same opening.
    from os.path import commonprefix
    shared = len(commonprefix((shorter, longer)))
    if shared >= 80 and shared >= len(shorter) * 0.5:
        return True
    # Near-duplicate issue & cause sentences (e.g. only 1 extra clause + trailing "(评分 79%)")
    if len(shorter) >= 20:
        from difflib import SequenceMatcher
        if SequenceMatcher(None, shorter, longer).ratio() >= 0.72:
            return True
    return False


def _analysis_entry_text(task_id: str) -> str:
    """Return a human-facing analysis entry link, or a task id when no public URL exists."""
    try:
        from logmind.core.config import get_settings

        base_url = (get_settings().public_app_url or "").strip().rstrip("/")
    except Exception:
        base_url = ""
    if base_url:
        return f"{base_url}/analysis/{task_id}"
    return f"任务 {task_id}"


def _format_evidence_item(item: dict) -> str:
    kind = item.get("kind", "")
    if kind == "log_sample":
        refs = [str(ref)[:120] for ref in item.get("log_refs", []) if ref][:3]
        if refs:
            return f"日志引用: {', '.join(refs)}"
    if kind == "change_point":
        return _compact_text(f"错误率变点: {item.get('detail', '')}", 180)
    if kind == "cross_service":
        service = item.get("service") or item.get("title") or "关联服务"
        return _compact_text(f"跨服务: {service} - {item.get('detail', '')}", 180)
    if kind == "regression":
        return _compact_text(f"回归: {item.get('detail', '')}", 180)
    if kind == "history_match":
        return _compact_text(f"历史命中: {item.get('detail', '')}", 180)
    title = item.get("title") or kind or "证据"
    detail = item.get("detail") or ""
    return _compact_text(f"{title}: {detail}", 180)


_LOCATION_CALL_RE = re.compile(
    r"\b((?:[a-zA-Z_][a-zA-Z0-9_]*\.)+[a-zA-Z_][a-zA-Z0-9_$]+(?:\.[a-zA-Z_][a-zA-Z0-9_$]+)?)\b"
)


def _extract_suspect_location(*texts: str) -> str:
    """Extract code location (class, method, package or service) from texts."""
    for text in texts:
        if not text:
            continue
        for match in _LOCATION_CALL_RE.finditer(text):
            candidate = match.group(1).strip()
            # Ignore standard Java exception class names if they aren't locations
            if candidate.endswith(("Exception", "Error")) and candidate.startswith(("java.lang.", "System.")):
                continue
            return candidate
    return ""


def _extract_compact_issue(content: str, max_chars: int = 350) -> str:
    """Extract the core issue sentence(s), discarding meta or speculative commentary."""
    text = (content or "").strip()
    sentences = re.split(r"(?<=[。；;！？\n])\s*", text)
    # Filter out pure meta-commentary, speculative non-evidence, or telemetry noise
    meaningful: list[str] = []
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if re.search(r"历史相似事件|向量服务|统计错误率|仅凭当前.*无法确认|服务健康数据", s):
            continue
        meaningful.append(s)

    if not meaningful:
        meaningful = [s for s in sentences if s.strip()]

    # If the text has concrete exceptions or call sites, ensure they are prioritized
    exception_sentences = [
        s for s in meaningful
        if _LOCATION_CALL_RE.search(s) or re.search(r"Exception|Error|超时|失败", s)
    ]

    kept: list[str] = []
    curr_len = 0
    # Include first overview sentence if not already in exception_sentences
    if meaningful and (not exception_sentences or meaningful[0] not in exception_sentences):
        kept.append(meaningful[0])
        curr_len += len(meaningful[0])

    candidates = exception_sentences if exception_sentences else meaningful
    for s in candidates:
        if s in kept:
            continue
        if curr_len + len(s) > max_chars and kept:
            break
        kept.append(s)
        curr_len += len(s)

    res = "".join(kept) if kept else text
    if len(res) > max_chars:
        res = res[:max_chars - 1].rstrip() + "…"
    return res


def _build_alert_location_summary(
    ctx,
    alert: dict,
    *,
    priority_label: str,
    issue_label: str,
    reason: str,
) -> str:
    """
    Build a short operator-facing summary for chat/webhook alerts.

    The full AI analysis remains in the task detail page; this message only keeps
    the key facts needed for first-response triage:
    - 问题: 核心现象 (<=160字)
    - 疑似原因: 根因概要
    - 位置: 涉及类/方法/服务 (如有)
    - 证据: 关键事实
    - 下一步: 验证动作
    - 分析入口
    """
    from logmind.domain.analysis.downstream import (
        extract_downstream_failures,
        format_downstream_alert_line,
    )
    from logmind.domain.analysis.evidence import build_root_cause_evidence, parse_json_object
    from logmind.domain.analysis.stages.result_parse import (
        _sanitize_negative_boilerplate,
    )

    safe_alert = dict(alert)
    safe_alert["content"] = _sanitize_negative_boilerplate(
        str(alert.get("content", ""))
    )
    raw_content = safe_alert["content"]
    if not raw_content:
        raw_content = "检测到日志异常，请查看分析详情。"
        safe_alert["content"] = raw_content

    # Extract structured data if available
    structured = parse_json_object(alert.get("structured_data", "{}"))
    root_service = str(structured.get("root_service") or structured.get("service") or "").strip()

    summary = build_root_cause_evidence([safe_alert])
    candidates = summary.get("candidates", [])
    evidence = summary.get("evidence", [])
    verifications = summary.get("next_verifications", [])

    service = root_service
    if candidates:
        top = candidates[0]
        if not service:
            service = top.get("service") or ""
        cause_text = top.get("reason") or top.get("title") or raw_content
        score = top.get("score")
        score_text = f" (评分 {float(score) * 100:.0f}%)" if isinstance(score, (int, float)) else ""
        cause = _compact_text(
            f"{service} - {cause_text}{score_text}" if service else f"{cause_text}{score_text}",
            220,
        )
        candidate_steps = top.get("next_verifications") or []
        if not verifications and isinstance(candidate_steps, list):
            verifications = candidate_steps
    else:
        cause = _compact_text(raw_content or "待进一步确认", 220)

    # Extract location (from root_service, candidates, or call sites in text/logs)
    location = service
    if not location or location in (ctx.business_line_name, getattr(ctx, "domain", "")):
        extracted_loc = _extract_suspect_location(
            raw_content,
            cause,
            getattr(ctx, "processed_logs", ""),
        )
        if extracted_loc:
            location = extracted_loc

    # Compact content
    content = _extract_compact_issue(raw_content, _MAX_ALERT_ISSUE_CHARS)

    # Extract downstream dependency failures for clear root-cause attribution
    meta = getattr(ctx, "log_metadata", None) or {}
    downstream_targets = meta.get("downstream_targets") or []
    if not downstream_targets:
        downstream_targets = extract_downstream_failures(
            f"{raw_content}\n{getattr(ctx, 'processed_logs', '')}",
            max_items=3,
            exclude_hosts=[
                getattr(ctx, "domain", "") or "",
                getattr(ctx, "es_index_pattern", "") or "",
            ],
        )
    downstream_line = format_downstream_alert_line(downstream_targets)
    downstream_correlated = meta.get("downstream_correlated_summary") or []

    evidence_lines: list[str] = []
    for ds in downstream_correlated[:2]:
        ds_name = str(ds.get("service_name") or "").strip()
        ds_hint = str(ds.get("hint") or "").strip()
        ds_cnt = ds.get("error_count")
        if ds_name and ds_hint:
            cnt_text = f" ({ds_cnt}条)" if ds_cnt else ""
            rendered_ds = f"下游异常({ds_name}){cnt_text}: {ds_hint[:120]}"
            if rendered_ds not in evidence_lines:
                evidence_lines.append(rendered_ds)

    for item in evidence:
        rendered = _format_evidence_item(item)
        detail = str(item.get("detail") or "")
        if (
            _is_redundant_alert_text(rendered, content)
            or _is_redundant_alert_text(rendered, cause)
            or _is_redundant_alert_text(detail, content)
            or _is_redundant_alert_text(detail, cause)
        ):
            continue
        if rendered and rendered not in evidence_lines:
            evidence_lines.append(rendered)
        if len(evidence_lines) >= 3:
            break
    if not evidence_lines:
        raw_refs = alert.get("source_log_refs", "[]")
        try:
            parsed_refs = json.loads(raw_refs) if isinstance(raw_refs, str) else raw_refs
        except Exception:
            parsed_refs = []
        refs = [str(ref)[:120] for ref in parsed_refs if ref][:3] if isinstance(parsed_refs, list) else []
        if refs:
            evidence_lines.append(f"日志引用: {', '.join(refs)}")
        elif getattr(ctx, "error_signature", None) and len(ctx.error_signature) >= 10:
            evidence_lines.append(f"错误特征: {ctx.error_signature[:160]}")

    verification_lines = [_compact_text(str(step), 140) for step in verifications if step][:2]

    lines = [
        f"{priority_label} {issue_label}".rstrip(),
        f"问题: {content}",
    ]
    if not _is_redundant_alert_text(cause, content):
        lines.append(f"疑似原因: {cause}")
    if location and location not in (ctx.business_line_name, ""):
        lines.append(f"位置: {location}")
    if downstream_line:
        lines.append(f"下游依赖: {downstream_line}")
    if evidence_lines:
        lines.extend([
            "证据:",
            *[f"- {line}" for line in evidence_lines],
        ])
    if reason:
        lines.append(f"通知原因: {reason}")
    lines.append(f"分析入口: {_analysis_entry_text(ctx.task_id)}")

    notification = "\n".join(lines)
    if len(notification) <= _MAX_ALERT_LOCATION_SUMMARY_CHARS:
        return notification
    return notification[: _MAX_ALERT_LOCATION_SUMMARY_CHARS - 1].rstrip() + "…"


async def _execute_analysis(task_id: str):
    """
    Run the analysis pipeline for a given task.

    Two modes based on BusinessLine.ai_enabled:
      - ai_enabled=True:  Full 8-stage pipeline (Fetch → AI → Alert → Persist)
      - ai_enabled=False: Lightweight mode (Fetch → Preprocess → Webhook)
    """
    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import LogAnalysisTask
    from logmind.domain.analysis.pipeline import (
        AnalysisPipeline,
        PipelineContext,
    )
    from logmind.domain.analysis.stages import (
        BusinessNoiseFilterStage,
        ChangePointDetectionStage,
        CrossServiceCorrelationStage,
        KnowledgeRetrievalStage,
        LogFetchStage,
        LogPreprocessStage,
        LogQualityFilterStage,
        PersistStage,
        PriorityDecisionStage,
        PromptBuildStage,
        ResultParseStage,
    )
    from logmind.domain.analysis.agent_stage import AgentInferenceStage
    from logmind.domain.analysis.baseline_stage import ErrorBaselineStage
    from logmind.domain.analysis.fingerprint_stage import ErrorFingerprintStage
    from logmind.domain.analysis.semantic_dedup import SemanticDedupStage
    from logmind.domain.log.service import log_service
    from logmind.domain.prompt.engine import prompt_engine
    from logmind.domain.prompt.models import PromptTemplate
    from logmind.domain.provider.manager import provider_manager
    from logmind.domain.tenant.models import BusinessLine
    from logmind.shared.base_repository import BaseRepository

    prompt_repo = BaseRepository(PromptTemplate)

    async with get_db_context() as session:
        # 1. Load task
        task = await session.get(LogAnalysisTask, task_id)
        if not task:
            logger.error("task_not_found", task_id=task_id)
            return

        delivery_state = json.loads(task.query_params or "{}").get("delivery", {}).get("state")
        if delivery_state:
            from logmind.domain.analysis.delivery import deliver
            await deliver(task_id)
            return

        task.status = "running"
        task.started_at = datetime.now(timezone.utc)
        await session.flush()

        # 2. Load business line
        biz = await session.get(BusinessLine, task.business_line_id)
        if not biz or not biz.is_active:
            task.status = "failed"
            task.error_message = "Business line not found or inactive"
            task.completed_at = datetime.now(timezone.utc)
            await session.flush()
            return

        # Snapshot business line config
        ai_enabled = biz.ai_enabled
        webhook_url = biz.webhook_url or ""
        biz_name = biz.name
        biz_language = biz.language

    # 3. Build pipeline — dynamically based on ai_enabled
    if ai_enabled:
        # Full AI pipeline with quality filter + fingerprint dedup + semantic dedup
        stages = [
            LogFetchStage(log_service),
            LogPreprocessStage(),
            LogQualityFilterStage(),            # Layer 0: Smart quality filter
            BusinessNoiseFilterStage(),          # Layer 0.5: Business noise recognition
            ErrorBaselineStage(log_service),     # Historical baseline for frequency scoring
            ChangePointDetectionStage(log_service), # Error rate spike detection
            ErrorFingerprintStage(),             # Layer 1: Fast MD5 dedup
            SemanticDedupStage(),                # Layer 2: Vector semantic dedup
            CrossServiceCorrelationStage(log_service),  # Cross-service root cause correlation
            KnowledgeRetrievalStage(),           # Deterministic tenant knowledge preload
            PromptBuildStage(prompt_engine, prompt_repo),
            AgentInferenceStage(provider_manager),
            ResultParseStage(),
            PriorityDecisionStage(),             # P0/P1/P2 priority decision
            PersistStage(),
        ]
    else:
        # Lightweight: only fetch and preprocess (no AI, no persist)
        stages = [
            LogFetchStage(log_service),
            LogPreprocessStage(),
            LogQualityFilterStage(),            # Smart quality filter for AI-off mode too
            BusinessNoiseFilterStage(),          # Business noise recognition for AI-off mode too
        ]

    pipeline = AnalysisPipeline(stages=stages)

    # 4. Build context
    query_params = {}
    try:
        query_params = json.loads(task.query_params)
    except Exception:
        pass
    full_log_analysis = bool(query_params.get("full_log_analysis", False))
    severity_override = query_params.get("severity")

    biz_default_filters: dict = {}
    raw_biz_df = getattr(biz, "default_filters", None)
    if isinstance(raw_biz_df, dict):
        biz_default_filters = dict(raw_biz_df)
    elif isinstance(raw_biz_df, str) and raw_biz_df.strip():
        try:
            parsed_df = json.loads(raw_biz_df)
            if isinstance(parsed_df, dict):
                biz_default_filters = parsed_df
        except Exception:
            biz_default_filters = {}
    merged_extra_filters = {
        **biz_default_filters,
        **(query_params.get("extra_filters") or {}),
    }

    ctx = PipelineContext(
        tenant_id=task.tenant_id,
        task_id=task_id,
        business_line_id=task.business_line_id,
        business_line_name=biz_name,
        es_index_pattern=biz.es_index_pattern,
        data_source_id=getattr(biz, "data_source_id", None),
        severity_threshold=(
            None
            if full_log_analysis
            else (severity_override or biz.severity_threshold)
        ),
        full_log_analysis=full_log_analysis,
        language=biz_language,
        time_from=task.time_from,
        time_to=task.time_to,
        query=query_params.get("query", ""),
        extra_filters=merged_extra_filters,
        provider_config_id=task.provider_config_id or "",
        prompt_template_id=task.prompt_template_id or "",
        # Priority Decision Engine config from BusinessLine
        business_weight=biz.business_weight,
        is_core_path=biz.is_core_path,
        estimated_dau=biz.estimated_dau,
        night_policy=biz.night_policy,
        night_hours=biz.night_hours,
        min_notify_priority=biz.min_notify_priority,
        # Cross-service correlation config
        related_services=json.loads(biz.related_services) if biz.related_services else {},
    )
    ctx.log_metadata["patrol"] = query_params.get("patrol", {})

    # 5. Execute pipeline
    from logmind.core.elasticsearch import close_celery_es_client
    try:
        ctx = await pipeline.run(ctx)

        # Check if log quality filter + business noise filter removed ALL logs
        if (
            ctx.log_count == 0
            or not ctx.processed_logs.strip()
            or ctx.processed_logs == "(No logs found matching the query)"
        ):
            quality_filtered = ctx.log_metadata.get("quality_filtered", 0)
            noise_filtered = ctx.log_metadata.get("business_noise_filtered", 0)
            noise_categories = ctx.log_metadata.get("business_noise_categories", {})
            logger.info(
                "task_skipped_all_filtered",
                task_id=task_id,
                quality_filtered=quality_filtered,
                noise_filtered=noise_filtered,
                noise_categories=noise_categories,
            )

            # Build descriptive skip message
            skip_parts = []
            if quality_filtered > 0:
                skip_parts.append(f"{quality_filtered} 条 INFO/DEBUG 噪声")
            if noise_filtered > 0:
                cat_desc = ", ".join(
                    f"{cat}({cnt}条)" for cat, cnt in noise_categories.items()
                ) if noise_categories else ""
                skip_parts.append(
                    f"{noise_filtered} 条业务流程日志"
                    + (f"（{cat_desc}）" if cat_desc else "")
                )
            skip_reason = "、".join(skip_parts) if skip_parts else "全部日志"

            async with get_db_context() as session:
                task = await session.get(LogAnalysisTask, task_id)
                task.status = "completed"
                task.log_count = 0
                task.token_usage = 0
                task.completed_at = datetime.now(timezone.utc)
                task.error_message = f"跳过分析: {skip_reason}经过滤后无需处理"
                task.stage_metrics = json.dumps(ctx.stage_metrics, ensure_ascii=False)
                await session.flush()
            return  # No real errors, no notification

        # Check if fingerprint stage filtered out ALL logs (no new errors)
        fingerprint_new = ctx.log_metadata.get("fingerprint_new")
        if ai_enabled and fingerprint_new is not None and fingerprint_new == 0:
            # All errors were previously analyzed — skip notification
            logger.info(
                "task_skipped_all_fingerprinted",
                task_id=task_id,
                filtered=ctx.log_metadata.get("fingerprint_filtered", 0),
            )
            async with get_db_context() as session:
                task = await session.get(LogAnalysisTask, task_id)
                task.status = "completed"
                task.log_count = ctx.log_count
                task.token_usage = 0
                task.completed_at = datetime.now(timezone.utc)
                task.error_message = (
                    f"跳过分析: 全部 {ctx.log_metadata.get('fingerprint_filtered', 0)} 条错误"
                    f"已在近期分析过（指纹去重）"
                )
                task.stage_metrics = json.dumps(ctx.stage_metrics, ensure_ascii=False)
                await session.flush()
            return  # No notification needed

        if ai_enabled:
            # ── AI mode: update task + send AI alert ──────
            async with get_db_context() as session:
                task = await session.get(LogAnalysisTask, task_id)
                task.status = "completed"
                task.log_count = ctx.log_count
                task.token_usage = ctx.token_usage.total_tokens if ctx.token_usage else 0
                task.cost_usd = _estimate_cost_usd(
                    ctx.token_usage, ctx.provider_config_id
                ) if ctx.token_usage else 0.0
                task.provider_config_id = ctx.provider_config_id
                task.prompt_template_id = ctx.prompt_template_id
                task.completed_at = datetime.now(timezone.utc)
                task.stage_metrics = json.dumps(ctx.stage_metrics, ensure_ascii=False)
                if ctx.errors:
                    task.error_message = "; ".join(ctx.errors)

                # Persist Agent tool call chain
                if ctx.tool_call_records:
                    from logmind.domain.analysis.models import AgentToolCall
                    for rec in ctx.tool_call_records:
                        session.add(AgentToolCall(
                            task_id=task_id,
                            step=rec["step"],
                            tool_name=rec["tool_name"],
                            arguments=rec["arguments"],
                            result_preview=rec["result_preview"],
                            result_length=rec["result_length"],
                            duration_ms=rec["duration_ms"],
                            success=rec["success"],
                        ))

                await session.flush()

            # Fire alerts based on priority decision
            priority = ctx.priority_decision.get("priority", "P1")
            should_notify = ctx.priority_decision.get("should_notify", True)
            delay_morning = ctx.priority_decision.get("delay_until_morning", False)
            reason = ctx.priority_decision.get("reason", "")

            from logmind.domain.analysis.delivery import save_checkpoint, deliver
            if ctx.log_metadata.get("patrol", {}).get("shadow"):
                await save_checkpoint(ctx, "shadow")
            elif should_notify and ctx.alerts_fired:
                logger.info(
                    "sending_priority_alert",
                    priority=priority,
                    reason=reason,
                    task_id=ctx.task_id,
                )
                await save_checkpoint(ctx, "pending")
                try:
                    await deliver(task_id)
                except Exception as exc:
                    # Pending data is durable; Beat retries without rerunning AI.
                    logger.warning("notification_pending_retry", task_id=task_id, error=type(exc).__name__)
            elif delay_morning:
                await save_checkpoint(ctx, "deferred")
                logger.info(
                    "alert_delayed_to_morning",
                    priority=priority,
                    reason=reason,
                    task_id=ctx.task_id,
                )
                # P1/P2 at night — stored for morning digest
            else:
                await save_checkpoint(ctx, "suppressed")
                logger.info(
                    "alert_suppressed",
                    priority=priority,
                    reason=reason,
                    task_id=ctx.task_id,
                )

            # Self-learning hooks (non-critical, fire-and-forget)
            if not ctx.log_metadata.get("patrol", {}).get("shadow"):
                await _run_learning_hooks(ctx, task_id)
        else:
            # ── AI-off mode: send direct error notification ──
            async with get_db_context() as session:
                task = await session.get(LogAnalysisTask, task_id)
                task.status = "completed"
                task.log_count = ctx.log_count
                task.token_usage = 0  # No AI used
                task.completed_at = datetime.now(timezone.utc)
                task.stage_metrics = json.dumps(ctx.stage_metrics, ensure_ascii=False)
                await session.flush()

            # Send direct webhook notification if errors found
            if ctx.log_metadata.get("patrol", {}).get("shadow"):
                from logmind.domain.analysis.delivery import save_checkpoint
                await save_checkpoint(ctx, "shadow")
            elif ctx.log_count > 0:
                await _send_error_log_notification(
                    ctx,
                    webhook_url,
                    analysis_mode="disabled",
                )

    except Exception as e:
        logger.error("pipeline_failed", task_id=task_id, error=str(e))

        if _is_retryable_analysis_error(e):
            logger.warning(
                "pipeline_failed_retryable",
                task_id=task_id,
                error=str(e),
            )
            raise

        async with get_db_context() as session:
            task = await session.get(LogAnalysisTask, task_id)
            task.status = "failed"
            task.error_message = str(e)
            task.completed_at = datetime.now(timezone.utc)
            # Persist whatever stage metrics we collected before failure
            task.stage_metrics = json.dumps(ctx.stage_metrics, ensure_ascii=False)
            await session.flush()

        # If AI was enabled but pipeline failed, notify the AI/pipeline fault first.
        if ai_enabled and not ctx.log_metadata.get("patrol", {}).get("shadow"):
            await _send_pipeline_error_notification(ctx, str(e), webhook_url)
            await _maybe_send_plain_error_fallback(ctx, e, webhook_url)
    finally:
        await close_celery_es_client()


async def _run_learning_hooks(ctx, task_id: str):
    """
    Post-analysis self-learning hooks (non-critical).

    Handles:
      - Vector index write-back (for future semantic dedup)
      - Error signal storage (for quality filter evolution)
      - Experience rule storage (for prompt evolution)
      - Profile cache invalidation
    """
    # Hook 1: Index only evidence-backed conclusions into the vector store.
    # Recording info summaries or non-alertable negative prose pollutes semantic
    # memory and can cause a later real incident to reuse "未发现..." as a root cause.
    actionable_results = [
        result
        for result in ctx.analysis_results
        if result.get("alertable") is True
        and result.get("severity") in {"critical", "error", "warning"}
    ]
    if actionable_results and not ctx.semantic_dedup_hit:
        try:
            from logmind.domain.analysis.analysis_indexer import index_analysis_result
            combined_content = "\n\n".join(
                f"[{r.get('severity', 'info').upper()}] {r.get('content', '')}"
                for r in actionable_results
            )
            error_sig = ctx.error_signature
            if not error_sig:
                from logmind.domain.analysis.semantic_dedup import extract_error_signature
                error_sig = extract_error_signature(ctx.processed_logs, ctx.language)
            if error_sig and len(error_sig) >= 20:
                top_severity = "info"
                for r in actionable_results:
                    s = r.get("severity", "info")
                    if s == "critical":
                        top_severity = "critical"
                        break
                    elif s == "warning" and top_severity != "critical":
                        top_severity = "warning"
                index_analysis_result.delay(
                    task_id=task_id,
                    tenant_id=ctx.tenant_id,
                    business_line_id=ctx.business_line_id,
                    error_signature=error_sig,
                    analysis_content=combined_content[:3000],
                    severity=top_severity,
                )
                logger.info("analysis_index_dispatched", task_id=task_id)
        except Exception as e:
            logger.warning("analysis_index_dispatch_failed", error=str(e))
    elif ctx.analysis_results and not ctx.semantic_dedup_hit:
        logger.info(
            "analysis_index_skipped_no_actionable_finding",
            task_id=task_id,
            result_count=len(ctx.analysis_results),
        )

    # Hook 2: Store AI-learned error signals for self-learning loop
    if ctx.learned_signals:
        try:
            from logmind.domain.log.error_signals import store_learned_signal
            confidence = _compute_top_confidence(ctx.analysis_results)
            stored_count = 0
            for signal in ctx.learned_signals:
                await store_learned_signal(
                    signal=signal,
                    source_task_id=task_id,
                    business_line_id=ctx.business_line_id,
                    confidence=confidence,
                )
                stored_count += 1
            logger.info(
                "learned_signals_stored",
                count=stored_count,
                signals=ctx.learned_signals[:5],
                task_id=task_id,
            )
        except Exception as e:
            logger.warning("learned_signals_store_failed", error=str(e))

    # Hook 3: Store AI-extracted experience rules for prompt evolution
    if ctx.learned_rules:
        try:
            from logmind.domain.analysis.business_profile import store_experience_rule
            confidence = _compute_top_confidence(ctx.analysis_results)
            for rule in ctx.learned_rules:
                await store_experience_rule(
                    rule=rule,
                    business_line_id=ctx.business_line_id,
                    source_task_id=task_id,
                    confidence=confidence,
                )
            logger.info(
                "experience_rules_stored",
                count=len(ctx.learned_rules),
                rules=ctx.learned_rules[:3],
                task_id=task_id,
            )
        except Exception as e:
            logger.warning("experience_rules_store_failed", error=str(e))

    # Hook 4: Invalidate profile cache so next analysis picks up new data
    try:
        from logmind.domain.analysis.business_profile import invalidate_profile_cache
        invalidate_profile_cache(ctx.business_line_id)
    except Exception:
        pass

    # Hook 5: AI classified logs as business noise → auto-learn noise rule
    if ctx.log_metadata.get("noise_classification") == "business_noise":
        try:
            from logmind.domain.log.business_noise import store_learned_noise_rule
            noise_pattern = ctx.error_signature[:100] if ctx.error_signature else ""
            if not noise_pattern:
                # Fallback: use first 100 chars of processed logs as pattern
                noise_pattern = ctx.processed_logs.strip()[:100]
            if noise_pattern and len(noise_pattern) >= 5:
                await store_learned_noise_rule(
                    pattern=noise_pattern,
                    business_line_id=ctx.business_line_id,
                    category=ctx.log_metadata.get("noise_category", "ai_learned"),
                    reason=ctx.log_metadata.get("noise_reason", "AI判定为业务噪声"),
                    source_task_id=task_id,
                    confidence=0.7,
                )
                logger.info(
                    "noise_rule_learned",
                    pattern=noise_pattern[:60],
                    category=ctx.log_metadata.get("noise_category"),
                    task_id=task_id,
                )
        except Exception as e:
            logger.warning("noise_rule_learn_failed", error=str(e))


async def _send_ai_alerts(ctx, webhook_url: str, task_id: str):
    """Send AI analysis alert notifications and persist AlertHistory records."""
    from logmind.domain.alert.aggregator import alert_aggregator
    from logmind.domain.alert.channels.webhook import notify_ai_alert
    from logmind.domain.alert.storm_detector import alert_storm_detector

    for alert in ctx.alerts_fired:
        if alert.get("alertable") is False or not str(alert.get("content", "")).strip():
            logger.info(
                "ai_alert_skipped_no_actionable_content",
                biz=ctx.business_line_name,
                task_id=ctx.task_id,
            )
            continue
        severity = alert.get("severity", "warning")
        if severity != "critical":
            logger.info("ai_alert_skipped_non_critical", severity=severity, task_id=task_id)
            continue

        # Prepend priority + issue status labels to alert content
        priority = ctx.priority_decision.get("priority", "P1")
        score = ctx.priority_decision.get("score", 0)
        priority_icons = {"P0": "🔴", "P1": "🟡", "P2": "🟢"}
        priority_label = f"{priority_icons.get(priority, '')} [{priority}|{score}分]"

        # Issue status label: first-seen / regression / known-issue
        issue_label = ""
        if ctx.log_metadata.get("is_regression"):
            resolved_at = ctx.log_metadata.get("regression_resolved_at", "")[:10]
            issue_label = f"🔄 [回归] 上次修复于 {resolved_at} | "
        elif ctx.log_metadata.get("is_first_seen"):
            issue_label = "🆕 [首次发现] "
        elif ctx.log_metadata.get("known_issue_hit_count", 0) > 1:
            hit_count = ctx.log_metadata["known_issue_hit_count"]
            issue_label = f"📋 [已知问题|第{hit_count}次] "

        reason = (ctx.priority_decision.get("reason") or "").strip()
        content = _build_alert_location_summary(
            ctx,
            alert,
            priority_label=priority_label,
            issue_label=issue_label,
            reason=reason,
        )

        # ── Storm Detection ──────────────────────────────────
        storm = alert_storm_detector.check_storm(
            business_line_id=ctx.business_line_id,
            severity=severity,
            alert_message=content[:200],
        )
        if storm.should_suppress and not ctx.log_metadata.get("delivery_managed"):
            logger.info(
                "alert_storm_suppressed",
                storm_count=storm.storm_count,
                biz=ctx.business_line_name,
                task_id=ctx.task_id,
            )
            continue  # Skip — already sent storm summary
        if storm.storm_summary and not ctx.log_metadata.get("delivery_managed"):
            content = storm.storm_summary  # Replace with aggregated summary

        # Check aggregation window
        should_send, agg_count = (True, 1) if ctx.log_metadata.get("delivery_managed") else await alert_aggregator.should_send(
            business_line_id=ctx.business_line_id,
            severity=severity,
            error_signature=ctx.error_signature,
            alert_summary=content[:200],
        )

        if not should_send:
            logger.info(
                "ai_alert_aggregated",
                count=agg_count,
                biz=ctx.business_line_name,
                severity=severity,
                task_id=ctx.task_id,
            )
            continue

        # Send webhook notification and capture result
        notify_success = False
        notify_result_data = {}
        try:
            notify_success = await notify_ai_alert(
                business_line=ctx.business_line_name,
                domain=ctx.domain,
                branch=ctx.branch,
                host_name=ctx.host_name,
                language=ctx.language,
                severity=severity,
                content=content,
                task_id=ctx.task_id,
                log_count=ctx.log_count,
                webhook_url=webhook_url or None,
                time_from=ctx.time_from,
                time_to=ctx.time_to,
            )
            notify_result_data = {"success": notify_success, "channel": "webhook"}
        except Exception as e:
            logger.error("ai_alert_notification_failed", error=str(e))
            notify_result_data = {"success": False, "error": str(e)[:200]}

        ctx.log_metadata["delivery_succeeded"] = notify_success

        # Persist AlertHistory record
        alert_record_id = None
        try:
            from logmind.core.database import get_db_context
            from logmind.domain.alert.models import AlertHistory

            async with get_db_context() as session:
                alert_record = AlertHistory(
                    # alert_rule_id is None — this alert was generated by AI analysis,
                    # not triggered by a user-defined AlertRule.
                    alert_rule_id=None,
                    analysis_task_id=task_id,
                    tenant_id=ctx.tenant_id,
                    status="fired",
                    severity=severity,
                    message=content[:4000],
                    notify_result=json.dumps(notify_result_data, ensure_ascii=False),
                    fired_at=datetime.now(timezone.utc),
                    priority=priority,
                )
                session.add(alert_record)
                await session.flush()
                alert_record_id = alert_record.id
        except Exception as e:
            logger.error("alert_history_persist_failed", error=str(e))

        # ── Auto-create Incident for P0 alerts ──────────────────
        if priority == "P0" and alert_record_id:
            try:
                await _auto_create_incident(
                    tenant_id=ctx.tenant_id,
                    title=f"[自动] {ctx.business_line_name} — {severity.upper()} 告警",
                    description=content[:500],
                    severity="P0",
                    alert_id=alert_record_id,
                    task_id=task_id,
                )
            except Exception as e:
                logger.error("auto_incident_create_failed", error=str(e))

        # ── Runbook Auto-Remediation ─────────────────────────
        if priority in ("P0", "P1"):
            try:
                from logmind.domain.alert.runbook_executor import runbook_executor
                from logmind.core.database import get_db_context as _get_db
                from logmind.domain.tenant.models import BusinessLine

                async with _get_db() as session:
                    biz = await session.get(BusinessLine, ctx.business_line_id)
                    if biz and biz.auto_remediation_config and biz.auto_remediation_config != "{}":
                        rb_result = await runbook_executor.execute(
                            config_json=biz.auto_remediation_config,
                            priority=priority,
                            alert_message=content[:500],
                            service_name=ctx.business_line_name,
                            task_id=task_id,
                        )
                        if rb_result.executed:
                            logger.info(
                                "runbook_executed",
                                summary=rb_result.summary,
                                priority=priority,
                                service=ctx.business_line_name,
                                task_id=task_id,
                            )
            except Exception as e:
                logger.warning("runbook_execution_failed", error=str(e))


async def _send_error_log_notification(
    ctx,
    webhook_url: str,
    *,
    analysis_mode: str = "disabled",
):
    """Send direct error log notification (AI disabled mode), with aggregation."""
    from logmind.domain.alert.aggregator import alert_aggregator
    from logmind.domain.alert.channels.webhook import notify_error_logs

    normalized_summary = _normalize_error_summary(ctx.processed_logs)
    normalized_summary, direct_noise_count = _filter_direct_notification_noise(normalized_summary)
    if direct_noise_count:
        logger.info(
            "error_log_notification_noise_filtered",
            biz=ctx.business_line_name,
            task_id=ctx.task_id,
            filtered=direct_noise_count,
        )

    if not _is_meaningful_error_summary(normalized_summary) or ctx.log_count <= 0:
        logger.info(
            "error_log_notification_skipped_empty",
            biz=ctx.business_line_name,
            task_id=ctx.task_id,
        )
        return

    # Check aggregation window
    should_send, agg_count = await alert_aggregator.should_send(
        business_line_id=ctx.business_line_id,
        severity="error",
        error_signature=normalized_summary[:200],
        alert_summary=normalized_summary[:200],
    )

    if not should_send:
        logger.info(
            "error_log_alert_aggregated",
            count=agg_count,
            biz=ctx.business_line_name,
            task_id=ctx.task_id,
        )
        return

    # Build a concise, deduplicated error summary from preprocessed logs
    cleaned_summary = _clean_error_summary(normalized_summary)
    error_summary = cleaned_summary or normalized_summary
    if len(error_summary) > 1500:
        error_summary = error_summary[:1500] + "\n... (更多日志请登录平台查看)"

    try:
        await notify_error_logs(
            business_line=ctx.business_line_name,
            domain=ctx.domain,
            branch=ctx.branch,
            host_name=ctx.host_name,
            language=ctx.language,
            log_count=ctx.log_count,
            error_summary=error_summary,
            time_from=ctx.time_from,
            time_to=ctx.time_to,
            webhook_url=webhook_url or None,
            analysis_mode=analysis_mode,
        )
    except Exception as e:
        logger.error("error_log_notification_failed", error=str(e))


async def _send_pipeline_error_notification(ctx, error_message: str, webhook_url: str):
    """
    Send pipeline/model error notification, rate-limited via aggregator.

    Uses a dedicated 'pipeline_error' severity key so it doesn't interfere
    with the normal AI alert aggregation window.
    """
    from logmind.core.config import get_settings
    from logmind.domain.alert.aggregator import alert_aggregator
    from logmind.domain.alert.channels.webhook import notify_pipeline_error

    settings = get_settings()
    # Use a longer aggregation window for infrastructure errors
    # to avoid spamming when providers are intermittently unavailable.
    pipeline_error_window = getattr(settings, "pipeline_error_cooldown_minutes", 240) * 60

    # Create a temporary aggregator with the pipeline-error-specific window
    import hashlib
    from logmind.domain.alert.aggregator import AlertAggregator
    pipeline_agg = AlertAggregator(window_seconds=pipeline_error_window)

    # Use tenant-level scope if available so that an infrastructure/provider outage
    # doesn't spam separate notifications across every individual business line.
    agg_scope_id = f"tenant:{ctx.tenant_id}" if getattr(ctx, "tenant_id", None) else ctx.business_line_id
    error_sig = hashlib.md5(error_message[:100].encode()).hexdigest()[:12]

    should_send, agg_count = await pipeline_agg.should_send(
        business_line_id=agg_scope_id,
        severity="pipeline_error",
        error_signature=error_sig,
        alert_summary=error_message[:200],
    )

    if not should_send:
        logger.info(
            "pipeline_error_notification_aggregated",
            count=agg_count,
            biz=ctx.business_line_name,
            task_id=ctx.task_id,
        )
        return

    try:
        await notify_pipeline_error(
            business_line=ctx.business_line_name,
            domain=ctx.domain,
            error_message=error_message,
            task_id=ctx.task_id,
            webhook_url=webhook_url or None,
        )
    except Exception as e:
        logger.error("pipeline_error_notification_failed", error=str(e))


def _build_raw_fallback_summary(raw_logs: list[dict], max_items: int = 20) -> str:
    """Build a bounded, sanitized fallback log summary directly from raw_logs."""
    from logmind.domain.analysis.sensitive_masker import mask_sensitive

    lines: list[str] = []
    for log in (raw_logs or [])[:max_items]:
        if not isinstance(log, dict):
            continue
        raw_msg = ""
        for field in ("message", "msg", "log", "content"):
            val = log.get(field)
            if isinstance(val, str) and val.strip():
                raw_msg = val.strip()
                break
        if not raw_msg:
            continue
        # Keep first two non-empty lines (usually header + exception class/message)
        msg_lines = [ln.strip() for ln in raw_msg.split("\n") if ln.strip()][:2]
        snippet = " | ".join(msg_lines)[:320]
        lines.append(mask_sensitive(snippet))
    return "\n".join(lines)


def _should_send_plain_error_fallback(ctx, exc: Exception) -> bool:
    """
    Decide whether an AI pipeline failure should degrade to a normal error alert.

    Only do this when we already have usable preprocessed logs (or raw logs
    when log_preprocess itself timed out/failed) and high-confidence fault evidence.
    """
    if (
        not (ctx.processed_logs or "").strip()
        and getattr(ctx, "raw_logs", None)
        and isinstance(exc, PipelineError)
        and (getattr(exc, "detail", {}) or {}).get("stage") == "log_preprocess"
    ):
        ctx.processed_logs = _build_raw_fallback_summary(ctx.raw_logs)

    normalized_summary = _normalize_error_summary(ctx.processed_logs)
    normalized_summary, _ = _filter_direct_notification_noise(normalized_summary)
    if ctx.log_count <= 0 or not _is_meaningful_error_summary(normalized_summary):
        return False
    if not _contains_high_confidence_fallback_fault(normalized_summary):
        return False

    if isinstance(exc, AllProvidersFailedError):
        return True

    if isinstance(exc, PipelineError):
        detail = getattr(exc, "detail", {}) or {}
        failed_stage = detail.get("stage", "")
        if failed_stage in {"log_preprocess", "prompt_build", "ai_inference", "result_parse", "persist"}:
            return True

        error_text = str(detail.get("error", "")).lower()
        if any(
            marker in error_text
            for marker in (
                "all providers failed",
                "server disconnected",
                "chat/completions",
                "400 bad request",
            )
        ):
            return True

    error_text = str(exc).lower()
    return any(
        marker in error_text
        for marker in (
            "all providers failed",
            "server disconnected",
            "chat/completions",
            "400 bad request",
        )
    )


async def _maybe_send_plain_error_fallback(ctx, exc: Exception, webhook_url: str) -> bool:
    """Send a normal error-log alert when AI analysis fails but logs are available."""
    if not _should_send_plain_error_fallback(ctx, exc):
        return False

    logger.warning(
        "sending_plain_error_fallback_after_ai_failure",
        task_id=ctx.task_id,
        business_line_id=ctx.business_line_id,
        error=str(exc)[:300],
    )

    try:
        await _send_error_log_notification(
            ctx,
            webhook_url,
            analysis_mode="fallback",
        )
        return True
    except Exception as fallback_exc:
        logger.error(
            "plain_error_fallback_failed",
            task_id=ctx.task_id,
            error=str(fallback_exc),
        )
        return False


@celery_app.task(name="logmind.domain.analysis.tasks.cleanup_old_tasks")
def cleanup_old_tasks():
    """Clean up analysis tasks older than 30 days."""
    run_async(_cleanup_old_tasks())


async def _cleanup_old_tasks():
    from sqlalchemy import delete, select

    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import (
        AgentToolCall,
        AnalysisResult,
        LogAnalysisTask,
    )

    cutoff = datetime.now(timezone.utc) - timedelta(days=30)

    async with get_db_context() as session:
        # Subquery: find task IDs older than cutoff
        old_task_ids = (
            select(LogAnalysisTask.id)
            .where(LogAnalysisTask.created_at < cutoff)
            .scalar_subquery()
        )

        # Delete in FK-safe order: children first, then parent
        # 1. AgentToolCall (FK → log_analysis_task)
        r1 = await session.execute(
            delete(AgentToolCall).where(AgentToolCall.task_id.in_(old_task_ids))
        )
        # 2. AnalysisResult (FK → log_analysis_task)
        r2 = await session.execute(
            delete(AnalysisResult).where(AnalysisResult.task_id.in_(old_task_ids))
        )
        # 3. LogAnalysisTask (parent)
        r3 = await session.execute(
            delete(LogAnalysisTask).where(LogAnalysisTask.created_at < cutoff)
        )

        logger.info(
            "old_tasks_cleaned",
            cutoff=cutoff.isoformat(),
            deleted_tool_calls=r1.rowcount,
            deleted_results=r2.rowcount,
            deleted_tasks=r3.rowcount,
        )


async def _mark_task_timeout(task_id: str):
    """Mark a task as failed due to Celery soft time limit exceeded."""
    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import LogAnalysisTask

    try:
        async with get_db_context() as session:
            task = await session.get(LogAnalysisTask, task_id)
            if task:
                task.status = "failed"
                task.error_message = "分析超时: 任务执行超过 5 分钟被终止"
                task.completed_at = datetime.now(timezone.utc)
                await session.flush()
                logger.info("task_marked_timeout", task_id=task_id)
    except Exception as e:
        logger.error("mark_timeout_failed", task_id=task_id, error=str(e))


async def _mark_task_failed(task_id: str, error_message: str):
    """Mark a task as failed after retry attempts are exhausted."""
    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import LogAnalysisTask

    try:
        async with get_db_context() as session:
            task = await session.get(LogAnalysisTask, task_id)
            if task:
                task.status = "failed"
                task.error_message = error_message
                task.completed_at = datetime.now(timezone.utc)
                await session.flush()
                logger.info("task_marked_failed", task_id=task_id)
    except Exception as e:
        logger.error("mark_task_failed_failed", task_id=task_id, error=str(e))


async def _auto_create_incident(
    tenant_id: str,
    title: str,
    description: str,
    severity: str,
    alert_id: str,
    task_id: str,
):
    """
    Auto-create an Incident when a P0 alert fires.

    Links the alert and analysis task to the incident for full traceability.
    """
    import uuid
    from logmind.core.database import get_db_context
    from logmind.domain.incident import Incident, IncidentEvent

    async with get_db_context() as session:
        incident = Incident(
            id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            title=title,
            description=description,
            severity=severity,
            status="investigating",
            assignee="system",
            related_alert_ids=[alert_id],
            related_task_ids=[task_id],
            tags=["auto-created"],
        )
        session.add(incident)

        # Initial timeline event
        event = IncidentEvent(
            id=str(uuid.uuid4()),
            incident_id=incident.id,
            event_type="alert",
            content=(
                "🤖 AI 自动创建故障 — P0 告警触发\n\n"
                f"{description[:_MAX_INCIDENT_LOCATION_SUMMARY_CHARS]}"
            ),
            user="LogMind AI",
        )
        session.add(event)
        await session.flush()

    logger.info(
        "auto_incident_created",
        incident_id=incident.id,
        severity=severity,
        alert_id=alert_id,
        task_id=task_id,
    )
