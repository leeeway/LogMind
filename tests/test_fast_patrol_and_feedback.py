"""Tests for tiered fast patrol (_msearch batching), Phase-1 flash alert, and alert feedback."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from logmind.core.elasticsearch import KibanaProxyClient, batch_probe_error_counts
from logmind.domain.alert.channels.webhook import _build_flash_alert
from logmind.domain.alert.router import AlertFeedbackRequest, submit_alert_feedback
from logmind.domain.alert.tasks import _maybe_send_flash_alert


@pytest.mark.asyncio
async def test_batch_probe_error_counts_direct_es_uses_single_msearch():
    fake_es = MagicMock()
    fake_es.msearch = AsyncMock(
        return_value={
            "responses": [
                {"hits": {"total": {"value": 0}}},
                {"hits": {"total": {"value": 12}}},
                {"error": {"type": "index_not_found_exception"}},
            ]
        }
    )

    probes = [
        ("svc-a-*", {"size": 0, "query": {"match_all": {}}}),
        ("svc-b-*", {"size": 0, "query": {"match_all": {}}}),
        ("svc-c-*", {"size": 0, "query": {"match_all": {}}}),
    ]
    counts = await batch_probe_error_counts(fake_es, probes)
    assert counts == [0, 12, 0]
    fake_es.msearch.assert_awaited_once()
    sent_searches = fake_es.msearch.call_args.kwargs["searches"]
    assert len(sent_searches) == 6


@pytest.mark.asyncio
async def test_batch_probe_error_counts_kibana_proxy():
    proxy = KibanaProxyClient(base_url="https://kibana.example.com", kibana_space="ops")
    proxy.search = AsyncMock(
        side_effect=[
            {"hits": {"total": {"value": 5}}},
            RuntimeError("timeout"),
        ]
    )

    counts = await batch_probe_error_counts(
        proxy,
        [
            ("svc-a-*", {"size": 0}),
            ("svc-b-*", {"size": 0}),
        ],
    )
    assert counts == [5, 0]
    assert proxy.search.await_count == 2


def test_build_flash_alert_contains_core_fields():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    msg = _build_flash_alert(
        business_line="payment-gateway",
        level="critical",
        current_errors=25,
        baseline_mean=1.5,
        trigger="z_score",
        detail="Error spike Z=6.2",
        task_id="12345678-abcd-efgh",
        time_from=now,
        time_to=now,
        sample_message="java.net.ConnectException: Connection refused",
    )
    assert "秒级异常快报" in msg
    assert "payment-gateway" in msg
    assert "25 条" in msg
    assert "12345678..." in msg
    assert "ConnectException" in msg


@pytest.mark.asyncio
async def test_maybe_send_flash_alert_respects_cooldown_and_core_filter():
    biz_core = SimpleNamespace(
        id="biz-core",
        name="core-gateway",
        ai_enabled=True,
        is_core_path=True,
        business_weight=9,
        webhook_url="https://hooks.example.com/test",
        data_source_id=None,
    )
    anomaly = SimpleNamespace(
        level="warning",
        current_errors=10,
        baseline_mean=1.0,
        trigger="z_score",
        detail="spike",
        evidence_refs=[],
    )
    settings = SimpleNamespace(
        analysis_flash_alert_enabled=True,
        analysis_flash_alert_core_only=True,
        analysis_flash_alert_cooldown_minutes=15,
        analysis_fast_patrol_min_weight=8,
        wechat_webhook_url="",
    )
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(side_effect=[True, False])

    with (
        patch("logmind.core.redis.get_redis_client", return_value=fake_redis),
        patch("logmind.domain.alert.channels.webhook.notify_flash_alert", new=AsyncMock(return_value=True)) as mock_notify,
    ):
        first = await _maybe_send_flash_alert(biz_core, anomaly, "task-1", now, now, settings)
        second = await _maybe_send_flash_alert(biz_core, anomaly, "task-2", now, now, settings)
        assert first is True
        assert second is False
        mock_notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_submit_alert_feedback_adds_deduplicated_noise_pattern():
    alert = SimpleNamespace(
        id="alert-1",
        tenant_id="tenant-1",
        business_line_id="biz-1",
        analysis_task_id=None,
        status="fired",
        acked_at=None,
        acked_by=None,
        resolved_at=None,
        resolved_by=None,
    )
    biz = SimpleNamespace(
        id="biz-1",
        tenant_id="tenant-1",
        noise_patterns="[]",
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=biz)
    user = SimpleNamespace(tenant_id="tenant-1", sub="admin")

    with patch("logmind.domain.alert.router.history_repo.get_by_id", new=AsyncMock(return_value=alert)):
        req = AlertFeedbackRequest(
            feedback_type="false_positive",
            noise_pattern="ThirdPartyDeprecatedWarning",
            reason="Expected warning from retired partner",
        )
        res1 = await submit_alert_feedback("alert-1", req, session, user)
        assert res1.status == "resolved"
        assert res1.noise_rule_added is True
        stored = json.loads(biz.noise_patterns)
        assert len(stored) == 1
        assert stored[0]["pattern"] == "ThirdPartyDeprecatedWarning"

        # Second call with same pattern should not duplicate
        res2 = await submit_alert_feedback("alert-1", req, session, user)
        assert res2.noise_rule_added is False
        assert len(json.loads(biz.noise_patterns)) == 1
