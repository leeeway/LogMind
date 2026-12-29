"""
Alert Domain — Celery Tasks

Scheduled log patrol — Fan-out architecture for multi-business-line parallelism.

Design:
  scheduled_log_patrol (Beat) → dispatches N independent patrol tasks
  patrol_single_business_line (Worker) → each runs independently

Benefits:
  - True parallel execution across Celery workers
  - Single business line failure doesn't block others
  - Scales linearly with worker count
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from logmind.core.async_task import run_async
from logmind.core.celery_app import celery_app
from logmind.core.logging import get_logger

logger = get_logger(__name__)


@celery_app.task(name="logmind.domain.alert.tasks.fast_patrol_core_services")
def fast_patrol_core_services():
    """
    Fast-tier patrol for core services (runs every ~60s via Celery Beat).

    Batches lightweight error-count probes per data source via ES `_msearch`
    (or parallel keep-alive probes for Kibana Proxy) and only dispatches
    `patrol_single_business_line` for core services that actually have errors
    in the latest window — keeping ES overhead minimal while cutting detection
    latency from minutes to seconds.
    """
    from logmind.core.config import get_settings

    if not getattr(get_settings(), "analysis_fast_patrol_enabled", True):
        return
    run_async(_fast_patrol_core_services())


async def _fast_patrol_core_services() -> dict:
    """Batched fast probe for core business lines grouped by data_source_id."""
    from collections import defaultdict

    from sqlalchemy import or_, select

    from logmind.core.config import get_settings
    from logmind.core.database import get_db_context
    from logmind.core.elasticsearch import (
        batch_probe_error_counts,
        close_celery_es_client,
        get_log_client,
    )
    from logmind.core.redis import get_celery_broker_redis_client, get_redis_client
    from logmind.domain.log.service import build_base_severity_filter
    from logmind.domain.tenant.models import BusinessLine

    settings = get_settings()
    min_weight = int(getattr(settings, "analysis_fast_patrol_min_weight", 8))
    window_minutes = max(int(getattr(settings, "analysis_fast_patrol_window_minutes", 2)), 1)
    now = datetime.now(timezone.utc)
    since = now - timedelta(minutes=window_minutes)

    try:
        broker_redis = get_celery_broker_redis_client()
        queue_len = await broker_redis.llen("alert")
        # Core services get 3x backpressure headroom over ordinary patrol cycles
        max_depth = getattr(settings, "patrol_max_queue_depth", 50) * 3
        if queue_len >= max_depth:
            logger.warning("fast_patrol_skipped_queue_backlog", queue_length=queue_len, max_depth=max_depth)
            return {"probed": 0, "dispatched": 0, "skipped_backlog": True}
    except Exception:
        pass

    async with get_db_context() as session:
        stmt = select(BusinessLine).where(
            BusinessLine.is_active == True,  # noqa: E712
            or_(
                BusinessLine.is_core_path == True,  # noqa: E712
                BusinessLine.business_weight >= min_weight,
            ),
        )
        core_lines = list((await session.execute(stmt)).scalars().all())

    if not core_lines:
        return {"probed": 0, "dispatched": 0}

    grouped: dict[str | None, list] = defaultdict(list)
    for biz in core_lines:
        if biz.es_index_pattern:
            grouped[getattr(biz, "data_source_id", None)].append(biz)

    redis_client = get_redis_client()
    probed = 0
    dispatched = 0
    ttl = getattr(settings, "patrol_inflight_ttl_seconds", 600)

    try:
        for ds_id, biz_group in grouped.items():
            client = await get_log_client(ds_id)
            probes: list[tuple[str, dict]] = []
            for biz in biz_group:
                sev_filter = build_base_severity_filter(
                    biz.severity_threshold or "error",
                    language=getattr(biz, "language", None),
                )
                query_body = {
                    "size": 0,
                    "track_total_hits": True,
                    "query": {
                        "bool": {
                            "filter": [
                                {
                                    "range": {
                                        "@timestamp": {
                                            "gte": since.isoformat(),
                                            "lte": now.isoformat(),
                                        }
                                    }
                                },
                                sev_filter,
                            ]
                        }
                    },
                }
                probes.append((biz.es_index_pattern, query_body))

            counts = await batch_probe_error_counts(client, probes)
            probed += len(biz_group)

            for biz, err_count in zip(biz_group, counts):
                if err_count <= 0:
                    continue
                inflight_key = f"patrol:inflight:{biz.id}"
                try:
                    is_new = await redis_client.set(inflight_key, "1", nx=True, ex=ttl)
                    if not is_new:
                        continue
                except Exception:
                    pass
                patrol_single_business_line.delay(biz.id)
                dispatched += 1
                logger.info(
                    "fast_patrol_dispatched",
                    business_line=biz.name,
                    recent_errors=err_count,
                    window_minutes=window_minutes,
                )
    finally:
        await close_celery_es_client()

    logger.info("fast_patrol_cycle_done", probed=probed, dispatched=dispatched)
    return {"probed": probed, "dispatched": dispatched}


@celery_app.task(name="logmind.domain.alert.tasks.scheduled_log_patrol")
def scheduled_log_patrol():
    """
    Scheduled log patrol dispatcher — runs periodically via Celery Beat.

    Fan-out pattern: queries all eligible business lines, then dispatches
    an independent patrol task for each one. This is fast (only DB reads)
    and ensures no single business line can block the entire patrol cycle.
    """
    logger.info("scheduled_patrol_dispatcher_started")
    run_async(_dispatch_patrols())


async def _dispatch_patrols():
    """
    Query all active business lines, check cooldown, and dispatch
    individual patrol tasks for eligible ones.
    """
    from sqlalchemy import select

    from logmind.core.config import get_settings
    from logmind.core.database import get_db_context
    from logmind.core.redis import get_celery_broker_redis_client, get_redis_client
    from logmind.domain.analysis.models import LogAnalysisTask
    from logmind.domain.tenant.models import BusinessLine

    settings = get_settings()
    now = datetime.now(timezone.utc)
    cooldown = timedelta(minutes=settings.effective_patrol_interval_minutes)

    # 1. Backpressure guard: check alert queue depth on Celery broker
    try:
        broker_redis = get_celery_broker_redis_client()
        queue_len = await broker_redis.llen("alert")
        max_depth = getattr(settings, "patrol_max_queue_depth", 50)
        if queue_len >= max_depth:
            logger.warning(
                "patrol_dispatch_skipped_queue_backlog",
                queue="alert",
                queue_length=queue_len,
                max_depth=max_depth,
                action="skip_entire_patrol_cycle",
            )
            return
    except Exception as e:
        logger.debug("patrol_queue_depth_check_failed", error=str(e))

    dispatched = 0
    skipped = 0
    skipped_inflight = 0

    redis_client = get_redis_client()

    async with get_db_context() as session:
        # Get all active business lines
        stmt = select(BusinessLine).where(BusinessLine.is_active == True)
        result = await session.execute(stmt)
        business_lines = result.scalars().all()

        for biz in business_lines:
            # Check cooldown — skip if recently analyzed
            last_task_stmt = (
                select(LogAnalysisTask)
                .where(
                    LogAnalysisTask.business_line_id == biz.id,
                    LogAnalysisTask.task_type == "scheduled",
                    LogAnalysisTask.created_at > (now - cooldown),
                )
                .limit(1)
            )
            last_result = await session.execute(last_task_stmt)
            if last_result.scalar_one_or_none():
                logger.debug("patrol_cooldown_skip", business_line=biz.name)
                skipped += 1
                continue

            # 2. In-flight guard: prevent duplicate queuing if previous task is still waiting or running
            inflight_key = f"patrol:inflight:{biz.id}"
            try:
                ttl = getattr(settings, "patrol_inflight_ttl_seconds", 600)
                is_new = await redis_client.set(inflight_key, "1", nx=True, ex=ttl)
                if not is_new:
                    logger.debug("patrol_inflight_skip", business_line=biz.name, biz_id=biz.id)
                    skipped_inflight += 1
                    continue
            except Exception as e:
                logger.debug("patrol_inflight_check_failed", error=str(e))

            # Dispatch independent patrol task for this business line
            patrol_single_business_line.delay(biz.id)
            dispatched += 1
            logger.info("patrol_dispatched", business_line=biz.name, biz_id=biz.id)

    logger.info(
        "scheduled_patrol_dispatcher_done",
        dispatched=dispatched,
        skipped_cooldown=skipped,
        skipped_inflight=skipped_inflight,
        total_business_lines=dispatched + skipped + skipped_inflight,
    )


@celery_app.task(
    bind=True,
    name="logmind.domain.alert.tasks.patrol_single_business_line",
    max_retries=3,
    default_retry_delay=60,
)
def patrol_single_business_line(self, business_line_id: str):
    """
    Independent patrol task for a single business line.

    Creates an analysis task and dispatches it. Runs in its own
    Celery worker slot, so failures are isolated.
    """
    from sqlalchemy.exc import DBAPIError, OperationalError

    logger.info("patrol_single_started", biz_id=business_line_id)
    try:
        run_async(_patrol_single(business_line_id))
    except (ConnectionResetError, ConnectionError, OSError, DBAPIError, OperationalError) as exc:
        logger.warning(
            "patrol_single_retrying",
            biz_id=business_line_id,
            retry=self.request.retries + 1,
            error=str(exc),
        )
        raise self.retry(exc=exc)
    finally:
        try:
            from logmind.core.redis import get_redis_client
            async def _cleanup():
                client = get_redis_client()
                await client.delete(f"patrol:inflight:{business_line_id}")
            run_async(_cleanup())
        except Exception:
            pass


async def _patrol_single(business_line_id: str):
    """Execute patrol for one business line: anomaly check → create task if needed."""
    from logmind.core.config import get_settings
    from logmind.core.database import get_db_context
    from logmind.domain.analysis.models import LogAnalysisTask
    from logmind.domain.analysis.tasks import run_analysis_task
    from logmind.domain.anomaly.detector import anomaly_detector
    from logmind.domain.anomaly.predictor import trend_predictor
    from logmind.domain.tenant.models import BusinessLine

    settings = get_settings()
    now = datetime.now(timezone.utc)

    async with get_db_context() as session:
        biz = await session.get(BusinessLine, business_line_id)
        if not biz or not biz.is_active:
            logger.warning("patrol_biz_not_found_or_inactive", biz_id=business_line_id)
            return

        from sqlalchemy import select
        # A durable successful scan is the watermark, not wall-clock Beat time.
        previous = await session.scalar(select(LogAnalysisTask).where(
            LogAnalysisTask.business_line_id == biz.id,
            LogAnalysisTask.tenant_id == biz.tenant_id,
            LogAnalysisTask.task_type == "scheduled",
            LogAnalysisTask.status != "failed",
        ).order_by(LogAnalysisTask.time_to.desc()).limit(1))
        since = now - timedelta(minutes=settings.effective_anomaly_window_minutes)
        if previous and previous.time_to:
            last = previous.time_to.replace(tzinfo=timezone.utc) if previous.time_to.tzinfo is None else previous.time_to
            overlap_since = last - timedelta(minutes=settings.analysis_patrol_overlap_minutes)
            # Advance watermark forward from the previous scan (keeping only the configured overlap)
            # instead of pulling `since` back to `now - anomaly_window` and re-alerting old logs.
            if overlap_since < now:
                since = overlap_since
        since = max(since, now - timedelta(minutes=settings.analysis_patrol_max_catchup_minutes))
        # Evaluate user-defined keyword AlertRules independently of AI anomaly/critical gates
        try:
            await _evaluate_keyword_alert_rules(session, biz, since, now)
        except Exception as kw_err:
            logger.warning(
                "keyword_alert_rules_eval_failed",
                business_line=biz.name,
                error=f"{type(kw_err).__name__}: {kw_err}",
            )
        # Inspect content as well as configured language: mislabelled C# sites
        # must not miss exceptions. The parser requires .NET/SDK evidence.
        biz_ds_id = getattr(biz, "data_source_id", None)
        biz_default_filters: dict = {}
        raw_df = getattr(biz, "default_filters", None)
        if isinstance(raw_df, dict):
            biz_default_filters = raw_df
        elif isinstance(raw_df, str) and raw_df.strip():
            try:
                parsed_df = json.loads(raw_df)
                if isinstance(parsed_df, dict):
                    biz_default_filters = parsed_df
            except Exception:
                biz_default_filters = {}
        detect_kwargs: dict = {
            "index_pattern": biz.es_index_pattern,
            "window_minutes": settings.effective_anomaly_window_minutes,
            "severity_threshold": biz.severity_threshold,
            "since": since,
            "until": now,
            "inspect_concrete_faults": settings.analysis_concrete_fault_enabled,
        }
        if biz_ds_id:
            detect_kwargs["data_source_id"] = biz_ds_id
        if biz_default_filters:
            detect_kwargs["extra_filters"] = biz_default_filters
        anomaly = await anomaly_detector.detect(**detect_kwargs)
        metadata = {
            "trigger": anomaly.trigger,
            "current_errors": anomaly.current_errors,
            "concrete_faults": anomaly.concrete_faults,
            "evidence_refs": anomaly.evidence_refs,
            "detection_failed": anomaly.detection_failed,
            "shadow": anomaly.trigger == "concrete_exception" and settings.analysis_concrete_fault_shadow,
        }
        if anomaly.detection_failed:
            session.add(LogAnalysisTask(
                tenant_id=biz.tenant_id, business_line_id=biz.id,
                task_type="scheduled", status="failed", time_from=since, time_to=now,
                query_params=json.dumps({"patrol": metadata}),
                error_message=anomaly.detail, completed_at=now,
            ))
            await session.commit()
            return

        if anomaly.is_anomaly:
            logger.info(
                "patrol_anomaly_triggered",
                business_line=biz.name,
                level=anomaly.level,
                z_score=anomaly.z_score,
                current_errors=anomaly.current_errors,
                detail=anomaly.detail,
            )

            # ── Smart Patrol Cooldown for Known Routine Noise ──
            # If this is a routine concrete_exception on a flat baseline (z_score < 2.0),
            # check if the previous completed task within 60 minutes already verified it as non-alertable.
            # Safety invariants: Never cool down if z_score >= 2.0 (volume spike), if errors surge,
            # or if the previous diagnosis was an active alert (should_notify / P0 / P1).
            if anomaly.trigger == "concrete_exception" and anomaly.z_score < 2.0:
                is_cooldown, cooldown_reason = await _check_patrol_cooldown(
                    session=session,
                    biz=biz,
                    current_errors=anomaly.current_errors,
                    current_evidence_refs=anomaly.evidence_refs,
                    cooldown_minutes=60,
                )
                if is_cooldown:
                    logger.info(
                        "patrol_suppressed_known_noise_cooldown",
                        business_line=biz.name,
                        reason=cooldown_reason,
                        faults=anomaly.concrete_faults,
                        current_errors=anomaly.current_errors,
                    )
                    session.add(LogAnalysisTask(
                        tenant_id=biz.tenant_id,
                        business_line_id=biz.id,
                        task_type="scheduled",
                        status="completed",
                        time_from=since,
                        time_to=now,
                        query_params=json.dumps({"patrol": metadata, "cooldown_suppressed": True, "reason": cooldown_reason}),
                        log_count=anomaly.current_errors,
                        completed_at=now,
                        error_message=f"巡检跳过：常态业务报错处于冷却期（{cooldown_reason}），上轮诊断无系统故障，免重复调用 AI",
                    ))
                    await session.commit()
                    return

            # Create patrol task with anomaly metadata
            task = LogAnalysisTask(
                tenant_id=biz.tenant_id,
                business_line_id=biz.id,
                task_type="scheduled",
                status="pending",
                time_from=min(since, now - timedelta(minutes=settings.effective_lookback_minutes)),
                time_to=now,
                query_params=json.dumps({"patrol": metadata, "severity": "error" if anomaly.concrete_faults else biz.severity_threshold}),
            )
            session.add(task)
            await session.flush()
            await session.commit()

            run_analysis_task.delay(task.id)
            logger.info(
                "patrol_task_created",
                business_line=biz.name,
                task_id=task.id,
                anomaly_level=anomaly.level,
                z_score=anomaly.z_score,
            )

            # Phase-1 Instant Flash Alert (does not wait for LLM inference)
            try:
                await _maybe_send_flash_alert(
                    biz=biz,
                    anomaly=anomaly,
                    task_id=task.id,
                    since=since,
                    now=now,
                    settings=settings,
                )
            except Exception as flash_err:
                logger.warning(
                    "flash_alert_failed",
                    business_line=biz.name,
                    task_id=task.id,
                    error=str(flash_err),
                )
            return  # Realtime anomaly handled — skip predictive check

        session.add(LogAnalysisTask(
            tenant_id=biz.tenant_id, business_line_id=biz.id,
            task_type="scheduled", status="completed", time_from=since, time_to=now,
            query_params=json.dumps({"patrol": metadata}),
            log_count=anomaly.current_errors, completed_at=now,
            error_message="未触发诊断：未发现数量突增或明确异常",
        ))
        await session.commit()

        # ── Predictive Alerting ───────────────────────────
        # Z-Score is normal now, but check if trend is rising toward threshold
        predict_kwargs: dict = {
            "index_pattern": biz.es_index_pattern,
            "severity_threshold": biz.severity_threshold,
        }
        if biz_ds_id:
            predict_kwargs["data_source_id"] = biz_ds_id
        prediction = await trend_predictor.predict(**predict_kwargs)

        if prediction.predicted_level in ("warning", "critical") and prediction.trend_direction == "rising":
            logger.warning(
                "patrol_predictive_alert",
                business_line=biz.name,
                predicted_level=prediction.predicted_level,
                trend_slope=prediction.trend_slope,
                predicted_errors_30m=prediction.predicted_errors_30m,
                confidence=prediction.confidence,
                detail=prediction.detail,
            )
            await _fire_predictive_alert(biz, prediction, now, session)
        else:
            logger.info(
                "patrol_skipped_no_anomaly",
                business_line=biz.name,
                z_score=anomaly.z_score,
                current_errors=anomaly.current_errors,
                baseline_mean=anomaly.baseline_mean,
                predicted_level=prediction.predicted_level,
                trend_direction=prediction.trend_direction,
            )


async def _check_patrol_cooldown(
    session,
    biz,
    current_errors: int,
    current_evidence_refs: list[dict] | None = None,
    cooldown_minutes: int = 60,
) -> tuple[bool, str]:
    """
    Check if routine concrete_exception patrol can be safely cooled down.

    Safety invariants (NEVER cool down if):
    1. Error count surged (> 2.0x of previous task error count).
    2. A brand-new exception fingerprint (event_key) appeared that was not in
       the previous analyzed patrol window.
    3. The previous task triggered an active alert (should_notify=True or priority='P0'/'P1').
    4. The cooldown window (e.g. 60m) has elapsed since the last AI diagnosis.
    5. There was no previous completed task in the window.

    Returns (is_cooldown, reason).
    """
    from datetime import datetime, timezone, timedelta
    from sqlalchemy import select
    from logmind.domain.analysis.models import LogAnalysisTask

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=cooldown_minutes)

    stmt = (
        select(LogAnalysisTask)
        .where(
            LogAnalysisTask.business_line_id == biz.id,
            LogAnalysisTask.status == "completed",
            LogAnalysisTask.token_usage > 0,
            LogAnalysisTask.completed_at >= cutoff,
        )
        .order_by(LogAnalysisTask.completed_at.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    last_task = result.scalar_one_or_none()

    if not last_task:
        return False, "no_recent_analysis"

    # Inspect last task outcome
    qp = {}
    try:
        qp = json.loads(last_task.query_params or "{}")
    except Exception:
        pass

    delivery = qp.get("delivery", {})
    decision = delivery.get("context", {}).get("priority_decision", {})
    should_notify = decision.get("should_notify", False)
    priority = decision.get("priority", "P2")

    # If previous task triggered a real alert (should_notify or P0/P1), do NOT cool down
    if should_notify or priority in ("P0", "P1"):
        return False, f"previous_task_alerted_{priority}"

    # Check for sudden volume surge: if current errors doubled compared to last patrol's raw error count
    last_patrol = qp.get("patrol", {})
    last_errors = last_patrol.get("current_errors") or last_task.log_count or 1
    if current_errors > max(last_errors * 2, 50):
        return False, f"error_count_surge_{last_errors}_to_{current_errors}"

    # Check for brand-new exception fingerprints: NEVER suppress if a new fault type appears
    current_keys = {
        ref.get("key") for ref in (current_evidence_refs or [])
        if isinstance(ref, dict) and ref.get("key")
    }
    last_keys = {
        ref.get("key") for ref in (last_patrol.get("evidence_refs") or [])
        if isinstance(ref, dict) and ref.get("key")
    }
    if current_keys and last_keys:
        new_keys = current_keys - last_keys
        if new_keys:
            return False, f"new_fault_fingerprint_detected_{len(new_keys)}"

    last_comp = last_task.completed_at
    if last_comp and last_comp.tzinfo is None:
        last_comp = last_comp.replace(tzinfo=timezone.utc)
    elapsed_mins = int((datetime.now(timezone.utc) - (last_comp or cutoff)).total_seconds() / 60)
    return True, f"last_task_{str(last_task.id)[:8]}_non_alertable_{elapsed_mins}m_ago"


async def _fire_predictive_alert(biz, prediction, now, session):
    """
    Write a predictive AlertHistory record when trend forecasting signals
    an upcoming threshold breach. Does NOT trigger AI analysis — this is
    a lightweight early-warning signal only.

    Deduplication: skip if a predictive alert for this business line was
    already fired in the last 60 minutes to avoid alert storms.
    """
    from datetime import timedelta

    from sqlalchemy import select

    from logmind.domain.alert.models import AlertHistory

    # Dedup: skip if we already fired a predictive alert recently
    recent_cutoff = now - timedelta(minutes=60)
    existing = (
        await session.execute(
            select(AlertHistory).where(
                AlertHistory.business_line_id == biz.id,
                AlertHistory.alert_type == "predictive",
                AlertHistory.fired_at >= recent_cutoff,
            ).limit(1)
        )
    ).scalar_one_or_none()

    if existing:
        logger.debug(
            "predictive_alert_dedup_skip",
            business_line=biz.name,
            last_fired=existing.fired_at.isoformat(),
        )
        return

    severity = prediction.predicted_level  # warning / critical
    priority = "P1" if severity == "critical" else "P2"
    confidence_pct = int(prediction.confidence * 100)

    message = (
        f"[预测告警] {biz.name} 错误趋势持续上升，"
        f"预计未来30分钟约 {prediction.predicted_errors_30m:.0f} 条错误"
        f"（当前 {prediction.current_rate:.0f}/h，基线 {prediction.baseline_mean:.0f}/h）。"
        f"置信度 {confidence_pct}%。{prediction.detail}"
    )

    # Send predictive webhook notification
    notify_success = False
    try:
        from logmind.domain.alert.channels.webhook import notify_predictive_alert
        notify_success = await notify_predictive_alert(
            business_line=biz.name,
            severity=severity,
            priority=priority,
            predicted_errors_30m=prediction.predicted_errors_30m,
            current_rate=prediction.current_rate,
            baseline_mean=prediction.baseline_mean,
            confidence_pct=confidence_pct,
            detail=prediction.detail,
            webhook_url=biz.webhook_url,
        )
    except Exception as ne:
        logger.error("predictive_alert_notification_failed", error=str(ne))

    import json
    notify_res = {"status": "sent" if notify_success else "failed"}

    alert_record = AlertHistory(
        alert_rule_id=None,
        analysis_task_id=None,
        tenant_id=biz.tenant_id,
        business_line_id=biz.id,
        status="fired",
        severity=severity,
        message=message,
        notify_result=json.dumps(notify_res),
        fired_at=now,
        priority=priority,
        alert_type="predictive",
    )
    session.add(alert_record)
    await session.flush()

    logger.info(
        "predictive_alert_fired",
        business_line=biz.name,
        severity=severity,
        predicted_errors_30m=prediction.predicted_errors_30m,
        confidence=prediction.confidence,
        alert_id=alert_record.id,
        notify_status=notify_res["status"],
    )


async def _evaluate_keyword_alert_rules(session, biz, since: datetime, now: datetime) -> int:
    """
    Evaluate active `keyword` AlertRules for a business line during patrol.

    Keyword rules bypass the AI concrete_fault / critical gates so high-value
    business validation errors (e.g. unresolved SMS template placeholders)
    trigger immediate webhook notifications with per-rule cooldown deduplication.
    """
    from sqlalchemy import select

    import inspect

    from logmind.core.elasticsearch import get_es_client, get_log_client
    from logmind.domain.alert.channels.webhook import notify_keyword_rule_alert
    from logmind.domain.alert.models import AlertHistory, AlertRule

    rules = (
        await session.execute(
            select(AlertRule).where(
                AlertRule.business_line_id == biz.id,
                AlertRule.is_active == True,
                AlertRule.rule_type == "keyword",
            )
        )
    ).scalars().all()

    if not rules:
        return 0

    biz_ds_id = getattr(biz, "data_source_id", None)
    es = await get_log_client(biz_ds_id) if biz_ds_id else get_es_client()
    if inspect.isawaitable(es):
        es = await es
    fired_count = 0

    for rule in rules:
        try:
            cond = json.loads(rule.conditions or "{}")
        except Exception:
            cond = {}

        raw_keywords = cond.get("keywords")
        if isinstance(raw_keywords, str):
            keywords = [raw_keywords.strip()] if raw_keywords.strip() else []
        elif isinstance(raw_keywords, list):
            keywords = [str(k).strip() for k in raw_keywords if str(k).strip()]
        else:
            single = str(cond.get("keyword") or "").strip()
            keywords = [single] if single else []

        if not keywords:
            continue

        min_count = max(int(cond.get("min_count", 1)), 1)
        cooldown_minutes = max(int(cond.get("cooldown_minutes", 15)), 1)

        recent = (
            await session.execute(
                select(AlertHistory)
                .where(
                    AlertHistory.alert_rule_id == rule.id,
                    AlertHistory.fired_at >= now - timedelta(minutes=cooldown_minutes),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if recent is not None:
            logger.debug(
                "keyword_rule_cooldown_skip",
                rule_id=rule.id,
                rule_name=rule.name,
                business_line=biz.name,
            )
            continue

        query = {
            "size": 5,
            "timeout": "6s",
            "_source": ["message", "query", "class", "content", "msg", "@timestamp"],
            "sort": [{"@timestamp": {"order": "desc"}}],
            "query": {
                "bool": {
                    "filter": [
                        {"range": {"@timestamp": {"gte": since.isoformat(), "lt": now.isoformat()}}},
                        {
                            "bool": {
                                "should": [
                                    {"match_phrase": {field: kw}}
                                    for kw in keywords
                                    for field in ("message", "query")
                                ],
                                "minimum_should_match": 1,
                            }
                        },
                    ]
                }
            },
        }

        resp = await es.search(index=biz.es_index_pattern, body=query)
        hits_obj = resp.get("hits", {})
        total_raw = hits_obj.get("total", 0)
        total = total_raw.get("value", 0) if isinstance(total_raw, dict) else int(total_raw or 0)
        if total < min_count:
            continue

        from logmind.domain.log.service import LogService

        samples = []
        for hit in hits_obj.get("hits", []):
            src = hit.get("_source", {})
            msg = LogService._extract_message(src)
            if msg:
                samples.append(str(msg))

        webhook_url = biz.webhook_url
        try:
            channels = json.loads(rule.notify_channels or "[]")
            if isinstance(channels, list):
                for ch in channels:
                    if isinstance(ch, str) and ch.startswith("http"):
                        webhook_url = ch
                        break
                    if isinstance(ch, dict) and ch.get("webhook_url"):
                        webhook_url = ch["webhook_url"]
                        break
        except Exception:
            pass

        notify_ok = await notify_keyword_rule_alert(
            rule_name=rule.name,
            business_line=biz.name,
            severity=rule.severity or "critical",
            keywords=keywords,
            hit_count=total,
            samples=samples,
            time_from=since,
            time_to=now,
            webhook_url=webhook_url,
        )

        priority = "P1" if (rule.severity or "").lower() in ("critical", "error") else "P2"
        summary_msg = f"[关键词告警:{rule.name}] {biz.name} 命中 {total} 条 ({', '.join(keywords)})"
        session.add(
            AlertHistory(
                alert_rule_id=rule.id,
                analysis_task_id=None,
                tenant_id=biz.tenant_id,
                business_line_id=biz.id,
                status="fired",
                severity=rule.severity or "critical",
                message=summary_msg,
                notify_result=json.dumps({"status": "sent" if notify_ok else "failed"}),
                fired_at=now,
                priority=priority,
                alert_type="keyword",
            )
        )
        await session.flush()
        await session.commit()
        fired_count += 1
        logger.info(
            "keyword_rule_alert_fired",
            rule_id=rule.id,
            rule_name=rule.name,
            business_line=biz.name,
            hit_count=total,
            notify_ok=notify_ok,
        )

    return fired_count


async def _maybe_send_flash_alert(
    biz,
    anomaly,
    task_id: str,
    since: datetime,
    now: datetime,
    settings,
) -> bool:
    """
    Phase-1 Instant Flash Alert:
    When a high-confidence anomaly is detected on an AI-enabled service, send a
    fast alert immediately (0s LLM wait) with per-service Redis cooldown, while
    Phase-2 AI root-cause analysis runs asynchronously in the background.
    """
    if not getattr(settings, "analysis_flash_alert_enabled", True):
        return False
    if not getattr(biz, "ai_enabled", True):
        return False

    is_core = bool(getattr(biz, "is_core_path", False)) or (
        int(getattr(biz, "business_weight", 5) or 5)
        >= int(getattr(settings, "analysis_fast_patrol_min_weight", 8))
    )
    core_only = bool(getattr(settings, "analysis_flash_alert_core_only", True))
    if core_only and not is_core and getattr(anomaly, "level", "") != "critical":
        return False

    webhook_url = getattr(biz, "webhook_url", "") or getattr(settings, "wechat_webhook_url", "")
    if not webhook_url:
        return False

    # Per-service cooldown to prevent flash alert storms
    cooldown_sec = max(int(getattr(settings, "analysis_flash_alert_cooldown_minutes", 15)), 1) * 60
    try:
        from logmind.core.redis import get_redis_client

        redis_client = get_redis_client()
        acquired = await redis_client.set(f"logmind:flash_alert:{biz.id}", task_id, nx=True, ex=cooldown_sec)
        if not acquired:
            return False
    except Exception:
        pass

    sample_message = ""
    evidence_refs = getattr(anomaly, "evidence_refs", None) or []
    if evidence_refs:
        try:
            from logmind.core.elasticsearch import get_log_client

            es = await get_log_client(getattr(biz, "data_source_id", None))
            ref = evidence_refs[0]
            resp = await es.mget(docs=[{"_index": ref["index"], "_id": ref["id"]}])
            docs = resp.get("docs", [])
            if docs and docs[0].get("found"):
                from logmind.domain.log.service import LogService

                sample_message = LogService._extract_message(docs[0].get("_source") or {})[:300]
        except Exception:
            sample_message = ""

    from logmind.domain.alert.channels.webhook import notify_flash_alert

    effective_errors = max(
        int(getattr(anomaly, "current_errors", 0) or 0),
        int(getattr(anomaly, "concrete_faults", 0) or 0),
    )
    sent = await notify_flash_alert(
        business_line=biz.name,
        level=getattr(anomaly, "level", "warning") or "warning",
        current_errors=effective_errors,
        baseline_mean=float(getattr(anomaly, "baseline_mean", 0.0) or 0.0),
        trigger=getattr(anomaly, "trigger", "") or "",
        detail=getattr(anomaly, "detail", "") or "",
        task_id=task_id,
        time_from=since,
        time_to=now,
        sample_message=sample_message,
        webhook_url=webhook_url,
    )
    logger.info(
        "flash_alert_sent",
        business_line=biz.name,
        task_id=task_id,
        sent=sent,
        level=getattr(anomaly, "level", ""),
    )
    return sent
