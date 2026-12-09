"""
Alert Domain — API Router
"""

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from logmind.core.dependencies import CurrentUser, DBSession
from logmind.domain.alert.models import AlertHistory, AlertRule
from logmind.domain.tenant.access import get_active_business_line_or_404
from logmind.shared.base_repository import BaseRepository
from logmind.shared.base_schema import MessageResponse, PaginatedResponse
from logmind.shared.pagination import PaginationParams, get_pagination

router = APIRouter(prefix="/alerts", tags=["Alerts"])
rule_repo = BaseRepository(AlertRule)
history_repo = BaseRepository(AlertHistory)


# ── Alert Rules ──────────────────────────────────────────
from pydantic import BaseModel, Field
from logmind.shared.base_schema import BaseSchema


class AlertRuleCreate(BaseModel):
    business_line_id: str
    name: str = Field(..., max_length=100)
    description: str = ""
    rule_type: str = Field(..., pattern=r"^(keyword|pattern|ai_anomaly|threshold)$")
    conditions: dict = Field(default_factory=dict)
    severity: str = Field("warning", pattern=r"^(critical|warning|info)$")
    notify_channels: list[str] = Field(default_factory=list)
    cron_expression: str = "*/30 * * * *"


class AlertRuleResponse(BaseSchema):
    id: str
    tenant_id: str
    business_line_id: str
    name: str
    rule_type: str
    severity: str
    cron_expression: str
    is_active: bool
    created_at: datetime


class AlertHistoryResponse(BaseSchema):
    id: str
    alert_rule_id: str | None
    analysis_task_id: str | None
    business_line_id: str | None = None
    status: str
    severity: str
    priority: str
    alert_type: str = "realtime"
    message: str
    fired_at: datetime
    acked_at: datetime | None
    acked_by: str | None
    resolved_at: datetime | None
    resolved_by: str | None


@router.post("/rules", response_model=AlertRuleResponse, status_code=201)
async def create_alert_rule(
    req: AlertRuleCreate, session: DBSession, user: CurrentUser
):
    """Create an alert rule."""
    await get_active_business_line_or_404(
        session,
        user.tenant_id,
        req.business_line_id,
    )

    rule = AlertRule(
        tenant_id=user.tenant_id,
        business_line_id=req.business_line_id,
        name=req.name,
        description=req.description,
        rule_type=req.rule_type,
        conditions=json.dumps(req.conditions),
        severity=req.severity,
        notify_channels=json.dumps(req.notify_channels),
        cron_expression=req.cron_expression,
    )
    rule = await rule_repo.create(session, rule)
    return AlertRuleResponse.model_validate(rule)


@router.get("/rules", response_model=PaginatedResponse)
async def list_alert_rules(session: DBSession, user: CurrentUser):
    """List alert rules for current tenant."""
    items = await rule_repo.get_all(session, tenant_id=user.tenant_id)
    total = await rule_repo.count(session, tenant_id=user.tenant_id)
    return PaginatedResponse.create(
        items=[AlertRuleResponse.model_validate(r) for r in items],
        total=total, page=1, page_size=50,
    )


@router.get("/history", response_model=PaginatedResponse)
async def list_alert_history(
    session: DBSession,
    user: CurrentUser,
    pagination: PaginationParams = Depends(get_pagination),
):
    """List alert history for current tenant."""
    items = await history_repo.get_all(
        session,
        tenant_id=user.tenant_id,
        offset=pagination.offset,
        limit=pagination.limit,
    )
    total = await history_repo.count(session, tenant_id=user.tenant_id)
    return PaginatedResponse.create(
        items=[AlertHistoryResponse.model_validate(h) for h in items],
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


# ── Alert Acknowledge & Resolve ──────────────────────────

@router.post("/history/{alert_id}/ack", response_model=AlertHistoryResponse)
async def acknowledge_alert(
    alert_id: str, session: DBSession, user: CurrentUser
):
    """
    Acknowledge an alert — marks it as seen by on-call.

    This feeds into the priority self-learning system:
    alerts that are frequently ACK'd receive positive
    historical adjustment (+score), while ignored alerts
    get negative adjustment (-score).
    """
    alert = await history_repo.get_by_id(session, alert_id, tenant_id=user.tenant_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    if alert.status not in ("fired",):
        raise HTTPException(status_code=400, detail=f"Cannot ACK alert in status: {alert.status}")

    alert.status = "acknowledged"
    alert.acked_at = datetime.now(timezone.utc)
    alert.acked_by = user.sub
    await session.flush()

    return AlertHistoryResponse.model_validate(alert)


@router.post("/history/{alert_id}/resolve", response_model=AlertHistoryResponse)
async def resolve_alert(
    alert_id: str, session: DBSession, user: CurrentUser
):
    """
    Resolve an alert — marks the issue as fixed.

    Resolved alerts contribute to the experience knowledge base.
    If an auto-ACK'd alert is resolved quickly, it boosts future
    priority scoring for similar patterns.
    """
    alert = await history_repo.get_by_id(session, alert_id, tenant_id=user.tenant_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    if alert.status == "resolved":
        raise HTTPException(status_code=400, detail="Alert already resolved")

    alert.status = "resolved"
    alert.resolved_at = datetime.now(timezone.utc)
    alert.resolved_by = user.sub
    # Auto-ack if not yet acknowledged
    if not alert.acked_at:
        alert.acked_at = alert.resolved_at
        alert.acked_by = user.sub
    await session.flush()

    return AlertHistoryResponse.model_validate(alert)


class BatchAlertRequest(BaseModel):
    alert_ids: list[str] = Field(..., description="List of alert IDs to operate on")


@router.post("/history/batch-ack", response_model=MessageResponse)
async def batch_acknowledge_alerts(
    req: BatchAlertRequest, session: DBSession, user: CurrentUser
):
    """
    Batch acknowledge alerts — marks multiple alerts as seen by on-call.
    """
    from sqlalchemy import select

    if not req.alert_ids:
        return MessageResponse(message="未提供告警 ID 列表")

    stmt = select(AlertHistory).where(
        AlertHistory.id.in_(req.alert_ids),
        AlertHistory.tenant_id == user.tenant_id,
        AlertHistory.status == "fired",
    )
    result = await session.execute(stmt)
    alerts = result.scalars().all()

    now = datetime.now(timezone.utc)
    count = 0
    for alert in alerts:
        alert.status = "acknowledged"
        alert.acked_at = now
        alert.acked_by = user.sub
        count += 1

    await session.flush()
    return MessageResponse(message=f"成功确认 {count} 条告警记录")


@router.post("/history/batch-resolve", response_model=MessageResponse)
async def batch_resolve_alerts(
    req: BatchAlertRequest, session: DBSession, user: CurrentUser
):
    """
    Batch resolve alerts — marks multiple alerts as fixed/resolved.
    """
    from sqlalchemy import select

    if not req.alert_ids:
        return MessageResponse(message="未提供告警 ID 列表")

    stmt = select(AlertHistory).where(
        AlertHistory.id.in_(req.alert_ids),
        AlertHistory.tenant_id == user.tenant_id,
        AlertHistory.status != "resolved",
    )
    result = await session.execute(stmt)
    alerts = result.scalars().all()

    now = datetime.now(timezone.utc)
    count = 0
    for alert in alerts:
        alert.status = "resolved"
        alert.resolved_at = now
        alert.resolved_by = user.sub
        # Auto-ack if not yet acknowledged
        if not alert.acked_at:
            alert.acked_at = now
            alert.acked_by = user.sub
        count += 1

    await session.flush()
    return MessageResponse(message=f"成功解决 {count} 条告警记录")


class AlertFeedbackRequest(BaseModel):
    feedback_type: str = Field(..., pattern=r"^(confirmed|false_positive|resolved)$")
    noise_pattern: str | None = Field(
        None,
        max_length=300,
        description="Optional keyword/pattern to append to BusinessLine.noise_patterns when marking false_positive.",
    )
    reason: str = Field("", max_length=300)


class AlertFeedbackResponse(BaseSchema):
    alert_id: str
    status: str
    feedback_type: str
    noise_rule_added: bool = False
    business_line_id: str | None = None
    message: str


@router.post("/history/{alert_id}/feedback", response_model=AlertFeedbackResponse)
async def submit_alert_feedback(
    alert_id: str,
    req: AlertFeedbackRequest,
    session: DBSession,
    user: CurrentUser,
):
    """
    One-click alert feedback loop:
    - confirmed: acknowledges alert (positive signal for priority learning)
    - resolved: marks alert resolved
    - false_positive: marks alert resolved and optionally appends `noise_pattern`
      to the owning BusinessLine.noise_patterns for 0-token future suppression.
    """
    from logmind.domain.analysis.models import LogAnalysisTask
    from logmind.domain.tenant.models import BusinessLine

    alert = await history_repo.get_by_id(session, alert_id, tenant_id=user.tenant_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    now = datetime.now(timezone.utc)
    if req.feedback_type == "confirmed":
        if alert.status == "fired":
            alert.status = "acknowledged"
            alert.acked_at = now
            alert.acked_by = user.sub
    else:
        alert.status = "resolved"
        alert.resolved_at = now
        alert.resolved_by = user.sub
        if not alert.acked_at:
            alert.acked_at = now
            alert.acked_by = user.sub

    # Resolve target business_line_id from alert or linked analysis task
    biz_id = alert.business_line_id
    if not biz_id and alert.analysis_task_id:
        task = await session.get(LogAnalysisTask, alert.analysis_task_id)
        if task and task.tenant_id == user.tenant_id:
            biz_id = task.business_line_id

    noise_rule_added = False
    pattern_clean = (req.noise_pattern or "").strip()
    if req.feedback_type == "false_positive" and pattern_clean and biz_id:
        biz = await session.get(BusinessLine, biz_id)
        if biz and biz.tenant_id == user.tenant_id:
            try:
                existing_patterns = json.loads(biz.noise_patterns or "[]")
                if not isinstance(existing_patterns, list):
                    existing_patterns = []
            except Exception:
                existing_patterns = []

            already_exists = any(
                isinstance(p, dict) and str(p.get("pattern", "")).strip() == pattern_clean
                for p in existing_patterns
            )
            if not already_exists:
                existing_patterns.append(
                    {
                        "pattern": pattern_clean,
                        "category": "user_feedback",
                        "reason": req.reason.strip() or "告警反馈一键标记误报",
                    }
                )
                biz.noise_patterns = json.dumps(existing_patterns, ensure_ascii=False)
                noise_rule_added = True

    await session.flush()

    msg = "反馈已记录"
    if noise_rule_added:
        msg = "已标记误报并自动添加至业务线噪音屏蔽规则"
    elif req.feedback_type == "false_positive":
        msg = "已标记误报并关闭告警"
    elif req.feedback_type == "confirmed":
        msg = "已确认根因"
    elif req.feedback_type == "resolved":
        msg = "已标记修复"

    return AlertFeedbackResponse(
        alert_id=alert.id,
        status=alert.status,
        feedback_type=req.feedback_type,
        noise_rule_added=noise_rule_added,
        business_line_id=biz_id,
        message=msg,
    )
