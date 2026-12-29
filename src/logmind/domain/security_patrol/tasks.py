"""Celery tasks for automated security probing and block-bypass patrol."""

from __future__ import annotations

from logmind.core.async_task import run_async
from logmind.core.celery_app import celery_app
from logmind.core.config import get_settings
from logmind.core.logging import get_logger
from logmind.domain.alert.channels.webhook import send_webhook_notification
from logmind.domain.security_patrol.detector import security_patrol_service
from logmind.domain.security_patrol.rules import format_security_alert_markdown

logger = get_logger(__name__)


@celery_app.task(name="logmind.domain.security_patrol.tasks.scheduled_security_patrol")
def scheduled_security_patrol() -> dict:
    """Periodic task scanning Ingress/Nginx logs for probing, exposure, and block bypasses."""
    settings = get_settings()
    if not settings.security_patrol_enabled:
        logger.info("security_patrol_disabled")
        return {"status": "disabled", "findings": 0}
    return run_async(_run_scheduled_security_patrol())


async def _run_scheduled_security_patrol() -> dict:
    settings = get_settings()
    findings, window_start, window_end = await security_patrol_service.run_patrol(
        mark_cooldown=False
    )
    if not findings:
        logger.info("security_patrol_clean")
        return {"status": "clean", "findings": 0, "notified": False}

    notify_findings = (
        [f for f in findings if f.priority == "P0"]
        if settings.security_patrol_p0_only
        else findings
    )
    if not notify_findings:
        logger.info(
            "security_patrol_p1_logged_only",
            findings_count=len(findings),
            ips=[f.attacker_ip for f in findings],
        )
        return {
            "status": "logged_only",
            "findings": len(findings),
            "notified": False,
        }

    default_webhook_url = (
        settings.security_patrol_webhook_url
        or settings.http_access_webhook_url
        or settings.wechat_webhook_url
        or ""
    )

    # Route findings by per-source webhook override so secondary clusters can
    # deliver security alerts to their own dedicated chat channel.
    grouped: dict[str, list] = {}
    for finding in notify_findings:
        target = (getattr(finding, "webhook_url", "") or "").strip() or default_webhook_url
        grouped.setdefault(target, []).append(finding)

    any_sent = False
    for target_webhook, group_findings in grouped.items():
        markdown = format_security_alert_markdown(group_findings, window_start, window_end)
        sent = await send_webhook_notification(
            markdown,
            webhook_url=target_webhook or None,
        )
        if sent:
            any_sent = True
            await security_patrol_service.mark_cooled_down(
                group_findings,
                cooldown_minutes=settings.security_patrol_cooldown_minutes,
            )

    logger.info(
        "security_patrol_completed",
        findings_count=len(findings),
        notified_count=len(notify_findings),
        p0_count=sum(1 for f in notify_findings if f.priority == "P0"),
        channels=len(grouped),
        notified=any_sent,
    )
    return {
        "status": "alerted" if any_sent else "detected",
        "findings": len(findings),
        "notified": any_sent,
    }
