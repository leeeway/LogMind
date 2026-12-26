import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from logmind.domain.alert.channels.webhook import _build_keyword_rule_alert
from logmind.domain.alert.tasks import _evaluate_keyword_alert_rules


@pytest.mark.asyncio
async def test_keyword_alert_rule_fires_and_records_history():
    now = datetime(2026, 12, 3, 3, 0, 0, tzinfo=timezone.utc)
    since = now - timedelta(minutes=10)

    biz = SimpleNamespace(
        id="8cdff304-57c6-4d41-96f3-0cf5d068b2aa",
        tenant_id="d663f2a4-7de5-43f2-ae5d-5e530ced4840",
        name="社区密保v5-消息通知",
        es_index_pattern="master-stage-securityv5-sms.example.com*",
        webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
    )
    rule = SimpleNamespace(
        id="rule-1",
        business_line_id=biz.id,
        name="短信模板占位符残留拦截告警",
        rule_type="keyword",
        conditions=json.dumps({
            "keywords": ["消息模板渲染后仍残留占位符"],
            "min_count": 1,
            "cooldown_minutes": 15,
        }),
        severity="critical",
        notify_channels="[]",
        is_active=True,
    )

    rules_res = MagicMock()
    rules_res.scalars.return_value.all.return_value = [rule]
    cooldown_res = MagicMock()
    cooldown_res.scalar_one_or_none.return_value = None

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[rules_res, cooldown_res])
    session.add = MagicMock()

    es_mock = AsyncMock()
    es_mock.search = AsyncMock(return_value={
        "hits": {
            "total": {"value": 1},
            "hits": [{
                "_source": {
                    "message": "2026-12-03 10:54:18.523 ERROR SendSmsService - 消息模板渲染后仍残留占位符, sourceType:GameGoodsHigherBargain"
                }
            }],
        }
    })

    with patch("logmind.core.elasticsearch.get_es_client", AsyncMock(return_value=es_mock)), \
         patch("logmind.domain.alert.channels.webhook.notify_keyword_rule_alert", AsyncMock(return_value=True)) as notify_mock:
        fired = await _evaluate_keyword_alert_rules(session, biz, since, now)

    assert fired == 1
    notify_mock.assert_awaited_once()
    session.add.assert_called_once()
    history = session.add.call_args[0][0]
    assert history.alert_rule_id == "rule-1"
    assert history.alert_type == "keyword"
    assert history.priority == "P1"


@pytest.mark.asyncio
async def test_keyword_alert_rule_respects_cooldown():
    now = datetime(2026, 12, 3, 3, 5, 0, tzinfo=timezone.utc)
    since = now - timedelta(minutes=10)

    biz = SimpleNamespace(
        id="biz-1", tenant_id="t-1", name="社区密保v5-消息通知",
        es_index_pattern="master-stage-securityv5-sms.example.com*", webhook_url="https://example.com/hook",
    )
    rule = SimpleNamespace(
        id="rule-1", business_line_id=biz.id, name="test", rule_type="keyword",
        conditions=json.dumps({"keywords": ["消息模板渲染后仍残留占位符"], "cooldown_minutes": 15}),
        severity="critical", notify_channels="[]", is_active=True,
    )

    rules_res = MagicMock()
    rules_res.scalars.return_value.all.return_value = [rule]
    cooldown_res = MagicMock()
    cooldown_res.scalar_one_or_none.return_value = SimpleNamespace(id="hist-1")

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[rules_res, cooldown_res])
    es_mock = AsyncMock()

    with patch("logmind.core.elasticsearch.get_es_client", AsyncMock(return_value=es_mock)):
        fired = await _evaluate_keyword_alert_rules(session, biz, since, now)

    assert fired == 0
    es_mock.search.assert_not_awaited()


def test_build_keyword_rule_alert_markdown():
    text = _build_keyword_rule_alert(
        rule_name="短信模板占位符残留拦截告警",
        business_line="社区密保v5-消息通知",
        severity="critical",
        keywords=["消息模板渲染后仍残留占位符"],
        hit_count=1,
        samples=["2026-12-03 10:54:18.523 ERROR 消息模板渲染后仍残留占位符"],
    )
    assert "LogMind 关键词告警" in text
    assert "短信模板占位符残留拦截告警" in text
    assert "命中条数**: 1 条" in text
