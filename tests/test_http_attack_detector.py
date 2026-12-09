"""Tests for precision HTTP network attack & script-probe detector."""

from __future__ import annotations

from datetime import datetime, timezone

from logmind.domain.http_access.attack_detector import (
    AttackConfig,
    ClientIPStats,
    build_attack_notification,
    evaluate_client_ip_stats,
    is_exploit_or_scanner_request,
)


def test_csharp_business_400_errors_never_trigger_attack_alert():
    """High-volume C# parameter validation 400s must NOT be flagged as attacks."""
    stats = ClientIPStats(
        site="api.example.com",
        client_ip="203.0.113.10",
        total_requests=600,
        site_total_requests=10000,
        status_400_count=580,
        status_403_count=0,
        status_404_count=0,
        unique_probe_paths=25,
        exploit_hits=0,
        sensitive_post_rejects=0,
        sample_requests=["[400] POST /Api/User/UpdateProfile.ashx HTTP/1.1"],
        sample_user_agents=["Mozilla/5.0"],
    )
    findings = evaluate_client_ip_stats(stats, AttackConfig())
    assert findings == []


def test_single_or_few_probes_do_not_alert_until_multi_probe_threshold():
    """A few isolated 404s or 1-2 exploit probes should not trigger alerts."""
    stats = ClientIPStats(
        site="web.example.com",
        client_ip="203.0.113.20",
        total_requests=12,
        site_total_requests=5000,
        status_404_count=10,
        unique_probe_paths=4,  # below min_unique_paths=10
        exploit_hits=2,  # below min_exploit_hits=5
    )
    assert evaluate_client_ip_stats(stats, AttackConfig()) == []


def test_multi_path_script_scan_triggers_script_scan_probe():
    """Repeated probing across many distinct 404/403 paths triggers alert."""
    stats = ClientIPStats(
        site="web.example.com",
        client_ip="203.0.113.30",
        total_requests=85,
        site_total_requests=5000,
        status_404_count=65,
        status_403_count=15,
        unique_probe_paths=32,
        exploit_hits=0,
        sample_requests=["[404] GET /admin/login HTTP/1.1", "[404] GET /backup.zip HTTP/1.1"],
    )
    findings = evaluate_client_ip_stats(stats, AttackConfig())
    assert len(findings) == 1
    assert findings[0].attack_type == "script_scan_probe"
    assert findings[0].client_ip == "203.0.113.30"


def test_explicit_exploit_payload_and_scanner_ua_detection():
    assert is_exploit_or_scanner_request("GET /../../etc/passwd HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /.env HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /api/item?id=1+union+select+1,2 HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /index.html HTTP/1.1", "sqlmap/1.8") is True
    # Normal C# business 400 URL must return False
    assert is_exploit_or_scanner_request("POST /Api/Order/Submit.ashx?uid=123 HTTP/1.1", "Mozilla/5.0") is False

    stats = ClientIPStats(
        site="api.example.com",
        client_ip="203.0.113.40",
        total_requests=25,
        site_total_requests=4000,
        site_5xx_count=15,
        exploit_hits=12,
        unique_probe_paths=8,
        sample_requests=["[400] GET /../../etc/passwd HTTP/1.1"],
        sample_user_agents=["nuclei - Open-source project"],
    )
    findings = evaluate_client_ip_stats(stats, AttackConfig())
    assert any(f.attack_type == "exploit_payload_probe" and f.severity == "P0" for f in findings)


def test_single_ip_cc_flood_and_notification_formatting():
    stats = ClientIPStats(
        site="gateway.example.com",
        client_ip="203.0.113.50",
        total_requests=3200,
        site_total_requests=8000,
        site_5xx_count=25,
        sample_requests=["[200] GET /api/v1/heavy HTTP/1.1"],
        sample_user_agents=["python-requests/2.31.0"],
    )
    findings = evaluate_client_ip_stats(stats, AttackConfig())
    assert any(f.attack_type == "cc_flood" and f.severity == "P0" for f in findings)

    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    msg = build_attack_notification(findings, now, now)
    assert "疑似网络攻击告警" in msg
    assert "203.0.113.50" in msg
    assert "已排除业务 400" in msg
