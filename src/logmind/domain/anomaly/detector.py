"""
Anomaly Detector — Z-Score Based Real-time Error Spike Detection

Replaces brute-force "scan everything" patrol with intelligent detection:
  1. Query current 5-min error count from ES
  2. Query historical 24h baseline (hourly buckets) for mean + stddev
  3. Compute Z-Score = (current - mean) / std
  4. Classify: critical (Z>3), warning (Z>2), normal (Z<=2)

Only services with anomaly trigger the expensive AI analysis pipeline.
Normal services are skipped → saves ~50%+ AI token cost.
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from logmind.core.logging import get_logger
from logmind.domain.log.service import build_base_severity_filter

logger = get_logger(__name__)

# ── Configuration ────────────────────────────────────────
CURRENT_WINDOW_MINUTES = 5
BASELINE_HOURS = 24
Z_CRITICAL = 3.0
Z_WARNING = 2.0
MIN_BASELINE_SAMPLES = 4  # Need at least 4 hourly data points


@dataclass
class AnomalyResult:
    """Result of anomaly detection for a single business line."""

    is_anomaly: bool = False
    level: str = "normal"  # normal / warning / critical
    z_score: float = 0.0
    current_errors: int = 0
    baseline_mean: float = 0.0
    baseline_std: float = 0.0
    detail: str = ""
    detection_failed: bool = False
    concrete_faults: int = 0
    trigger: str = "volume"
    evidence_refs: list[dict] = field(default_factory=list)


class AnomalyDetector:
    """
    Z-Score sliding window anomaly detector.

    Designed to run as a pre-filter before patrol analysis tasks.
    Fast execution (~100ms per service) using ES aggregations only.
    """

    @staticmethod
    def _build_extra_filter_clauses(extra_filters: dict | None) -> list[dict]:
        """Convert business-line default_filters dict into ES bool.filter clauses."""
        if not extra_filters or not isinstance(extra_filters, dict):
            return []
        clauses: list[dict] = []
        for field, value in extra_filters.items():
            if not field or value is None or value == "":
                continue
            if isinstance(value, list):
                clauses.append({"terms": {field: value}})
            elif isinstance(value, str) and "*" in value:
                clauses.append({"wildcard": {field: value}})
            else:
                clauses.append({"term": {field: value}})
        return clauses

    async def detect(
        self,
        index_pattern: str,
        window_minutes: int = CURRENT_WINDOW_MINUTES,
        severity_threshold: str = "error",
        since: datetime | None = None,
        until: datetime | None = None,
        inspect_concrete_faults: bool = False,
        data_source_id: str | None = None,
        extra_filters: dict | None = None,
    ) -> AnomalyResult:
        """
        Detect anomaly for a single service/index pattern.

        Steps:
          1. Count errors in last `window_minutes`
          2. Get hourly error baseline from last 24h
          3. Compute Z-Score
          4. Classify anomaly level

        Returns AnomalyResult with detection details.
        """
        from logmind.core.elasticsearch import get_log_client

        try:
            es = await get_log_client(data_source_id)
            now = until or datetime.now(UTC)
            window_start = since or now - timedelta(minutes=window_minutes)

            # 1. Current window error count
            current_errors = await self._count_errors(
                es,
                index_pattern,
                since=now - timedelta(minutes=window_minutes),
                until=now,
                severity_threshold=severity_threshold,
                extra_filters=extra_filters,
            )

            # 2. Historical baseline (24h hourly buckets)
            baseline_mean, baseline_std = await self._compute_baseline(
                es,
                index_pattern,
                since=now - timedelta(hours=BASELINE_HOURS),
                until=now - timedelta(minutes=window_minutes),
                bucket_minutes=window_minutes,
                severity_threshold=severity_threshold,
                extra_filters=extra_filters,
            )

            # 3. Z-Score
            if baseline_std > 0:
                z_score = (current_errors - baseline_mean) / baseline_std
            elif current_errors > baseline_mean * 2 and current_errors > 5:
                # Std is 0 (constant baseline) but current is much higher
                z_score = Z_CRITICAL + 1  # Force critical
            else:
                z_score = 0.0

            # 4. Classify
            if z_score >= Z_CRITICAL:
                level = "critical"
                is_anomaly = True
                detail = (
                    f"🔴 错误突增: 当前 {window_minutes}min 内 {current_errors} 条错误，"
                    f"基线 {baseline_mean:.1f}±{baseline_std:.1f}，"
                    f"Z-Score={z_score:.2f}"
                )
            elif z_score >= Z_WARNING:
                level = "warning"
                is_anomaly = True
                detail = (
                    f"🟡 错误偏高: 当前 {window_minutes}min 内 {current_errors} 条错误，"
                    f"基线 {baseline_mean:.1f}±{baseline_std:.1f}，"
                    f"Z-Score={z_score:.2f}"
                )
            else:
                level = "normal"
                is_anomaly = False
                detail = f"正常: {current_errors} errors (Z={z_score:.2f})"

            result = AnomalyResult(
                is_anomaly=is_anomaly,
                level=level,
                z_score=round(z_score, 2),
                current_errors=current_errors,
                baseline_mean=round(baseline_mean, 1),
                baseline_std=round(baseline_std, 1),
                detail=detail,
            )

            if inspect_concrete_faults:
                try:
                    result.concrete_faults, result.evidence_refs = await self._concrete_faults(
                        es, index_pattern, window_start, now, extra_filters=extra_filters
                    )
                except Exception as cf_err:
                    logger.warning(
                        "concrete_faults_inspection_degraded",
                        index=index_pattern,
                        error=f"{type(cf_err).__name__}: {cf_err}",
                    )
                    result.concrete_faults = 0
                    result.evidence_refs = []
                if result.concrete_faults and not result.is_anomaly:
                    result.is_anomaly = True
                    result.level = "warning"
                    result.trigger = "concrete_exception"
                    result.detail = (
                        f"发现 {result.concrete_faults} 条明确异常证据，进入诊断（非直接通知）"
                    )

            if is_anomaly:
                logger.warning(
                    "anomaly_detected",
                    index=index_pattern,
                    level=level,
                    z_score=round(z_score, 2),
                    current=current_errors,
                    baseline_mean=round(baseline_mean, 1),
                )

            return result

        except Exception as e:
            logger.error("anomaly_detection_failed", index=index_pattern, error=str(e))
            # On failure, assume anomaly to avoid missing real issues
            return AnomalyResult(
                detection_failed=True,
                detail=f"检测失败: {type(e).__name__}",
            )

    async def _concrete_faults(
        self, es, index, since, until, extra_filters: dict | None = None
    ) -> tuple[int, list[dict]]:
        """
        Inspect current-window candidates for concrete exceptions without
        overloading high-volume ES indices.

        Two-stage strategy:
          1. Fast pass: filter strictly by error severity (keyword/filetype)
             with bounded size=200 and ES timeout=8s (no scroll).
          2. Lightweight fallback: only when Pass 1 finds 0 concrete faults,
             probe high-confidence exception/infra phrases (timeout=6s, size=100)
             to catch stack traces logged at info/debug level.
        """
        from logmind.domain.log.error_signals import EXCEPTION_SIGNALS, INFRA_SIGNALS
        from logmind.domain.log.events import event_key, is_concrete_fault

        time_range = {"range": {"@timestamp": {"gte": since.isoformat(), "lt": until.isoformat()}}}

        def _collect_faults(hits: list[dict]) -> tuple[int, list[dict]]:
            from logmind.domain.log.service import LogService

            count = 0
            refs: list[dict] = []
            patterns: set[str] = set()
            for hit in hits:
                src = hit.get("_source", {})
                message = LogService._extract_message(src)
                if is_concrete_fault(message):
                    count += 1
                    pattern = event_key(message)
                    if pattern not in patterns and len(refs) < 20:
                        refs.append({
                            "index": hit.get("_index", index),
                            "id": hit["_id"],
                            "key": pattern,
                        })
                        patterns.add(pattern)
            return count, refs

        extra_clauses = self._build_extra_filter_clauses(extra_filters)

        # Stage 1: Fast error-severity query (structured level/filetype only, no leading wildcards)
        fast_query = {
            "bool": {
                "filter": [
                    time_range,
                    self._build_severity_filter("error"),
                    *extra_clauses,
                ]
            }
        }
        response = await es.search(
            index=index,
            body={
                "size": 200,
                "timeout": "8s",
                "query": fast_query,
                "sort": [{"@timestamp": {"order": "desc"}}],
                "_source": ["message", "query", "class", "content", "msg"],
            },
        )
        hits = response.get("hits", {}).get("hits", [])
        count, refs = _collect_faults(hits)
        if count > 0:
            return count, refs

        # Stage 2: Lightweight phrase probe for exceptions logged in info/debug files
        focused_signals = EXCEPTION_SIGNALS + INFRA_SIGNALS[:12]
        fallback_should = [
            {"match_phrase": {field: s}}
            for s in focused_signals
            for field in ("message", "query")
        ]
        fallback_query = {
            "bool": {
                "filter": [
                    time_range,
                    {
                        "bool": {
                            "should": fallback_should,
                            "minimum_should_match": 1,
                        }
                    },
                    *extra_clauses,
                ]
            }
        }
        fb_response = await es.search(
            index=index,
            body={
                "size": 100,
                "timeout": "6s",
                "query": fallback_query,
                "sort": [{"@timestamp": {"order": "desc"}}],
                "_source": ["message", "query", "class", "content", "msg"],
            },
        )
        fb_hits = fb_response.get("hits", {}).get("hits", [])
        return _collect_faults(fb_hits)

    async def _count_errors(
        self,
        es,
        index_pattern: str,
        since: datetime,
        until: datetime,
        severity_threshold: str = "error",
        extra_filters: dict | None = None,
    ) -> int:
        """Count logs at or above the configured severity in a time window."""
        body = {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": since.isoformat(),
                                    "lt": until.isoformat(),
                                }
                            }
                        },
                        self._build_severity_filter(severity_threshold),
                        *self._build_extra_filter_clauses(extra_filters),
                    ]
                }
            },
        }
        resp = await es.search(index=index_pattern, body=body)
        return resp.get("hits", {}).get("total", {}).get("value", 0)

    async def _compute_baseline(
        self,
        es,
        index_pattern: str,
        since: datetime,
        until: datetime,
        bucket_minutes: int = 5,
        severity_threshold: str = "error",
        extra_filters: dict | None = None,
    ) -> tuple[float, float]:
        """
        Compute mean and stddev of error counts over historical window.

        Uses date_histogram with fixed_interval matching the detection window.
        Returns (mean, std) of per-bucket error counts.
        """
        body = {
            "size": 0,
            "query": {
                "bool": {
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": since.isoformat(),
                                    "lt": until.isoformat(),
                                }
                            }
                        },
                        self._build_severity_filter(severity_threshold),
                        *self._build_extra_filter_clauses(extra_filters),
                    ]
                }
            },
            "aggs": {
                "timeline": {
                    "date_histogram": {
                        "field": "@timestamp",
                        "fixed_interval": f"{bucket_minutes}m",
                        "offset": f"{int(since.timestamp()) % (bucket_minutes * 60)}s",
                        "min_doc_count": 0,
                        "extended_bounds": {
                            "min": since.isoformat(),
                            "max": (until - timedelta(milliseconds=1)).isoformat(),
                        },
                    }
                }
            },
        }

        try:
            resp = await es.search(index=index_pattern, body=body)
            buckets = resp.get("aggregations", {}).get("timeline", {}).get("buckets", [])

            if len(buckets) < MIN_BASELINE_SAMPLES:
                # Not enough data for meaningful statistics
                return 0.0, 0.0

            counts = [b["doc_count"] for b in buckets]
            mean = sum(counts) / len(counts)
            variance = sum((c - mean) ** 2 for c in counts) / len(counts)
            std = math.sqrt(variance)

            return mean, std

        except Exception:
            raise

    @staticmethod
    def _build_severity_filter(severity_threshold: str) -> dict:
        """
        Build a fast structured ES filter for anomaly detection & 24h baseline
        aggregations. Excludes leading-wildcard message.keyword clauses (e.g.
        *[ERROR]*) that cause O(N) full-index scans and ES timeouts on
        high-volume indices; unstructured exception detection is handled by
        _concrete_faults() Stage 2.
        """
        return build_base_severity_filter(
            severity_threshold or "error",
            include_message_wildcards=False,
        )


# Singleton
anomaly_detector = AnomalyDetector()
