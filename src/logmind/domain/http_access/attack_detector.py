"""
HTTP Access Network Attack & Script-Probe Detector

Precision-first L7 attack detection over Nginx / Ingress JSON access logs:
1. Strictly excludes normal business HTTP 400 responses (e.g. C#/.NET parameter
   validation errors) unless accompanied by explicit exploit payload signatures
   or known scanner User-Agents.
2. Requires multiple probes / sustained evidence before alerting ("多个探测后才报警")
   to eliminate isolated single-request noise.
3. Supports 4 distinct attack classes:
   - ``script_scan_probe``: Single IP probing many distinct 404/403 paths
   - ``exploit_payload_probe``: Multiple explicit exploit signatures or scanner UAs
   - ``cc_flood``: Single IP high-volume flood dominating site traffic
   - ``api_bruteforce``: High-frequency 401/403/429 POSTs (excluding 400)
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from logmind.core.logging import get_logger

logger = get_logger(__name__)

_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")

# Explicit attack / exploit payload signatures in URI or query string
_EXPLOIT_URI_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:\.\./|\.\.\\|%2e%2e%2f|%2e%2e/)", re.IGNORECASE),
    re.compile(r"(?:/\.env\b|/\.git(?:/|$)|/\.svn(?:/|$)|/\.htaccess\b)", re.IGNORECASE),
    re.compile(r"(?:/wp-login\.php|/wp-admin|/xmlrpc\.php|/phpmyadmin|/phpinfo\.php)", re.IGNORECASE),
    re.compile(r"(?:/actuator(?:/env|/heapdump|/gateway|/jolokia)|/druid/index\.html)", re.IGNORECASE),
    re.compile(r"(?:/etc/passwd|/proc/self/environ|/bin/sh|/bin/bash)", re.IGNORECASE),
    re.compile(r"(?:union(?:\s|\+|%20)+(?:all(?:\s|\+|%20)+)?select|sleep\s*\(|benchmark\s*\(|information_schema)", re.IGNORECASE),
    re.compile(r"(?:\$\{jndi:|<script\b|javascript:|onerror\s*=|onload\s*=)", re.IGNORECASE),
    # Legacy UEditor .NET SSRF / arbitrary file upload handlers
    re.compile(r"/(?:getremoteimage|fileup|scrawlup|imagemanager)\.ashx(?:/|\?|$)", re.IGNORECASE),
    re.compile(r"/imageup\.ashx\?[^ ]*action=(?:catchimage|uploadfile|uploadscrawl)", re.IGNORECASE),
    # Explicit SSRF targets in query string (cloud metadata or loopback/RFC1918 URLs)
    re.compile(r"(?:169\.254\.169\.254|100\.100\.100\.200)", re.IGNORECASE),
    re.compile(r"(?:https?(?:://|%3a%2f%2f))(?:127\.0\.0\.1|localhost|10\.\d{1,3}\.\d{1,3}\.\d{1,3})", re.IGNORECASE),
)

# Known automated security scanner / brute-force User-Agents
_SCANNER_UA_RE = re.compile(
    r"\b(sqlmap|nuclei|nikto|acunetix|nessus|openvas|masscan|zgrab|dirsearch|"
    r"gobuster|ffuf|wpscan|wfuzz|hydra|burpsuite|nmap|xray|awvs)\b",
    re.IGNORECASE,
)

# Sensitive auth / SMS / payment / prize paths for brute-force detection
_SENSITIVE_API_RE = re.compile(
    r"(?:login|signin|auth|oauth|token|sms|verify|captcha|register|signup|"
    r"pay|charge|withdraw|prize|lottery|redeem|password|reset)",
    re.IGNORECASE,
)

# Static asset / game-resource extensions excluded from probe & CC-flood noise
# (missing CDN images/fonts/JS/CSS 404s and micro-client game asset downloads
# are normal user traffic, not attacks)
_STATIC_ASSET_EXT_RE = re.compile(
    r"\.(?:jpg|jpeg|png|gif|webp|bmp|ico|svg|avif|css|js|mjs|map|"
    r"woff|woff2|ttf|eot|otf|mp4|mp3|wav|webm|pdf|swf|"
    r"gbits|tga|pak|bundle|unity3d|asset|res|bin|dat|zip|rar|7z|gz|exe|apk|ipa|plist)$",
    re.IGNORECASE,
)

# Catch-all / non-site server_name values (direct-IP internet background scanners)
_IGNORED_SITES = frozenset({"_", "localhost", "default", "default_server", "-"})

# Pure CDN / static asset host patterns (high-volume single-client downloads are normal
# unless backend 5xx is impacted)
_STATIC_HOST_RE = re.compile(
    r"(?:^|\.)(?:cdn|static|img|images|res|assets|dl|patch)\.",
    re.IGNORECASE,
)

# Static download path prefixes (e.g. game micro-client resource downloads)
_STATIC_DOWNLOAD_PATH_RE = re.compile(
    r"^/(?:download|downloads|assets|static|res|resources|patch|update)/",
    re.IGNORECASE,
)

# ES pre-filter terms for exploit candidates.
# NOTE: Never put pure-punctuation terms (like "../") or bare "/.git" here,
# because ES standard analyzer strips punctuation and matches legitimate
# "*.git/info/refs" Git clone URLs. Every ES candidate is ALSO verified
# against Python regex ``is_exploit_or_scanner_request`` before alerting.
_EXPLOIT_ES_SHOULD: list[dict[str, Any]] = [
    {"match_phrase": {"request": "%2e%2e"}},
    {"match_phrase": {"request": "/.env"}},
    {"match_phrase": {"request": "/.git/config"}},
    {"match_phrase": {"request": "/.git/HEAD"}},
    {"match_phrase": {"request": "wp-login.php"}},
    {"match_phrase": {"request": "xmlrpc.php"}},
    {"match_phrase": {"request": "phpinfo.php"}},
    {"match_phrase": {"request": "phpmyadmin"}},
    {"match_phrase": {"request": "/actuator/env"}},
    {"match_phrase": {"request": "/actuator/heapdump"}},
    {"match_phrase": {"request": "/etc/passwd"}},
    {"match_phrase": {"request": "union select"}},
    {"match_phrase": {"request": "jndi:"}},
    {"match_phrase": {"request": "<script"}},
    {"match_phrase": {"request": "getRemoteImage.ashx"}},
    {"match_phrase": {"request": "fileUp.ashx"}},
    {"match_phrase": {"request": "scrawlUp.ashx"}},
    {"match_phrase": {"request": "imageManager.ashx"}},
    {"match_phrase": {"request": "action=catchimage"}},
    {"match_phrase": {"request": "169.254.169.254"}},
    {"match_phrase": {"request": "127.0.0.1"}},
]


_INTERNAL_IP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_private_or_internal_ip(ip_str: str) -> bool:
    """Return True if ``ip_str`` is RFC1918 private, loopback, link-local, or CGNAT."""
    raw = (ip_str or "").strip()
    if not raw:
        return True
    try:
        addr = ipaddress.ip_address(raw)
        return any(addr in net for net in _INTERNAL_IP_NETWORKS)
    except ValueError:
        return False


def is_allowlisted_ip(ip_str: str, allowlist: tuple[str, ...] | list[str]) -> bool:
    """Return True if ``ip_str`` matches any trusted exact IP or CIDR in ``allowlist``."""
    if not allowlist:
        return False
    raw = (ip_str or "").strip()
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return raw in allowlist
    for entry in allowlist:
        token = (entry or "").strip()
        if not token:
            continue
        if "/" in token:
            try:
                if addr in ipaddress.ip_network(token, strict=False):
                    return True
            except ValueError:
                continue
        else:
            try:
                if addr == ipaddress.ip_address(token):
                    return True
            except ValueError:
                if raw == token:
                    return True
    return False


def is_ignored_site(site: str) -> bool:
    """Return True for catch-all/placeholder or raw-IP server_name values."""
    s = (site or "").strip().lower()
    if not s or s in _IGNORED_SITES:
        return True
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def is_static_or_cdn_host(site: str) -> bool:
    """Return True if the hostname is a CDN/static/resource distribution domain."""
    return bool(_STATIC_HOST_RE.search((site or "").strip().lower()))


def is_internal_prefix_site(site: str, prefixes: tuple[str, ...] | list[str]) -> bool:
    """Return True if ``site`` starts with any configured internal host prefix."""
    if not prefixes:
        return False
    s = (site or "").strip().lower()
    if not s:
        return False
    return any(s.startswith(p.strip().lower()) for p in prefixes if p and p.strip())


def is_static_asset_request(request_line: str) -> bool:
    """Return True if the HTTP request targets a static media/asset/download file."""
    _, uri = extract_uri_from_request(request_line)
    path = normalize_probe_path(uri)
    if not path:
        return False
    return bool(_STATIC_ASSET_EXT_RE.search(path) or _STATIC_DOWNLOAD_PATH_RE.search(path))


def extract_uri_from_request(request_line: str) -> tuple[str, str]:
    """Parse HTTP request line like ``'GET /api/foo?a=1 HTTP/1.1'`` -> ``('GET', '/api/foo?a=1')``."""
    parts = (request_line or "").strip().split()
    if len(parts) >= 2:
        return parts[0].upper(), parts[1]
    if len(parts) == 1:
        return "", parts[0]
    return "", ""


def normalize_probe_path(uri: str) -> str:
    """Strip query string to count distinct probed paths."""
    if not uri:
        return ""
    return uri.split("?", 1)[0].strip().lower()


def is_exploit_or_scanner_request(request_line: str, user_agent: str = "") -> bool:
    """Return True if the request carries explicit exploit signatures or a scanner UA."""
    if user_agent and _SCANNER_UA_RE.search(user_agent):
        return True
    _, uri = extract_uri_from_request(request_line)
    if not uri:
        return False
    return any(p.search(uri) for p in _EXPLOIT_URI_PATTERNS)


def is_sensitive_api_path(request_line: str) -> bool:
    """Return True if the request targets a sensitive auth/SMS/payment/prize endpoint."""
    _, uri = extract_uri_from_request(request_line)
    path = normalize_probe_path(uri)
    return bool(path and _SENSITIVE_API_RE.search(path))


@dataclass
class AttackConfig:
    """Thresholds for multi-probe / high-precision network attack detection."""

    min_probe_hits: int = 30
    min_unique_paths: int = 10
    min_exploit_hits: int = 20
    cc_ip_min_requests: int = 1500
    cc_ip_share_threshold: float = 0.25
    bruteforce_min_hits: int = 100
    cooldown_minutes: int = 30
    ignore_private_ips: bool = True
    allowlist_ips: tuple[str, ...] = ()
    cdn_proxy_min_client_ips: int = 5
    cdn_proxy_min_user_agents: int = 15
    cross_site_min_sites: int = 4
    cross_site_min_probe_hits: int = 40
    internal_host_prefixes: tuple[str, ...] = ()
    internal_min_hits: int = 20
    internal_min_write_hits: int = 3
    internal_baseline_days: int = 14
    internal_baseline_min_days: int = 3


@dataclass
class ClientIPStats:
    """Aggregated per-(site, client_ip) traffic window statistics."""

    site: str
    client_ip: str
    total_requests: int = 0
    site_total_requests: int = 0
    site_5xx_count: int = 0
    status_400_count: int = 0
    status_401_count: int = 0
    status_403_count: int = 0
    status_404_count: int = 0
    status_429_count: int = 0
    status_5xx_count: int = 0
    unique_probe_paths: int = 0
    exploit_hits: int = 0
    sensitive_post_rejects: int = 0
    unique_client_ips: int = 0
    unique_user_agents: int = 0
    write_requests: int = 0
    sample_requests: list[str] = field(default_factory=list)
    sample_user_agents: list[str] = field(default_factory=list)


@dataclass
class AttackFinding:
    """Confirmed network attack finding ready for operator notification."""

    site: str
    attack_type: str  # script_scan_probe | exploit_payload_probe | cc_flood | api_bruteforce
    severity: str  # P0 | P1
    client_ip: str
    request_count: int
    site_total_requests: int
    ip_share: float
    unique_paths: int
    exploit_hits: int
    backend_5xx: int
    summary: str
    sample_requests: list[str] = field(default_factory=list)
    sample_user_agents: list[str] = field(default_factory=list)

    @property
    def dedup_key(self) -> str:
        return f"http_access:attack:{self.site}:{self.attack_type}:{self.client_ip}"


def evaluate_client_ip_stats(
    stats: ClientIPStats,
    cfg: AttackConfig | None = None,
) -> list[AttackFinding]:
    """
    Evaluate a single ``(site, client_ip)`` window against precision attack rules.

    Key safety invariants:
    - Plain HTTP 400 (common in C#/.NET parameter validation) NEVER triggers any rule.
    - Every rule requires multiple probes / sustained volume before alerting.
    """
    cfg = cfg or AttackConfig()
    if is_ignored_site(stats.site):
        return []
    if cfg.ignore_private_ips and is_private_or_internal_ip(stats.client_ip):
        return []
    if is_allowlisted_ip(stats.client_ip, cfg.allowlist_ips):
        return []
    # CDN back-to-origin / WAF / shared reverse-proxy nodes fan-in traffic from
    # many distinct real client_ips or dozens of distinct User-Agents — never
    # treat the CDN node itself as a single-IP attacker.
    has_scanner_ua = any(_SCANNER_UA_RE.search(ua) for ua in stats.sample_user_agents)
    if (
        stats.unique_client_ips >= cfg.cdn_proxy_min_client_ips
        or (stats.unique_user_agents >= cfg.cdn_proxy_min_user_agents and not has_scanner_ua)
    ):
        return []
    findings: list[AttackFinding] = []
    ip_share = stats.total_requests / max(stats.site_total_requests, 1)

    # 1. Explicit exploit payloads / known security scanner UA (multiple probes required)
    if stats.exploit_hits >= cfg.min_exploit_hits:
        sev = "P0" if (stats.site_5xx_count >= 10 or stats.exploit_hits >= cfg.min_exploit_hits * 4) else "P1"
        findings.append(
            AttackFinding(
                site=stats.site,
                attack_type="exploit_payload_probe",
                severity=sev,
                client_ip=stats.client_ip,
                request_count=stats.exploit_hits,
                site_total_requests=stats.site_total_requests,
                ip_share=ip_share,
                unique_paths=stats.unique_probe_paths,
                exploit_hits=stats.exploit_hits,
                backend_5xx=stats.site_5xx_count,
                summary=(
                    f"来源 IP {stats.client_ip} 触发 {stats.exploit_hits} 次明确漏洞载荷/扫描器探测"
                    f"（涉及 {stats.unique_probe_paths} 个不同路径）"
                ),
                sample_requests=stats.sample_requests[:5],
                sample_user_agents=stats.sample_user_agents[:2],
            )
        )

    # 2. Script directory / API probing (ONLY 404/403, strictly excludes 400!)
    probe_rejects = stats.status_404_count + stats.status_403_count
    if probe_rejects >= cfg.min_probe_hits and stats.unique_probe_paths >= cfg.min_unique_paths:
        sev = "P0" if (stats.site_5xx_count >= 10 or probe_rejects >= cfg.min_probe_hits * 5) else "P1"
        findings.append(
            AttackFinding(
                site=stats.site,
                attack_type="script_scan_probe",
                severity=sev,
                client_ip=stats.client_ip,
                request_count=probe_rejects,
                site_total_requests=stats.site_total_requests,
                ip_share=ip_share,
                unique_paths=stats.unique_probe_paths,
                exploit_hits=stats.exploit_hits,
                backend_5xx=stats.site_5xx_count,
                summary=(
                    f"来源 IP {stats.client_ip} 短时间内连续探测 {stats.unique_probe_paths} 个不同接口/路径"
                    f"（404: {stats.status_404_count}, 403: {stats.status_403_count}）"
                ),
                sample_requests=stats.sample_requests[:5],
                sample_user_agents=stats.sample_user_agents[:2],
            )
        )

    # 3. Single-IP CC flood (high volume + dominant share; skip normal CDN/game-asset
    # downloads when backend is healthy with low 5xx)
    is_static_download_traffic = is_static_or_cdn_host(stats.site) or (
        bool(stats.sample_requests)
        and all(
            is_static_asset_request(r.split("] ", 1)[-1])
            for r in stats.sample_requests[:5]
        )
    )
    if (
        stats.total_requests >= cfg.cc_ip_min_requests
        and ip_share >= cfg.cc_ip_share_threshold
        and (not is_static_download_traffic or stats.site_5xx_count >= 10)
    ):
        sev = "P0" if (stats.site_5xx_count >= 10 or stats.total_requests >= cfg.cc_ip_min_requests * 2) else "P1"
        findings.append(
            AttackFinding(
                site=stats.site,
                attack_type="cc_flood",
                severity=sev,
                client_ip=stats.client_ip,
                request_count=stats.total_requests,
                site_total_requests=stats.site_total_requests,
                ip_share=ip_share,
                unique_paths=stats.unique_probe_paths,
                exploit_hits=stats.exploit_hits,
                backend_5xx=stats.site_5xx_count,
                summary=(
                    f"来源 IP {stats.client_ip} 发起高频 CC 请求 {stats.total_requests} 次"
                    f"（占站点总流量 {ip_share * 100:.1f}%）"
                ),
                sample_requests=stats.sample_requests[:5],
                sample_user_agents=stats.sample_user_agents[:2],
            )
        )

    # 4. Sensitive API brute-force (401/403/429 POSTs on auth/sms/pay — excludes 400!)
    if stats.sensitive_post_rejects >= cfg.bruteforce_min_hits:
        sev = "P0" if (stats.site_5xx_count >= 10 or stats.sensitive_post_rejects >= cfg.bruteforce_min_hits * 3) else "P1"
        findings.append(
            AttackFinding(
                site=stats.site,
                attack_type="api_bruteforce",
                severity=sev,
                client_ip=stats.client_ip,
                request_count=stats.sensitive_post_rejects,
                site_total_requests=stats.site_total_requests,
                ip_share=ip_share,
                unique_paths=stats.unique_probe_paths,
                exploit_hits=stats.exploit_hits,
                backend_5xx=stats.site_5xx_count,
                summary=(
                    f"来源 IP {stats.client_ip} 高频撞库/爆破敏感接口 {stats.sensitive_post_rejects} 次"
                    f"（401/403/429）"
                ),
                sample_requests=stats.sample_requests[:5],
                sample_user_agents=stats.sample_user_agents[:2],
            )
        )

    return findings


def evaluate_internal_site_intrusion(
    stats: ClientIPStats,
    cfg: AttackConfig,
    baseline_ips: set[str] | None,
) -> AttackFinding | None:
    """
    Detect an unknown public IP accessing a configured internal-prefix site
    (e.g. ``interface.*``), even when requests succeed with HTTP 200/201.

    Fail-closed anti-noise invariant:
    - If ``cfg.internal_host_prefixes`` is empty or ``baseline_ips`` is None/empty,
      return None so a cold cluster or ES error never triggers false-positive storms.
    """
    if not cfg.internal_host_prefixes or not baseline_ips:
        return None
    if not is_internal_prefix_site(stats.site, cfg.internal_host_prefixes):
        return None
    if cfg.ignore_private_ips and is_private_or_internal_ip(stats.client_ip):
        return None
    if is_allowlisted_ip(stats.client_ip, cfg.allowlist_ips):
        return None
    if stats.client_ip in baseline_ips:
        return None
    has_scanner_ua = any(_SCANNER_UA_RE.search(ua) for ua in stats.sample_user_agents)
    if (
        stats.unique_client_ips >= cfg.cdn_proxy_min_client_ips
        or (stats.unique_user_agents >= cfg.cdn_proxy_min_user_agents and not has_scanner_ua)
    ):
        return None

    write_trigger = stats.write_requests >= cfg.internal_min_write_hits
    volume_trigger = stats.total_requests >= cfg.internal_min_hits
    if not (write_trigger or volume_trigger):
        return None

    ip_share = stats.total_requests / max(stats.site_total_requests, 1)
    sev = "P0" if stats.write_requests >= cfg.internal_min_write_hits else "P1"
    detail = (
        f"基线外陌生公网 IP {stats.client_ip} 访问内部前缀站点（总请求 {stats.total_requests} 次，"
        f"写操作 POST/PUT/DELETE {stats.write_requests} 次）"
    )
    return AttackFinding(
        site=stats.site,
        attack_type="internal_site_intrusion",
        severity=sev,
        client_ip=stats.client_ip,
        request_count=stats.total_requests,
        site_total_requests=stats.site_total_requests,
        ip_share=ip_share,
        unique_paths=stats.unique_probe_paths,
        exploit_hits=stats.exploit_hits,
        backend_5xx=stats.site_5xx_count,
        summary=detail,
        sample_requests=stats.sample_requests[:5],
        sample_user_agents=stats.sample_user_agents[:2],
    )


_INTERNAL_BASELINE_CACHE_KEY = "http_access:attack:internal_baseline_ips"
_INTERNAL_BASELINE_CACHE_TTL_SEC = 6 * 3600


async def learn_internal_baseline_ips_from_es(
    es_client,
    indexes: list[str],
    prefixes: tuple[str, ...],
    time_to: datetime,
    *,
    lookback_days: int = 14,
    min_active_days: int = 3,
    redis_client=None,
) -> set[str] | None:
    """
    Auto-learn stable legitimate caller IPs for internal-prefix hosts from ES history.

    An IP is trusted when it produces healthy 2xx/3xx responses on >= ``min_active_days``
    distinct calendar days within the past ``lookback_days`` days.
    Cached in Redis for 6 hours. Returns ``None`` on error or empty baseline (fail-closed).
    """
    if not prefixes or not indexes:
        return None

    if redis_client is not None:
        try:
            cached = await redis_client.get(_INTERNAL_BASELINE_CACHE_KEY)
            if cached:
                parsed = json.loads(cached if isinstance(cached, str) else cached.decode("utf-8"))
                if isinstance(parsed, list) and parsed:
                    return {str(ip) for ip in parsed if ip}
        except Exception:
            pass

    index_expr = ",".join(i.strip() for i in indexes if i.strip())
    if not index_expr:
        return None

    prefix_should = [
        {"prefix": {"server_name.keyword": p.strip().lower()}}
        for p in prefixes
        if p and p.strip()
    ]
    if not prefix_should:
        return None

    t_from = time_to - timedelta(days=max(lookback_days, 1))
    body: dict[str, Any] = {
        "size": 0,
        "query": {
            "bool": {
                "filter": [
                    {
                        "range": {
                            "@timestamp": {
                                "gte": t_from.isoformat(),
                                "lte": time_to.isoformat(),
                            }
                        }
                    },
                    {"bool": {"should": prefix_should, "minimum_should_match": 1}},
                    {"terms": {"status.keyword": ["200", "201", "204", "301", "302"]}},
                ]
            }
        },
        "aggs": {
            "by_ip": {
                "terms": {"field": "remote_addr.keyword", "size": 500},
                "aggs": {
                    "active_days": {
                        "date_histogram": {
                            "field": "@timestamp",
                            "calendar_interval": "day",
                            "min_doc_count": 1,
                        }
                    }
                },
            }
        },
    }

    try:
        resp = await es_client.search(index=index_expr, body=body, ignore_unavailable=True)
    except Exception as exc:
        logger.warning("http_attack_internal_baseline_failed", error=str(exc))
        return None

    buckets = resp.get("aggregations", {}).get("by_ip", {}).get("buckets", [])
    baseline: set[str] = set()
    min_days = max(min_active_days, 1)
    for b in buckets:
        ip = str(b.get("key") or "").strip()
        if not ip or is_private_or_internal_ip(ip):
            continue
        day_buckets = (b.get("active_days") or {}).get("buckets", [])
        if len(day_buckets) >= min_days:
            baseline.add(ip)

    if not baseline:
        return None

    if redis_client is not None:
        try:
            await redis_client.set(
                _INTERNAL_BASELINE_CACHE_KEY,
                json.dumps(sorted(baseline)),
                ex=_INTERNAL_BASELINE_CACHE_TTL_SEC,
            )
        except Exception:
            pass
    return baseline


async def detect_attacks_from_es(
    es_client,
    indexes: list[str],
    time_from: datetime,
    time_to: datetime,
    cfg: AttackConfig | None = None,
    allowed_suffixes: tuple[str, ...] = (),
    *,
    redis_client=None,
    internal_baseline_ips: set[str] | None = None,
) -> list[AttackFinding]:
    """
    Query Nginx / Ingress access logs in ES using lightweight aggregations
    and evaluate per-(site, client_ip) attack patterns.
    """
    cfg = cfg or AttackConfig()
    if not indexes:
        return []

    index_expr = ",".join(i.strip() for i in indexes if i.strip())
    if not index_expr:
        return []

    def _ip_sub_aggs(include_proxy_metrics: bool) -> dict[str, Any]:
        sub: dict[str, Any] = {
            "status_400": {"filter": {"term": {"status.keyword": "400"}}},
            "status_401": {"filter": {"term": {"status.keyword": "401"}}},
            "status_403": {"filter": {"term": {"status.keyword": "403"}}},
            "status_404": {"filter": {"term": {"status.keyword": "404"}}},
            "status_429": {"filter": {"term": {"status.keyword": "429"}}},
            "status_5xx": {
                "filter": {
                    "terms": {"status.keyword": ["500", "502", "503", "504"]}
                }
            },
            "write_requests": {
                "filter": {
                    "bool": {
                        "should": [
                            {"prefix": {"request.keyword": "POST "}},
                            {"prefix": {"request.keyword": "PUT "}},
                            {"prefix": {"request.keyword": "DELETE "}},
                        ],
                        "minimum_should_match": 1,
                    }
                }
            },
            "probe_403_404": {
                "filter": {"terms": {"status.keyword": ["403", "404"]}},
                "aggs": {
                    "unique_requests": {
                        "cardinality": {"field": "request.keyword"}
                    },
                    "probe_samples": {
                        "top_hits": {
                            "size": 10,
                            "_source": ["request", "status", "http_user_agent"],
                            "sort": [{"@timestamp": {"order": "desc"}}],
                        }
                    },
                },
            },
            "exploit_candidates": {
                "filter": {
                    "bool": {
                        "should": _EXPLOIT_ES_SHOULD,
                        "minimum_should_match": 1,
                    }
                },
                "aggs": {
                    "exploit_samples": {
                        "top_hits": {
                            "size": 10,
                            "_source": ["request", "status", "http_user_agent"],
                            "sort": [{"@timestamp": {"order": "desc"}}],
                        }
                    }
                },
            },
            "samples": {
                "top_hits": {
                    "size": 10,
                    "_source": ["request", "status", "http_user_agent"],
                    "sort": [{"@timestamp": {"order": "desc"}}],
                }
            },
        }
        if include_proxy_metrics:
            sub["unique_client_ips"] = {"cardinality": {"field": "client_ip.keyword"}}
            sub["unique_user_agents"] = {"cardinality": {"field": "http_user_agent.keyword"}}
        return sub

    body: dict[str, Any] = {
        "size": 0,
        "query": {
            "bool": {
                "filter": [
                    {
                        "range": {
                            "@timestamp": {
                                "gte": time_from.isoformat(),
                                "lte": time_to.isoformat(),
                            }
                        }
                    }
                ]
            }
        },
        "aggs": {
            "by_site": {
                "terms": {"field": "server_name.keyword", "size": 50},
                "aggs": {
                    "site_5xx": {
                        "filter": {
                            "terms": {"status.keyword": ["500", "502", "503", "504"]}
                        }
                    },
                    "by_ip": {
                        "terms": {"field": "remote_addr.keyword", "size": 20},
                        "aggs": _ip_sub_aggs(include_proxy_metrics=True),
                    },
                    "with_real_client_ip": {
                        "filter": {
                            "bool": {
                                "must": [{"exists": {"field": "client_ip.keyword"}}],
                                "must_not": [{"term": {"client_ip.keyword": ""}}],
                            }
                        },
                        "aggs": {
                            "by_real_client_ip": {
                                "terms": {"field": "client_ip.keyword", "size": 20},
                                "aggs": _ip_sub_aggs(include_proxy_metrics=False),
                            }
                        },
                    },
                },
            }
        },
    }

    try:
        resp = await es_client.search(index=index_expr, body=body, ignore_unavailable=True)
    except Exception as exc:
        logger.warning("http_attack_es_scan_failed", error=str(exc))
        return []

    findings: list[AttackFinding] = []
    seen_keys: set[str] = set()
    # Cross-site aggregation per client_ip (zero extra ES queries)
    cross_site_tracker: dict[str, dict[str, Any]] = {}

    # Lazy-load auto-learned internal baseline only when internal_host_prefixes is configured
    effective_baseline = internal_baseline_ips
    if cfg.internal_host_prefixes and effective_baseline is None:
        effective_baseline = await learn_internal_baseline_ips_from_es(
            es_client,
            indexes,
            cfg.internal_host_prefixes,
            time_to,
            lookback_days=cfg.internal_baseline_days,
            min_active_days=cfg.internal_baseline_min_days,
            redis_client=redis_client,
        )

    site_buckets = resp.get("aggregations", {}).get("by_site", {}).get("buckets", [])
    for site_b in site_buckets:
        site = str(site_b.get("key") or "").strip().lower()
        if is_ignored_site(site):
            continue
        if allowed_suffixes and not any(
            site == s or site.endswith(f".{s}") for s in allowed_suffixes
        ):
            continue

        site_total = int(site_b.get("doc_count", 0) or 0)
        site_5xx = int((site_b.get("site_5xx") or {}).get("doc_count", 0) or 0)

        ip_bucket_sources = [
            ((site_b.get("by_ip") or {}).get("buckets", []), True),
            (
                ((site_b.get("with_real_client_ip") or {}).get("by_real_client_ip") or {}).get("buckets", []),
                False,
            ),
        ]

        for ip_buckets, is_remote_addr_bucket in ip_bucket_sources:
          for ip_b in ip_buckets:
            client_ip = str(ip_b.get("key") or "").strip()
            if not client_ip:
                continue
            if cfg.ignore_private_ips and is_private_or_internal_ip(client_ip):
                continue
            if is_allowlisted_ip(client_ip, cfg.allowlist_ips):
                continue

            sample_hits = (
                (ip_b.get("samples") or {}).get("hits", {}).get("hits", [])
            )
            sample_requests: list[str] = []
            sample_uas: list[str] = []
            sample_exploit_hits = 0
            sensitive_post_rejects = 0
            distinct_sample_paths: set[str] = set()

            for h in sample_hits:
                src = h.get("_source") or {}
                req_line = str(src.get("request") or "")
                ua = str(src.get("http_user_agent") or "")
                st = str(src.get("status") or "")
                if req_line and f"[{st}] {req_line[:160]}" not in sample_requests:
                    sample_requests.append(f"[{st}] {req_line[:160]}")
                if ua and ua[:120] not in sample_uas:
                    sample_uas.append(ua[:120])
                if is_exploit_or_scanner_request(req_line, ua):
                    sample_exploit_hits += 1
                method, uri = extract_uri_from_request(req_line)
                if st in {"403", "404"} and not is_static_asset_request(req_line):
                    distinct_sample_paths.add(normalize_probe_path(uri))
                if method == "POST" and st in {"401", "403", "429"} and is_sensitive_api_path(req_line):
                    sensitive_post_rejects += 1

            # Double-lock verify ES exploit candidates with Python regex so ES tokenizer
            # noise (e.g. "*.git/info/refs" or normal JSONP) never causes false positives.
            exploit_bucket = ip_b.get("exploit_candidates") or {}
            es_exploit_raw = int(exploit_bucket.get("doc_count", 0) or 0)
            exploit_sample_hits = (
                (exploit_bucket.get("exploit_samples") or {}).get("hits", {}).get("hits", [])
            )
            confirmed_exploit_samples = 0
            confirmed_exploit_reqs: list[str] = []
            for eh in exploit_sample_hits:
                esrc = eh.get("_source") or {}
                ereq = str(esrc.get("request") or "")
                eua = str(esrc.get("http_user_agent") or "")
                est = str(esrc.get("status") or "")
                if is_exploit_or_scanner_request(ereq, eua):
                    confirmed_exploit_samples += 1
                    formatted = f"[{est}] {ereq[:160]}"
                    if formatted not in confirmed_exploit_reqs:
                        confirmed_exploit_reqs.append(formatted)

            if any(_SCANNER_UA_RE.search(ua) for ua in sample_uas):
                verified_exploit_hits = max(es_exploit_raw, int(ip_b.get("doc_count", 0) or 0))
            elif exploit_sample_hits:
                if confirmed_exploit_samples == 0:
                    verified_exploit_hits = sample_exploit_hits
                else:
                    ratio = confirmed_exploit_samples / len(exploit_sample_hits)
                    verified_exploit_hits = max(int(round(es_exploit_raw * ratio)), confirmed_exploit_samples)
            else:
                verified_exploit_hits = sample_exploit_hits

            # Filter out static asset 404/403s (e.g., CDN missing .jpg/.png/.css/.js)
            probe_bucket = ip_b.get("probe_403_404") or {}
            probe_sample_hits = (
                (probe_bucket.get("probe_samples") or {}).get("hits", {}).get("hits", [])
            )
            raw_403 = int((ip_b.get("status_403") or {}).get("doc_count", 0) or 0)
            raw_404 = int((ip_b.get("status_404") or {}).get("doc_count", 0) or 0)
            raw_unique_probe = int(
                (probe_bucket.get("unique_requests") or {}).get("value", 0) or 0
            )
            non_static_probe_reqs: list[str] = []
            if probe_sample_hits:
                non_static_count = 0
                for ph in probe_sample_hits:
                    psrc = ph.get("_source") or {}
                    preq = str(psrc.get("request") or "")
                    pst = str(psrc.get("status") or "")
                    if not is_static_asset_request(preq):
                        non_static_count += 1
                        formatted = f"[{pst}] {preq[:160]}"
                        if formatted not in non_static_probe_reqs:
                            non_static_probe_reqs.append(formatted)
                non_static_ratio = non_static_count / len(probe_sample_hits)
                if non_static_count == 0 or non_static_ratio < 0.2:
                    effective_403 = 0
                    effective_404 = 0
                    unique_probe_paths = 0
                else:
                    effective_403 = int(round(raw_403 * non_static_ratio))
                    effective_404 = int(round(raw_404 * non_static_ratio))
                    unique_probe_paths = max(
                        int(round(raw_unique_probe * non_static_ratio)),
                        len(distinct_sample_paths),
                    )
            else:
                effective_403 = raw_403
                effective_404 = raw_404
                unique_probe_paths = max(raw_unique_probe, len(distinct_sample_paths))

            # Prioritize confirmed exploit/probe samples at front of sample_requests
            prioritized_samples: list[str] = []
            for r in confirmed_exploit_reqs + non_static_probe_reqs + sample_requests:
                if r not in prioritized_samples:
                    prioritized_samples.append(r)

            # Extrapolate sensitive POST rejects conservatively when sample confirms sensitive path
            auth_rejects = (
                int((ip_b.get("status_401") or {}).get("doc_count", 0) or 0)
                + raw_403
                + int((ip_b.get("status_429") or {}).get("doc_count", 0) or 0)
            )
            effective_bruteforce = auth_rejects if sensitive_post_rejects >= 2 else 0

            uniq_cips = (
                int((ip_b.get("unique_client_ips") or {}).get("value", 0) or 0)
                if is_remote_addr_bucket
                else 0
            )
            uniq_uas = (
                int((ip_b.get("unique_user_agents") or {}).get("value", 0) or 0)
                if is_remote_addr_bucket
                else 0
            )

            stats = ClientIPStats(
                site=site,
                client_ip=client_ip,
                total_requests=int(ip_b.get("doc_count", 0) or 0),
                site_total_requests=site_total,
                site_5xx_count=site_5xx,
                status_400_count=int((ip_b.get("status_400") or {}).get("doc_count", 0) or 0),
                status_401_count=int((ip_b.get("status_401") or {}).get("doc_count", 0) or 0),
                status_403_count=effective_403,
                status_404_count=effective_404,
                status_429_count=int((ip_b.get("status_429") or {}).get("doc_count", 0) or 0),
                status_5xx_count=int((ip_b.get("status_5xx") or {}).get("doc_count", 0) or 0),
                unique_probe_paths=unique_probe_paths,
                exploit_hits=verified_exploit_hits,
                sensitive_post_rejects=effective_bruteforce,
                unique_client_ips=uniq_cips,
                unique_user_agents=uniq_uas,
                write_requests=int((ip_b.get("write_requests") or {}).get("doc_count", 0) or 0),
                sample_requests=prioritized_samples,
                sample_user_agents=sample_uas,
            )
            for f in evaluate_client_ip_stats(stats, cfg):
                if f.dedup_key not in seen_keys:
                    seen_keys.add(f.dedup_key)
                    findings.append(f)

            intrusion = evaluate_internal_site_intrusion(stats, cfg, effective_baseline)
            if intrusion is not None and intrusion.dedup_key not in seen_keys:
                seen_keys.add(intrusion.dedup_key)
                findings.append(intrusion)

            # Accumulate cross-site probing evidence (exclude CDN/proxy nodes)
            has_scanner_ua = any(_SCANNER_UA_RE.search(ua) for ua in sample_uas)
            is_proxy_node = (
                uniq_cips >= cfg.cdn_proxy_min_client_ips
                or (uniq_uas >= cfg.cdn_proxy_min_user_agents and not has_scanner_ua)
            )
            site_probe_rejects = effective_403 + effective_404
            if not is_proxy_node and (site_probe_rejects >= 3 or verified_exploit_hits >= 1):
                entry = cross_site_tracker.setdefault(
                    client_ip,
                    {
                        "sites": set(),
                        "rejects": 0,
                        "exploits": 0,
                        "site_5xx": 0,
                        "samples": [],
                        "uas": [],
                    },
                )
                if site not in entry["sites"]:
                    entry["sites"].add(site)
                    entry["rejects"] += site_probe_rejects
                    entry["exploits"] += verified_exploit_hits
                    entry["site_5xx"] += site_5xx
                    for s_req in prioritized_samples[:2]:
                        tagged = f"{site} {s_req}"
                        if tagged not in entry["samples"] and len(entry["samples"]) < 5:
                            entry["samples"].append(tagged)
                    for ua in sample_uas[:1]:
                        if ua not in entry["uas"] and len(entry["uas"]) < 2:
                            entry["uas"].append(ua)

    for client_ip, entry in cross_site_tracker.items():
        probed_sites = sorted(entry["sites"])
        total_rejects = int(entry["rejects"])
        total_exploits = int(entry["exploits"])
        if (
            len(probed_sites) >= cfg.cross_site_min_sites
            and (total_rejects >= cfg.cross_site_min_probe_hits or total_exploits >= cfg.min_exploit_hits)
        ):
            sev = "P0" if (entry["site_5xx"] >= 10 or total_exploits >= cfg.min_exploit_hits) else "P1"
            sites_preview = ", ".join(probed_sites[:4])
            if len(probed_sites) > 4:
                sites_preview += f" 等 {len(probed_sites)} 个站点"
            cross_finding = AttackFinding(
                site="_global_",
                attack_type="cross_site_scan_probe",
                severity=sev,
                client_ip=client_ip,
                request_count=total_rejects + total_exploits,
                site_total_requests=total_rejects + total_exploits,
                ip_share=1.0,
                unique_paths=len(probed_sites),
                exploit_hits=total_exploits,
                backend_5xx=int(entry["site_5xx"]),
                summary=(
                    f"来源 IP {client_ip} 跨站扫描 {len(probed_sites)} 个站点（{sites_preview}），"
                    f"累计非静态 403/404 探测 {total_rejects} 次、漏洞载荷 {total_exploits} 次"
                ),
                sample_requests=entry["samples"][:5],
                sample_user_agents=entry["uas"][:2],
            )
            if cross_finding.dedup_key not in seen_keys:
                seen_keys.add(cross_finding.dedup_key)
                findings.append(cross_finding)

    return findings


def build_attack_notification(
    findings: list[AttackFinding],
    time_from: datetime,
    time_to: datetime,
) -> str:
    """Format confirmed network attack findings for WeCom / Webhook delivery."""
    type_labels = {
        "script_scan_probe": "脚本目录/接口扫描探测",
        "exploit_payload_probe": "漏洞利用载荷 / 扫描器探测",
        "cc_flood": "单 IP 高频 CC 洪泛",
        "api_bruteforce": "敏感接口高频爆破",
        "cross_site_scan_probe": "单 IP 跨站扫描探测",
        "internal_site_intrusion": "未知公网 IP 访问内部接口",
    }

    def _fmt(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")

    top_sev = "P0" if any(f.severity == "P0" for f in findings) else "P1"
    lines = [
        f"## 🛡️ LogMind 疑似网络攻击告警 ({top_sev})",
        f"**检测窗口**: {_fmt(time_from)} ~ {_fmt(time_to)} (北京时间)",
        f"**命中异常源**: {len(findings)} 条",
        "",
        "---",
    ]

    for idx, f in enumerate(findings[:5], start=1):
        label = type_labels.get(f.attack_type, f.attack_type)
        impact = (
            f"🔴 后端已受影响（站点 5xx: {f.backend_5xx} 条）"
            if f.backend_5xx >= 10
            else f"🟢 后端暂稳（站点 5xx: {f.backend_5xx} 条）"
        )
        lines.extend([
            f"**{idx}. [{f.severity}] {f.site} — {label}**",
            f"- **攻击源 IP**: `{f.client_ip}`（请求 {f.request_count} 次，占比 {f.ip_share * 100:.1f}%）",
            f"- **详情**: {f.summary}",
            f"- **后端影响**: {impact}",
        ])
        if f.sample_requests:
            lines.append(f"- **探测样例**: `{f.sample_requests[0]}`")
        if f.sample_user_agents:
            lines.append(f"- **User-Agent**: `{f.sample_user_agents[0]}`")
        lines.append("")

    if len(findings) > 5:
        lines.append(f"> 其余 {len(findings) - 5} 条攻击源已省略，请登录 LogMind 平台查看。")

    return "\n".join(lines).rstrip()
