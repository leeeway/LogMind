"""Tests for deterministic downstream dependency extraction, auto-correlation, and alert attribution."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from logmind.domain.analysis.downstream import (
    extract_downstream_failures,
    extract_downstream_root_hint,
    format_downstream_alert_line,
    match_business_lines_by_hosts,
    normalize_service_token,
)
from logmind.domain.analysis.pipeline import PipelineContext
from logmind.domain.analysis.stages.cross_service import CrossServiceCorrelationStage
from logmind.domain.analysis.stages.prompt_build import PromptBuildStage
from logmind.domain.analysis.tasks import _build_alert_location_summary


REAL_FEIGN_LOG = (
    "[2026-12-25 15:43:58.096] [http-nio-8081-exec-12] [com.example.account.register.service.RealNameAccountService] [595]"
    " - 查询账号实名状态失败: account=demo****01\n"
    "feign.FeignException$InternalServerError: [500] during [GET] to "
    "[http://stage-account-internal-gateway-example-com:8081/realname/checkRealName?account=demo_user_01] "
    "[GatewayFeign#checkRealName(String)]: [{\"status\":500,\"error\":\"Internal Server Error\"}]\n"
    "\tat feign.FeignException.serverErrorStatus(FeignException.java:250)\n"
)

REAL_GATEWAY_HTML_500_LOG = (
    "[2026-12-25 15:43:52.806] [http-nio-8081-exec-212] [ERROR] - Servlet.service() threw exception "
    "[nested exception is com.alibaba.fastjson.JSONException: syntax error, pos 1, line 1, column 2"
    "<!DOCTYPE html PUBLIC \"-//W3C//DTD XHTML 1.0 Strict//EN\" \"http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd\">]"
)

REAL_REST_TIMEOUT_LOG = (
    'org.springframework.web.client.ResourceAccessException: I/O error on POST request for '
    '"http://reginfo.example.com/api/RealName/Verify?account=demo": connect timed out; nested exception is '
    'java.net.SocketTimeoutException: connect timed out'
)


def test_extract_downstream_failures_feign_and_strips_query():
    targets = extract_downstream_failures(REAL_FEIGN_LOG)
    assert len(targets) == 1
    item = targets[0]
    assert item["protocol"] == "feign"
    assert item["target_host"] == "stage-account-internal-gateway-example-com"
    assert item["target_path"] == "/realname/checkRealName"
    assert "demo_user_01" not in item["target_label"]
    assert item["status"] == 500
    assert item["client"] == "GatewayFeign#checkRealName"
    assert item["error_kind"] == "http_5xx"

    line = format_downstream_alert_line(targets)
    assert "stage-account-internal-gateway-example-com/realname/checkRealName" in line
    assert "HTTP 500" in line
    assert "GatewayFeign#checkRealName" in line
    assert "当前服务受下游牵连" in line


def test_extract_downstream_failures_rest_timeout():
    targets = extract_downstream_failures(REAL_REST_TIMEOUT_LOG)
    assert len(targets) == 1
    assert targets[0]["target_host"] == "reginfo.example.com"
    assert targets[0]["target_path"] == "/api/RealName/Verify"
    assert targets[0]["error_kind"] == "timeout"
    assert "account=" not in targets[0]["target_label"]


def test_normalize_and_match_k8s_service_to_business_line():
    assert (
        normalize_service_token("stage-account-internal-gateway-example-com")
        == "stage-account-internal-gateway.example.com"
    )
    assert (
        normalize_service_token("master-stage-account-internal-gateway.example.com*")
        == "stage-account-internal-gateway.example.com"
    )

    biz_gateway = SimpleNamespace(
        id="biz-gw",
        name="账号内部网关",
        es_index_pattern="master-stage-account-internal-gateway.example.com*",
        language="java",
    )
    biz_other = SimpleNamespace(
        id="biz-pay",
        name="计费支付",
        es_index_pattern="master-stage-billing-pay.example.com*",
        language="java",
    )
    matched = match_business_lines_by_hosts(
        ["stage-account-internal-gateway-example-com"],
        [biz_gateway, biz_other],
        exclude_ids={"biz-reg"},
    )
    assert [b.id for b in matched] == ["biz-gw"]


def test_extract_downstream_root_hint_html_and_timeout():
    hint_html = extract_downstream_root_hint([REAL_GATEWAY_HTML_500_LOG])
    assert "返回HTML错误页(非JSON)" in hint_html
    assert "JSONException" in hint_html

    hint_timeout = extract_downstream_root_hint([REAL_REST_TIMEOUT_LOG])
    assert "reginfo.example.com/api/RealName/Verify" in hint_timeout
    assert "connect timed out" in hint_timeout


@pytest.mark.asyncio
async def test_cross_service_auto_discovers_downstream_without_manual_config(monkeypatch):
    biz_gateway = SimpleNamespace(
        id="biz-gw",
        name="stage-account-internal-gateway",
        es_index_pattern="master-stage-account-internal-gateway.example.com*",
        language="java",
    )

    class _FakeScalarResult:
        def scalars(self):
            return self

        def all(self):
            return [biz_gateway]

    class _FakeSession:
        async def execute(self, _stmt):
            return _FakeScalarResult()

    @asynccontextmanager
    async def fake_db_context():
        yield _FakeSession()

    monkeypatch.setattr("logmind.core.database.get_db_context", fake_db_context)

    log_service = MagicMock()
    log_service.search_logs = AsyncMock(
        return_value=SimpleNamespace(
            total=14489,
            logs=[SimpleNamespace(raw={"message": REAL_GATEWAY_HTML_500_LOG})],
        )
    )

    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-reg-500",
        business_line_id="biz-reg",
        business_line_name="游戏社区-账号注册v5",
        es_index_pattern="master-stage-account-register-service.example.com*",
        domain="stage-account-register-service.example.com",
        language="java",
        log_count=14514,
        processed_logs=REAL_FEIGN_LOG,
        related_services={},  # Intentionally empty — auto-discovery must kick in!
        time_from=datetime(2026, 12, 25, 7, 26, tzinfo=timezone.utc),
        time_to=datetime(2026, 12, 25, 7, 47, tzinfo=timezone.utc),
    )

    stage = CrossServiceCorrelationStage(log_service=log_service)
    ctx = await stage.execute(ctx)

    assert len(ctx.log_metadata["downstream_targets"]) == 1
    assert len(ctx.correlated_errors) == 1
    assert ctx.correlated_errors[0]["service_name"] == "stage-account-internal-gateway"
    assert ctx.correlated_errors[0]["error_count"] == 14489
    summaries = ctx.log_metadata["downstream_correlated_summary"]
    assert len(summaries) == 1
    assert "返回HTML错误页(非JSON)" in summaries[0]["hint"]


@pytest.mark.asyncio
async def test_prompt_build_injects_downstream_attribution_guidance(monkeypatch):
    prompt_engine = MagicMock()
    prompt_engine.render.return_value = ("sys", "user")
    prompt_repo = MagicMock()
    prompt_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(id="tpl-1"))

    @asynccontextmanager
    async def fake_db_context():
        yield object()

    monkeypatch.setattr("logmind.core.database.get_db_context", fake_db_context)
    monkeypatch.setattr(
        "logmind.domain.analysis.business_profile.build_profile_context",
        AsyncMock(return_value=""),
    )

    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-reg-500",
        business_line_id="biz-reg",
        business_line_name="游戏社区-账号注册v5",
        es_index_pattern="master-stage-account-register-service.example.com*",
        prompt_template_id="tpl-1",
        language="java",
        log_metadata={
            "downstream_targets": extract_downstream_failures(REAL_FEIGN_LOG),
        },
    )

    stage = PromptBuildStage(prompt_engine=prompt_engine, prompt_repo=prompt_repo)
    ctx = await stage.execute(ctx)

    assert "下游依赖调用异常（自动识别）" in ctx.user_prompt
    assert "stage-account-internal-gateway-example-com/realname/checkRealName" in ctx.user_prompt
    assert "不要误判为当前服务自身 Bug" in ctx.user_prompt


def test_alert_summary_surfaces_downstream_dependency_and_root_hint():
    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-reg-500",
        business_line_id="biz-reg",
        business_line_name="游戏社区-账号注册v5",
        es_index_pattern="master-stage-account-register-service.example.com*",
        domain="stage-account-register-service.example.com",
        language="java",
        processed_logs=REAL_FEIGN_LOG,
        log_metadata={
            "downstream_targets": extract_downstream_failures(REAL_FEIGN_LOG),
            "downstream_correlated_summary": [
                {
                    "service_name": "stage-account-internal-gateway",
                    "error_count": 14489,
                    "hint": "返回HTML错误页(非JSON) / JSONException",
                }
            ],
        },
    )
    alert = {
        "severity": "critical",
        "result_type": "root_cause",
        "content": "内部网关的实名查询接口返回 HTTP 500，Feign 抛出 FeignException$InternalServerError。",
        "confidence_score": 0.95,
        "structured_data": '{"root_service": "RealNameAccountService.supplementHistoricalRealNameTask"}',
        "source_log_refs": "[]",
    }

    summary = _build_alert_location_summary(
        ctx=ctx,
        alert=alert,
        priority_label="🔴 [P0|100.0分]",
        issue_label="",
        reason="",
    )
    assert "下游依赖: stage-account-internal-gateway-example-com/realname/checkRealName (HTTP 500, GatewayFeign#checkRealName) [当前服务受下游牵连]" in summary
    assert "下游异常(stage-account-internal-gateway) (14489条): 返回HTML错误页(非JSON) / JSONException" in summary


@pytest.mark.asyncio
async def test_delivered_unchanged_suppresses_legacy_db_record_without_aliases(monkeypatch):
    from logmind.domain.analysis.fingerprint_stage import delivered_unchanged

    class _EmptyRedis:
        async def get(self, _key):
            return None

        async def setex(self, _key, _ttl, _val):
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _EmptyRedis())
    monkeypatch.setattr(
        "logmind.domain.analysis.fingerprint_stage.persisted_delivery_records",
        AsyncMock(
            return_value={
                "logmind:fingerprint:v2:t1:biz-market:MemcachedClientException:abc": {
                    "priority": "P1",
                    "count": 6,
                }
            }
        ),
    )

    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-market-2",
        business_line_id="biz-market",
        business_line_name="游戏社区-交易集市官网",
        es_index_pattern="master-market.example.net*",
        log_count=3,
        priority_decision={"priority": "P1"},
        log_metadata={
            "fingerprint_keys": ["logmind:fingerprint:v2:t1:biz-market:MemcachedClientException:abc"],
            "fingerprint_counts": {"logmind:fingerprint:v2:t1:biz-market:MemcachedClientException:abc": 3},
            "fingerprint_aliases": {
                "logmind:fingerprint:v2:t1:biz-market:MemcachedClientException:abc": ["v3-alias-1"]
            },
        },
    )

    assert await delivered_unchanged(ctx) is True
    assert ctx.log_metadata["dedup_reason"] == "successful_delivery_unchanged"


def test_extract_downstream_failures_excludes_self_host_inbound_url():
    self_inbound_log = (
        '2026-12-25 20:31:39,491 [60] ERROR LogModule - '
        '{"content":"请求地址：http://market.example.net/Buy/BuyGrid?pageSize=500，HTTP 500，System.NullReferenceException"}'
    )
    # Without exclude_hosts, fallback line scan would pick up the inbound URL
    assert len(extract_downstream_failures(self_inbound_log)) == 1
    # With self host excluded, inbound URL is filtered out while distinct downstream hosts remain
    assert (
        extract_downstream_failures(
            self_inbound_log,
            exclude_hosts=["market.example.net", "master-market.example.net*"],
        )
        == []
    )
    # Distinct downstream domain (api-tong.example.com -> api.tong.example.com) must still be preserved
    distinct_log = (
        "java.net.UnknownHostException: api.tong.example.com "
        "http://api.tong.example.com/MinorEkey/applyList"
    )
    targets = extract_downstream_failures(
        distinct_log,
        exclude_hosts=["api-tong.example.com", "master-api-tong.example.com*"],
    )
    assert len(targets) == 1
    assert targets[0]["target_host"] == "api.tong.example.com"

