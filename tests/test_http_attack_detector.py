"""Tests for precision HTTP network attack & script-probe detector."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from logmind.domain.http_access.attack_detector import (
    AttackConfig,
    ClientIPStats,
    build_attack_notification,
    detect_attacks_from_es,
    evaluate_client_ip_stats,
    evaluate_internal_site_intrusion,
    is_exploit_or_scanner_request,
    is_private_or_internal_ip,
    is_static_asset_request,
    learn_internal_baseline_ips_from_es,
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
        exploit_hits=24,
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
    assert "已排除业务 400" not in msg


def test_private_and_internal_ips_are_excluded():
    """RFC1918 private/loopback IPs (CI runners, office LAN, internal nodes) must not alert."""
    assert is_private_or_internal_ip("10.0.0.101") is True
    assert is_private_or_internal_ip("192.168.1.94") is True
    assert is_private_or_internal_ip("172.16.0.5") is True
    assert is_private_or_internal_ip("127.0.0.1") is True
    assert is_private_or_internal_ip("203.0.113.10") is False

    stats = ClientIPStats(
        site="git.internal.example.com",
        client_ip="10.0.0.101",
        total_requests=3000,
        site_total_requests=4000,
        status_404_count=200,
        unique_probe_paths=50,
        exploit_hits=100,
    )
    assert evaluate_client_ip_stats(stats, AttackConfig()) == []


def test_legitimate_git_clone_and_static_assets_not_flagged():
    """Git HTTP clone (*.git/info/refs) and static asset 404s (.jpg/.png/.js) must not alert."""
    assert (
        is_exploit_or_scanner_request(
            "GET /team/project/my-repo.git/info/refs?service=git-upload-pack HTTP/1.1",
            "git/2.34.1",
        )
        is False
    )
    assert is_exploit_or_scanner_request("GET /.git/config HTTP/1.1") is True
    assert is_static_asset_request("GET /images/items/13070.jpg HTTP/1.1") is True
    assert is_static_asset_request("GET /static/app.js?v=123 HTTP/1.1") is True
    assert is_static_asset_request("GET /admin/login.php HTTP/1.1") is False


@pytest.mark.asyncio
async def test_es_double_lock_filters_tokenizer_noise_and_cdn_static_404s():
    """ES tokenizer false positives and CDN image 404s must produce 0 findings."""
    mock_es = AsyncMock()
    mock_es.search.return_value = {
        "aggregations": {
            "by_site": {
                "buckets": [
                    {
                        "key": "cdn.example.com",
                        "doc_count": 2000,
                        "site_5xx": {"doc_count": 0},
                        "by_ip": {
                            "buckets": [
                                {
                                    "key": "198.51.100.25",
                                    "doc_count": 120,
                                    "status_400": {"doc_count": 0},
                                    "status_401": {"doc_count": 0},
                                    "status_403": {"doc_count": 0},
                                    "status_404": {"doc_count": 110},
                                    "status_429": {"doc_count": 0},
                                    "status_5xx": {"doc_count": 0},
                                    "probe_403_404": {
                                        "doc_count": 110,
                                        "unique_requests": {"value": 35},
                                        "probe_samples": {
                                            "hits": {
                                                "hits": [
                                                    {
                                                        "_source": {
                                                            "request": "GET /assets/img/1001.jpg HTTP/1.1",
                                                            "status": "404",
                                                            "http_user_agent": "Mozilla/5.0",
                                                        }
                                                    },
                                                    {
                                                        "_source": {
                                                            "request": "GET /assets/img/1002.png HTTP/1.1",
                                                            "status": "404",
                                                            "http_user_agent": "Mozilla/5.0",
                                                        }
                                                    },
                                                ]
                                            }
                                        },
                                    },
                                    "exploit_candidates": {
                                        "doc_count": 90,
                                        "exploit_samples": {
                                            "hits": {
                                                "hits": [
                                                    {
                                                        "_source": {
                                                            "request": "GET /api/info?jsoncallback=jQuery1102 HTTP/1.1",
                                                            "status": "200",
                                                            "http_user_agent": "Mozilla/5.0",
                                                        }
                                                    }
                                                ]
                                            }
                                        },
                                    },
                                    "samples": {"hits": {"hits": []}},
                                }
                            ]
                        },
                    }
                ]
            }
        }
    }
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    findings = await detect_attacks_from_es(mock_es, ["nginx-log-json"], now, now)
    assert findings == []


def test_cdn_back_to_origin_node_is_not_flagged_as_cc_flood():
    """A CDN/proxy egress IP aggregating many real client_ips / UAs must not alert as CC."""
    stats = ClientIPStats(
        site="forum.example.com",
        client_ip="198.51.100.119",
        total_requests=3500,
        site_total_requests=12000,
        unique_client_ips=1800,
        unique_user_agents=65,
        sample_requests=["[200] GET /forum HTTP/1.1"],
        sample_user_agents=["Mozilla/5.0 (Windows NT 10.0; Win64; x64)"],
    )
    assert evaluate_client_ip_stats(stats, AttackConfig()) == []


def test_ignored_sites_and_cdn_game_downloads_do_not_alert():
    """Catch-all '_' site and normal CDN game-client asset downloads must not alert."""
    catch_all = ClientIPStats(
        site="_",
        client_ip="198.51.100.88",
        total_requests=100,
        site_total_requests=120,
        exploit_hits=50,
    )
    assert evaluate_client_ip_stats(catch_all, AttackConfig()) == []

    cdn_dl = ClientIPStats(
        site="assets.cdn.example.com",
        client_ip="198.51.100.99",
        total_requests=3200,
        site_total_requests=4000,
        site_5xx_count=0,
        sample_requests=[
            "[200] GET /download/game/data/char/stand3.gbits HTTP/1.1",
            "[200] GET /download/game/data/item/icon.tga HTTP/1.1",
        ],
    )
    assert evaluate_client_ip_stats(cdn_dl, AttackConfig()) == []


def test_allowlisted_ip_and_cidr_are_never_flagged():
    """Trusted partner/subsidiary egress IPs or CIDRs in allowlist_ips must not alert."""
    stats = ClientIPStats(
        site="interface.example.com",
        client_ip="198.51.100.30",
        total_requests=3500,
        site_total_requests=6000,
        site_5xx_count=0,
        sample_requests=["[200] GET /user/auth/?sign=abc HTTP/1.1"],
    )
    assert evaluate_client_ip_stats(stats, AttackConfig(allowlist_ips=("198.51.100.30",))) == []
    assert evaluate_client_ip_stats(stats, AttackConfig(allowlist_ips=("198.51.100.0/24",))) == []
    # Without allowlist, the same traffic triggers cc_flood
    assert len(evaluate_client_ip_stats(stats, AttackConfig())) == 1


def test_ueditor_ashx_and_ssrf_exploit_payload_detection():
    """UEditor .NET dangerous handlers and explicit SSRF URLs must be detected, without flagging normal .ashx."""
    assert is_exploit_or_scanner_request("GET /editor/net/getRemoteImage.ashx HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /editor/net/getRemoteImage.ASHX/ HTTP/1.1") is True
    assert is_exploit_or_scanner_request("POST /editor/net/fileUp.ashx HTTP/1.1") is True
    assert is_exploit_or_scanner_request("POST /editor/net/imageUp.ashx?action=catchimage HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /proxy?url=http%3A%2F%2F127.0.0.1%2Fa.jpg HTTP/1.1") is True
    assert is_exploit_or_scanner_request("GET /fetch?u=http://169.254.169.254/latest/meta-data/ HTTP/1.1") is True
    # Normal business .ashx endpoint must NOT be flagged
    assert is_exploit_or_scanner_request("POST /Api/Order/Submit.ashx?uid=123 HTTP/1.1", "Mozilla/5.0") is False


def test_internal_site_intrusion_respects_baseline_and_fails_closed():
    """Unknown public IP writing to internal-prefix site alerts P0; baseline/allowlist/missing-baseline do not."""
    cfg = AttackConfig(
        internal_host_prefixes=("interface.", "internal."),
        internal_min_hits=20,
        internal_min_write_hits=3,
        allowlist_ips=("198.51.100.10",),
    )
    baseline = {"198.51.100.20"}

    # Fail-closed when baseline is None or empty (prevents cold-start noise)
    unknown_writer = ClientIPStats(
        site="interface.service.example.com",
        client_ip="203.0.113.99",
        total_requests=7,
        site_total_requests=500,
        write_requests=6,
        sample_requests=["[201] POST /v1/server HTTP/1.1"],
    )
    assert evaluate_internal_site_intrusion(unknown_writer, cfg, None) is None
    assert evaluate_internal_site_intrusion(unknown_writer, cfg, set()) is None

    # Unknown IP with >= 3 writes triggers P0 even when HTTP 200/201
    finding = evaluate_internal_site_intrusion(unknown_writer, cfg, baseline)
    assert finding is not None
    assert finding.attack_type == "internal_site_intrusion"
    assert finding.severity == "P0"

    # Baseline IP and allowlisted IP are suppressed (zero noise)
    baseline_caller = ClientIPStats(
        site="interface.service.example.com",
        client_ip="198.51.100.20",
        total_requests=500,
        site_total_requests=1000,
        write_requests=100,
    )
    assert evaluate_internal_site_intrusion(baseline_caller, cfg, baseline) is None

    allowlisted_caller = ClientIPStats(
        site="interface.service.example.com",
        client_ip="198.51.100.10",
        total_requests=500,
        site_total_requests=1000,
        write_requests=100,
    )
    assert evaluate_internal_site_intrusion(allowlisted_caller, cfg, baseline) is None


@pytest.mark.asyncio
async def test_cross_site_scan_probe_consolidates_multi_domain_attacker():
    """Single IP probing >= 4 sites below per-site threshold triggers one consolidated cross_site_scan_probe."""
    def _site_bucket(site: str, ip: str, n404: int) -> dict:
        return {
            "key": site,
            "doc_count": 500,
            "site_5xx": {"doc_count": 0},
            "by_ip": {
                "buckets": [
                    {
                        "key": ip,
                        "doc_count": n404 + 2,
                        "status_400": {"doc_count": 0},
                        "status_401": {"doc_count": 0},
                        "status_403": {"doc_count": 2},
                        "status_404": {"doc_count": n404},
                        "status_429": {"doc_count": 0},
                        "status_5xx": {"doc_count": 0},
                        "write_requests": {"doc_count": 0},
                        "probe_403_404": {
                            "doc_count": n404 + 2,
                            "unique_requests": {"value": 6},
                            "probe_samples": {
                                "hits": {
                                    "hits": [
                                        {
                                            "_source": {
                                                "request": "GET /admin/login HTTP/1.1",
                                                "status": "404",
                                                "http_user_agent": "Mozilla/5.0",
                                            }
                                        }
                                    ]
                                }
                            },
                        },
                        "exploit_candidates": {"doc_count": 0, "exploit_samples": {"hits": {"hits": []}}},
                        "samples": {
                            "hits": {
                                "hits": [
                                    {
                                        "_source": {
                                            "request": "GET /admin/login HTTP/1.1",
                                            "status": "404",
                                            "http_user_agent": "Mozilla/5.0",
                                        }
                                    }
                                ]
                            }
                        },
                    }
                ]
            },
        }

    mock_es = AsyncMock()
    mock_es.search.return_value = {
        "aggregations": {
            "by_site": {
                "buckets": [
                    _site_bucket("a.example.com", "203.0.113.77", 12),
                    _site_bucket("b.example.com", "203.0.113.77", 12),
                    _site_bucket("c.example.com", "203.0.113.77", 12),
                    _site_bucket("d.example.com", "203.0.113.77", 12),
                ]
            }
        }
    }
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    findings = await detect_attacks_from_es(mock_es, ["nginx-log-json"], now, now)
    cross = [f for f in findings if f.attack_type == "cross_site_scan_probe"]
    assert len(cross) == 1
    assert cross[0].client_ip == "203.0.113.77"
    assert cross[0].unique_paths == 4


@pytest.mark.asyncio
async def test_learn_internal_baseline_ips_from_es_filters_transient_scanners():
    """Only public IPs active on >= min_active_days distinct days enter the trusted baseline."""
    mock_es = AsyncMock()
    mock_es.search.return_value = {
        "aggregations": {
            "by_ip": {
                "buckets": [
                    {
                        "key": "198.51.100.20",
                        "doc_count": 3000,
                        "active_days": {"buckets": [{"key": 1}, {"key": 2}, {"key": 3}, {"key": 4}]},
                    },
                    {
                        "key": "203.0.113.99",
                        "doc_count": 50,
                        "active_days": {"buckets": [{"key": 1}]},
                    },
                    {
                        "key": "10.0.0.5",
                        "doc_count": 5000,
                        "active_days": {"buckets": [{"key": 1}, {"key": 2}, {"key": 3}]},
                    },
                ]
            }
        }
    }
    now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    baseline = await learn_internal_baseline_ips_from_es(
        mock_es,
        ["nginx-log-json"],
        ("interface.",),
        now,
        min_active_days=3,
    )
    assert baseline == {"198.51.100.20"}
