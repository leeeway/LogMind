"""Tests for automated security probing, exposure, and block-bypass patrol."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from logmind.domain.security_patrol.detector import SecurityPatrolService
from logmind.domain.security_patrol.rules import (
    evaluate_security_events,
    format_security_alert_markdown,
    parse_access_hit,
)

_TEST_FIN_DOMAINS = (
    "api-billing.example.com,billing.example.com,pay.example.com,"
    "api.pay.example.com,interface.pay.example.com,interface.market.example.com"
)
_TEST_INTERNAL_DOMAINS = "pay.module.example.com,settlement.module.example.com"
_TEST_TRADING_DOMAINS = "market.example.com,api.market.example.com"
_TEST_INGRESS_DOMAINS = "api-billing.example.com,billing.example.com"


def _mk_hit(
    *,
    ip: str = "198.51.100.48",
    client_ip: str = "",
    domain: str = "account.example.com",
    node: str = "ingress-node-1",
    request: str = "GET /user?account=zzzzzzzzz HTTP/1.1",
    status: int = 200,
    body_bytes: int = 448,
    time_local: str = "26/Dec/2026:14:09:37 +0800",
):
    return {
        "_source": {
            "remote_addr": ip,
            "client_ip": client_ip,
            "server_name": domain,
            "host": {"name": node},
            "request": request,
            "status": str(status),
            "body_bytes_sent": str(body_bytes),
            "time_local": time_local,
            "http_user_agent": "Mozilla/5.0",
        }
    }


def test_parse_access_hit_prefers_cdn_client_ip_and_handles_broken_json():
    cdn_hit = _mk_hit(
        ip="203.0.113.10",  # CDN origin IP — must NOT be flagged
        client_ip="198.51.100.48",
        domain="forum.example.com",
        request="GET /forum/thread?id=1 HTTP/1.1",
    )
    rec = parse_access_hit(cdn_hit, source="nginx")
    assert rec is not None
    assert rec.client_ip == "198.51.100.48"
    assert rec.domain == "forum.example.com"

    broken_raw = (
        '{"server_name":"account.example.com","remote_addr":"198.51.100.48",'
        '"request":"GET /user?account=zzzzzzzzz HTTP/1.1","status":"200",'
        '"body_bytes_sent":"448","hostname":"ingress-node-2","bad":"\\u00zz"}'
    )
    rec2 = parse_access_hit(broken_raw)
    assert rec2 is not None
    assert rec2.client_ip == "198.51.100.48"
    assert rec2.path == "/user"
    assert rec2.body_bytes == 448


def test_sensitive_exposure_detects_real_200_and_suppresses_spa_fallback_and_gateway_stub():
    records = [
        parse_access_hit(_mk_hit(body_bytes=448, request="GET /user?account=zzzzzzzzz HTTP/1.1")),
        parse_access_hit(_mk_hit(ip="198.51.100.51", body_bytes=100, request="GET /user?account=zzzzzzzzz HTTP/1.1")),
        parse_access_hit(_mk_hit(ip="198.51.100.52", domain="_", body_bytes=87173, request="GET /.env HTTP/1.1")),
        parse_access_hit(_mk_hit(ip="198.51.100.53", domain="_", body_bytes=140454, request="GET /.git/config HTTP/1.1")),
    ]
    records = [r for r in records if r is not None]

    findings = evaluate_security_events(records)
    assert len(findings) == 1
    assert findings[0].rule_id == "sensitive_exposure"
    assert findings[0].priority == "P0"
    assert findings[0].attacker_ip == "198.51.100.48"
    assert findings[0].body_sizes == [448]


def test_multi_path_same_size_spa_fallback_is_suppressed_while_real_leaks_alert():
    # Unknown Vite/Vue SPA site returning same index.html (~323-333B gzipped) for 3 distinct probe paths -> MUST NOT alert
    spa_records = [
        parse_access_hit(_mk_hit(ip="198.51.100.16", domain="support.example.com", request="GET /.env HTTP/1.1", status=200, body_bytes=323)),
        parse_access_hit(_mk_hit(ip="198.51.100.16", domain="support.example.com", request="GET /.git/config HTTP/1.1", status=200, body_bytes=333)),
        parse_access_hit(_mk_hit(ip="198.51.100.16", domain="support.example.com", request="GET /actuator/env HTTP/1.1", status=200, body_bytes=323)),
    ]
    assert evaluate_security_events([r for r in spa_records if r]) == []

    # Short <128B auth/sign-error JSON stub (e.g. 60B/65B) -> MUST NOT alert as leak
    stub_records = [
        parse_access_hit(_mk_hit(ip="198.51.100.18", domain="api-partner.example.com", request="GET /actuator/env HTTP/1.1", status=200, body_bytes=60)),
        parse_access_hit(_mk_hit(ip="198.51.100.18", domain="api-partner.example.com", request="GET /actuator/env HTTP/1.1", status=200, body_bytes=65)),
    ]
    assert evaluate_security_events([r for r in stub_records if r]) == []

    # Distinct real leaks (different sizes: 412B .env vs 1890B /actuator/env) -> MUST still trigger P0
    real_records = [
        parse_access_hit(_mk_hit(ip="198.51.100.17", domain="api.example.com", request="GET /.env HTTP/1.1", status=200, body_bytes=412)),
        parse_access_hit(_mk_hit(ip="198.51.100.17", domain="api.example.com", request="GET /actuator/env HTTP/1.1", status=200, body_bytes=1890)),
    ]
    findings = evaluate_security_events([r for r in real_records if r])
    assert len(findings) == 1
    assert findings[0].rule_id == "sensitive_exposure"
    assert findings[0].priority == "P0"
    assert findings[0].attacker_ip == "198.51.100.17"


def test_block_bypass_alerts_on_non_403_and_ignores_403():
    records_blocked = [
        parse_access_hit(_mk_hit(status=403, body_bytes=548)),
        parse_access_hit(_mk_hit(status=403, body_bytes=548, node="ingress-node-2")),
    ]
    assert evaluate_security_events(
        [r for r in records_blocked if r],
        blocked_ips={"198.51.100.48"},
    ) == []

    records_bypassed = [
        parse_access_hit(
            _mk_hit(
                status=400,
                body_bytes=143,
                domain="captcha.example.com",
                request="POST /captcha/validate HTTP/1.1",
                node="ingress-node-2",
            )
        ),
    ]
    findings = evaluate_security_events(
        [r for r in records_bypassed if r],
        blocked_ips={"198.51.100.48"},
    )
    assert len(findings) == 1
    assert findings[0].rule_id == "block_bypass"
    assert findings[0].priority == "P0"
    assert "ingress-node-2" in findings[0].nodes


def test_bruteforce_and_exploit_probe_detection_and_markdown_rendering():
    records = []
    for _ in range(60):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="198.51.100.48",
                    domain="captcha.example.com",
                    request="POST /captcha/validate HTTP/1.1",
                    status=400,
                    body_bytes=143,
                )
            )
        )
    for _ in range(6):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="203.0.113.49",
                    domain="forum.example.com",
                    request="GET /utility/convert/data/config.inc.php HTTP/1.1",
                    status=405,
                    body_bytes=559,
                )
            )
        )

    findings = evaluate_security_events([r for r in records if r])
    rule_ids = {f.rule_id for f in findings}
    assert "bruteforce_abuse" in rule_ids
    assert "exploit_probe" in rule_ids

    md = format_security_alert_markdown(
        findings,
        datetime(2026, 12, 26, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 26, 6, 35, tzinfo=UTC),
    )
    assert "安全探测渗透巡检告警" in md
    assert "198.51.100.48" in md
    assert "captcha.example.com" in md
    assert "203.0.113.49" in md


@pytest.mark.asyncio
async def test_service_run_patrol_and_cooldown_dedup(monkeypatch):
    store: dict[str, str] = {}

    class _FakeRedis:
        async def smembers(self, _key):
            return {b"198.51.100.48"}

        async def get(self, key):
            return store.get(key)

        async def setex(self, key, _ttl, val):
            store[key] = val
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _FakeRedis())

    es = MagicMock()
    es.search = AsyncMock(
        side_effect=[
            {"hits": {"hits": [_mk_hit(status=200, body_bytes=448)]}},
            {"hits": {"hits": []}},
            {"hits": {"hits": [_mk_hit(status=200, body_bytes=448)]}},
            {"hits": {"hits": []}},
        ]
    )

    svc = SecurityPatrolService()

    class _FakeHttpResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = b'{"account":"zzzzzzzzz","email":"leak@example.com"}'

    class _FakeBaseResponse:
        status_code = 404
        headers = {"content-type": "text/plain"}
        content = b"Not Found"

    fake_http = MagicMock()
    fake_http.get = AsyncMock(
        side_effect=[
            _FakeHttpResponse(),
            _FakeBaseResponse(),
        ]
    )

    first, _, _ = await svc.run_patrol(
        window_minutes=5, es_client=es, mark_cooldown=True, http_client=fake_http
    )
    assert len(first) == 2
    assert all(f.priority == "P0" for f in first)

    second, _, _ = await svc.run_patrol(
        window_minutes=5, es_client=es, mark_cooldown=True, http_client=fake_http
    )
    assert second == []


@pytest.mark.asyncio
async def test_live_verify_suppresses_spa_html_and_auth_stub_while_confirming_real_leak(monkeypatch):
    store: dict[str, str] = {}

    class _FakeRedis:
        async def get(self, key):
            return store.get(key)

        async def setex(self, key, _ttl, val):
            store[key] = val
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _FakeRedis())
    svc = SecurityPatrolService()

    class _Resp:
        def __init__(self, status_code: int, ct: str, body: bytes):
            self.status_code = status_code
            self.headers = {"content-type": ct}
            self.content = body

    # 1. SPA HTML fallback (www.example.com/.env returning <!doctype html> 1218B) -> suppressed
    spa_client = MagicMock()
    spa_client.get = AsyncMock(
        return_value=_Resp(200, "text/html", b"<!doctype html><html><title>Home</title></html>")
    )
    ok_spa, reason_spa = await svc._verify_live_exposure("www.example.com", "/.env", http_client=spa_client)
    assert ok_spa is False
    assert reason_spa == "html_spa_fallback"

    # 2. Global auth-rejection JSON matching nonexistent baseline -> suppressed
    stub_body = b'{"status":"sign_error","message":"appId required","data":null}'
    stub_client = MagicMock()
    stub_client.get = AsyncMock(
        side_effect=[
            _Resp(200, "application/json", stub_body),
            _Resp(200, "application/json", stub_body),
        ]
    )
    ok_stub, reason_stub = await svc._verify_live_exposure("api.example.com", "/actuator/env", http_client=stub_client)
    assert ok_stub is False
    assert reason_stub == "matches_nonexistent_baseline"

    # 3. Genuine /.env leak differing from 404 baseline -> confirmed True
    leak_client = MagicMock()
    leak_client.get = AsyncMock(
        side_effect=[
            _Resp(200, "text/plain", b"DB_PASSWORD=supersecret\nREDIS_URL=redis://internal:6379/0\n"),
            _Resp(404, "text/plain", b"Not Found"),
        ]
    )
    ok_leak, reason_leak = await svc._verify_live_exposure("leak.example.com", "/.env", http_client=leak_client)
    assert ok_leak is True
    assert reason_leak.startswith("verified_200_")


@pytest.mark.asyncio
async def test_p0_only_suppresses_p1_wechat_spam(monkeypatch):
    from logmind.domain.security_patrol import tasks as sec_tasks
    from logmind.domain.security_patrol.rules import SecurityFinding

    p1_finding = SecurityFinding(
        rule_id="exploit_probe",
        priority="P1",
        title="普通盲扫",
        attacker_ip="203.0.113.49",
        count=10,
        domains=["forum.example.com"],
        sample_paths=["GET /config.inc.php"],
    )
    now = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(
        sec_tasks.security_patrol_service,
        "run_patrol",
        AsyncMock(return_value=([p1_finding], now, now)),
    )
    mock_send = AsyncMock(return_value=True)
    monkeypatch.setattr(sec_tasks, "send_webhook_notification", mock_send)

    result = await sec_tasks._run_scheduled_security_patrol()
    assert result["status"] == "logged_only"
    assert result["notified"] is False
    mock_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_failure_does_not_burn_cooldown_and_p1_escalates_to_p0(monkeypatch):
    from logmind.domain.security_patrol import tasks as sec_tasks
    from logmind.domain.security_patrol.rules import SecurityFinding

    dedup_key = "logmind:security_patrol:dedup:trading_scraper_abuse:198.51.100.88:market.example.com"
    store: dict[str, str] = {dedup_key: "P1"}

    class _FakeRedis:
        async def get(self, key):
            return store.get(key)

        async def setex(self, key, _ttl, val):
            store[key] = val
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _FakeRedis())

    svc = SecurityPatrolService()
    escalated_p0 = SecurityFinding(
        rule_id="trading_scraper_abuse",
        priority="P0",
        title="高流量交易平台接口高频扫货/爬虫抓取",
        attacker_ip="198.51.100.88",
        count=1800,
        domains=["market.example.com"],
    )
    fresh = await svc.filter_uncooled([escalated_p0])
    assert len(fresh) == 1

    now = datetime(2026, 12, 26, 9, 5, tzinfo=UTC)
    monkeypatch.setattr(
        sec_tasks.security_patrol_service,
        "run_patrol",
        AsyncMock(return_value=([escalated_p0], now, now)),
    )
    monkeypatch.setattr(sec_tasks, "send_webhook_notification", AsyncMock(return_value=False))
    res_fail = await sec_tasks._run_scheduled_security_patrol()
    assert res_fail["notified"] is False
    assert store[dedup_key] == "P1"

    monkeypatch.setattr(sec_tasks, "send_webhook_notification", AsyncMock(return_value=True))
    res_ok = await sec_tasks._run_scheduled_security_patrol()
    assert res_ok["notified"] is True
    assert store[dedup_key] == "P0"


def test_financial_internal_and_doc_exposure_rules():
    records = [
        parse_access_hit(_mk_hit(ip="10.20.30.7", domain="pay.module.example.com", request="GET /order HTTP/1.1", status=200, body_bytes=320)),
        parse_access_hit(_mk_hit(ip="203.0.113.30", domain="interface.market.example.com", request="GET /Payment/CheckUserRole?sign=abc HTTP/1.1", status=200, body_bytes=56)),
        parse_access_hit(_mk_hit(ip="203.0.113.201", domain="interface.pay.example.com", request="POST /ThirdPartyPayment/CallBack/ HTTP/1.1", status=200, body_bytes=4)),
        parse_access_hit(_mk_hit(ip="203.0.113.30", domain="pay.module.example.com", request="GET /order HTTP/1.1", status=200, body_bytes=320)),
        parse_access_hit(_mk_hit(ip="198.51.100.147", domain="pay.module.example.com", node="nginx-node-1", request="GET /order HTTP/1.1", status=200, body_bytes=320)),
        parse_access_hit(_mk_hit(ip="198.51.100.147", domain="api-billing.example.com", request="GET /swagger-ui.html HTTP/1.1", status=200, body_bytes=140454)),
        parse_access_hit(_mk_hit(ip="198.51.100.9", domain="api-billing.example.com", request="GET /v2/api-docs HTTP/1.1", status=200, body_bytes=2840)),
    ]
    findings = evaluate_security_events(
        [r for r in records if r],
        allowlist_ips="203.0.113.30",
        financial_domains=_TEST_FIN_DOMAINS,
        internal_domains=_TEST_INTERNAL_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    by_rule = {f.rule_id: f for f in findings}
    assert "financial_internal_exposure" in by_rule
    assert by_rule["financial_internal_exposure"].priority == "P0"
    assert by_rule["financial_internal_exposure"].attacker_ip == "198.51.100.147"

    assert "financial_doc_exposure" in by_rule
    assert by_rule["financial_doc_exposure"].priority == "P0"
    assert by_rule["financial_doc_exposure"].attacker_ip == "198.51.100.9"
    assert by_rule["financial_doc_exposure"].body_sizes == [2840]


def test_financial_targeted_probe_is_p1_for_driveby_and_p0_for_sustained():
    # Drive-by 6x 404 scan -> P1 only (logged, no WeCom P0 spam)
    driveby = [
        parse_access_hit(_mk_hit(ip="198.51.100.147", domain="api-billing.example.com", request="GET /swagger-ui.html HTTP/1.1", status=404, body_bytes=162))
        for _ in range(6)
    ]
    findings_p1 = evaluate_security_events(
        [r for r in driveby if r],
        financial_domains=_TEST_FIN_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    assert [f.rule_id for f in findings_p1] == ["financial_targeted_probe"]
    assert findings_p1[0].priority == "P1"

    # Sustained 32x targeted scan in 5m -> escalates to P0 without duplicate P1
    sustained = [
        parse_access_hit(_mk_hit(ip="198.51.100.148", domain="api-billing.example.com", request="GET /pay?id=1%20UNION%20SELECT HTTP/1.1", status=400, body_bytes=95))
        for _ in range(32)
    ]
    findings_p0 = evaluate_security_events(
        [r for r in sustained if r],
        financial_domains=_TEST_FIN_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    assert [f.rule_id for f in findings_p0] == ["financial_targeted_probe"]
    assert findings_p0[0].priority == "P0"
    assert "external-ingress-nginx" in findings_p0[0].recommendation

    # Pure 404 blind scan (e.g. PHPUnit against .NET/Java) >= 30 hits -> stays P1 (no P0 spam)
    pure_404 = [
        parse_access_hit(_mk_hit(ip="198.51.100.149", domain="api-billing.example.com", request=f"GET /v{i}/vendor/phpunit/phpunit/src/Util/PHP/eval-stdin.php HTTP/1.1", status=404, body_bytes=162))
        for i in range(37)
    ]
    findings_404 = evaluate_security_events(
        [r for r in pure_404 if r],
        financial_domains=_TEST_FIN_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    assert [f.rule_id for f in findings_404] == ["financial_targeted_probe"]
    assert findings_404[0].priority == "P1"

    # Multi-path identical-size SPA fallback fake-200 + 405 (e.g. spa.example.com 749B) >= 30 hits -> stays P1
    spa_paths = ["/.env", "/index.php", "/.git/config", "/actuator/env"]
    spa_fake_200 = [
        parse_access_hit(_mk_hit(ip="198.51.100.150", domain="api-billing.example.com", request=f"GET {spa_paths[i % len(spa_paths)]} HTTP/1.1", status=200, body_bytes=749))
        for i in range(40)
    ] + [
        parse_access_hit(_mk_hit(ip="198.51.100.150", domain="api-billing.example.com", request="POST /.env HTTP/1.1", status=405, body_bytes=150))
        for _ in range(3)
    ]
    findings_spa = evaluate_security_events(
        [r for r in spa_fake_200 if r],
        financial_domains=_TEST_FIN_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    assert [f.rule_id for f in findings_spa] == ["financial_targeted_probe"]
    assert findings_spa[0].priority == "P1"


def test_financial_verify_400_and_callback_abuse_respects_normal_user_typos():
    records = []
    for _ in range(4):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="203.0.113.161",
                    domain="api.pay.example.com",
                    node="nginx-node-1",
                    request="POST /walletpay/Recharge/uid/order1?validate_code=8299 HTTP/1.1",
                    status=400,
                    body_bytes=26,
                )
            )
        )
    for _ in range(22):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="203.0.113.55",
                    domain="api.pay.example.com",
                    node="nginx-node-1",
                    request="POST /walletpay/Recharge/uid/order1?validate_code=0001 HTTP/1.1",
                    status=400,
                    body_bytes=26,
                )
            )
        )
    for _ in range(15):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="203.0.113.1",
                    domain="api-billing.example.com",
                    request="POST /pay/channel/notify HTTP/1.1",
                    status=200,
                    body_bytes=7,
                )
            )
        )
    for _ in range(12):
        records.append(
            parse_access_hit(
                _mk_hit(
                    ip="198.51.100.77",
                    domain="api-billing.example.com",
                    request="POST /pay/channel/notify HTTP/1.1",
                    status=400,
                    body_bytes=64,
                )
            )
        )

    findings = evaluate_security_events(
        [r for r in records if r],
        financial_domains=_TEST_FIN_DOMAINS,
        ingress_domains=_TEST_INGRESS_DOMAINS,
    )
    by_ip = {f.attacker_ip: f for f in findings}
    assert "203.0.113.161" not in by_ip
    assert "203.0.113.1" not in by_ip
    assert by_ip["203.0.113.55"].rule_id == "financial_abuse_bruteforce"
    assert by_ip["203.0.113.55"].priority == "P0"
    assert by_ip["198.51.100.77"].rule_id == "financial_callback_probe"
    assert by_ip["198.51.100.77"].priority == "P0"


@pytest.mark.asyncio
async def test_trading_scraper_es_aggregation_p1_and_p0(monkeypatch):
    from logmind.core import config as cfg_mod

    class _FakeRedis:
        async def smembers(self, _key):
            return set()

        async def get(self, _key):
            return None

        async def setex(self, _key, _ttl, _val):
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _FakeRedis())
    custom_settings = cfg_mod.Settings(
        _env_file=None,
        security_patrol_trading_domains=_TEST_TRADING_DOMAINS,
        security_patrol_trading_scraper_terms="GetItemDetail,BuyGrid,ServerList",
    )
    monkeypatch.setattr("logmind.domain.security_patrol.detector.get_settings", lambda: custom_settings)

    es = MagicMock()
    es.search = AsyncMock(
        side_effect=[
            {"hits": {"hits": []}},
            {"hits": {"hits": []}},
            {
                "aggregations": {
                    "by_ip": {
                        "buckets": [
                            {
                                "key": "198.51.100.163",
                                "doc_count": 420,
                                "top_domains": {"buckets": [{"key": "market.example.com", "doc_count": 420}]},
                            },
                            {
                                "key": "198.51.100.11",
                                "doc_count": 1850,
                                "top_domains": {"buckets": [{"key": "market.example.com", "doc_count": 1850}]},
                            },
                        ]
                    }
                }
            },
        ]
    )

    svc = SecurityPatrolService()
    findings, _, _ = await svc.run_patrol(window_minutes=5, es_client=es)
    by_ip = {f.attacker_ip: f for f in findings}
    assert by_ip["198.51.100.163"].priority == "P1"
    assert by_ip["198.51.100.11"].priority == "P0"
    assert by_ip["198.51.100.11"].rule_id == "trading_scraper_abuse"


def test_parse_access_hit_ignores_istio_noroutefound_404():
    raw_hit = {
        "_source": {
            "client_ip": "198.51.100.77",
            "server_name": "203.0.113.5",
            "request": "GET /.env HTTP/1.1",
            "status": "404",
            "body_bytes_sent": "0",
            "response_flags": "NoRouteFound",
        }
    }
    assert parse_access_hit(raw_hit, source="ingress") is None

    routed_hit = {
        "_source": {
            **raw_hit["_source"],
            "server_name": "cs-admin.example.com",
            "status": "200",
            "body_bytes_sent": "512",
            "response_flags": "-",
        }
    }
    rec = parse_access_hit(routed_hit, source="ingress")
    assert rec is not None and rec.status == 200 and rec.domain == "cs-admin.example.com"


@pytest.mark.asyncio
async def test_extra_sources_patrol_routes_to_dedicated_webhook(monkeypatch):
    import json
    from logmind.core import config as cfg_mod
    from logmind.domain.security_patrol.tasks import _run_scheduled_security_patrol

    class _FakeRedis:
        async def smembers(self, _key):
            return set()

        async def get(self, _key):
            return None

        async def setex(self, _key, _ttl, _val):
            return True

    monkeypatch.setattr("logmind.core.redis.get_redis_client", lambda: _FakeRedis())
    extra_cfg = json.dumps(
        [
            {
                "name": "secondary-cs",
                "data_source_id": "ds-secondary-1",
                "index": "secondary-istio-ingressgateway-master*",
                "source": "ingress",
                "webhook_url": "https://webhook.example.com/cs-channel",
                "admin_domains": "cs-job.example.com",
            }
        ]
    )
    custom_settings = cfg_mod.Settings(
        _env_file=None,
        security_patrol_enabled=True,
        security_patrol_p0_only=True,
        security_patrol_live_verify_enabled=False,
        security_patrol_webhook_url="https://webhook.example.com/default-channel",
        security_patrol_extra_sources=extra_cfg,
    )
    monkeypatch.setattr("logmind.domain.security_patrol.detector.get_settings", lambda: custom_settings)
    monkeypatch.setattr("logmind.domain.security_patrol.tasks.get_settings", lambda: custom_settings)

    primary_es = MagicMock()
    primary_es.search = AsyncMock(return_value={"hits": {"hits": []}})

    secondary_es = MagicMock()
    secondary_es.search = AsyncMock(
        return_value={
            "hits": {
                "hits": [
                    {
                        "_source": {
                            "client_ip": "198.51.100.88",
                            "server_name": "cs-job.example.com",
                            "request": "GET /actuator/env HTTP/1.1",
                            "status": "200",
                            "body_bytes_sent": "2048",
                            "response_flags": "-",
                            "host": {"name": "node-cs-1"},
                        }
                    }
                ]
            }
        }
    )

    monkeypatch.setattr("logmind.core.elasticsearch.get_es_client", lambda: primary_es)
    monkeypatch.setattr(
        "logmind.core.elasticsearch.get_log_client",
        AsyncMock(return_value=secondary_es),
    )

    sent_calls = []

    async def _fake_send(markdown, webhook_url=None):
        sent_calls.append((webhook_url, markdown))
        return True

    monkeypatch.setattr("logmind.domain.security_patrol.tasks.send_webhook_notification", _fake_send)

    result = await _run_scheduled_security_patrol()
    assert result["status"] == "alerted"
    assert result["notified"] is True
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == "https://webhook.example.com/cs-channel"
    assert "cs-job.example.com" in sent_calls[0][1]
