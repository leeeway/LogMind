"""Deterministic rules for detecting security probing, exposure, and block bypasses.

Designed as Layer-1 of LogMind's two-stage security patrol funnel:
  1. Fault-tolerant parsing of K8s Ingress & Nginx JSON logs (handles binary upload
     invalid escapes, CDN ``client_ip`` vs ``remote_addr``, and host/node separation).
  2. False-positive suppression for SPA fallback HTML pages and gateway error stubs.
  3. High-signal deterministic detectors (fully configurable via Settings / env vars):
     - ``block_bypass`` (P0): Watchlisted/blocked IP still getting non-403 responses.
     - ``sensitive_exposure`` (P0): Public 200 OK on internal/sensitive endpoints.
     - ``bruteforce_abuse`` (P0/P1): High-frequency captcha/SMS/password brute-force.
     - ``financial_*`` (P0): Internal module exposure, doc exposure, targeted probes,
       verification/transfer/callback abuse on configured T0 financial domains.
     - ``trading_scraper_abuse`` (P1/P0): High-volume scraping on configured marketplace domains.
     - ``exploit_probe`` (P1): SQLi, path traversal, JNDI, RCE, or webshell probes.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

_CST = ZoneInfo("Asia/Shanghai")

# Known SPA/default fallback page sizes and gateway stub response sizes
DEFAULT_FALLBACK_BODY_SIZES = frozenset({0, 100, 87120, 87173, 140454})
EXTENDED_SPA_FALLBACK_SIZES = frozenset({749, 1232, 1612})

# Internal/private IPs ignored as public attackers
_PRIVATE_IP_RE = re.compile(
    r"^(?:10\.|127\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|::1|localhost)"
)

# Financial doc / console / debug paths that must not be exposed on payment sites
_FINANCIAL_DOC_CONSOLE_PATH_RE = re.compile(
    r"(?:"
    r"/swagger(?:-ui|/resources|$)|"
    r"/v[23]/api-docs(?:/|$)|"
    r"/doc\.html(?:/|$)|"
    r"/druid(?:/|$)|"
    r"/actuator(?:/|$)|"
    r"/\.env(?:/|$)|"
    r"/\.git(?:/|$)"
    r")",
    re.IGNORECASE,
)

# Payment / recharge password or SMS verification endpoints
_PAYMENT_VERIFY_PATH_RE = re.compile(
    r"(?:/[a-z0-9_-]*pay/recharge/|/[a-z0-9_-]*payment/)",
    re.IGNORECASE,
)

# Sensitive financial write/transfer/exchange endpoints
_FINANCIAL_WRITE_PATH_RE = re.compile(
    r"(?:/pay/[a-z0-9_-]+/transfer/|/directpay/[^/]+/create|/change/)",
    re.IGNORECASE,
)

# Payment async callback / notify endpoints
_PAYMENT_CALLBACK_PATH_RE = re.compile(
    r"(?:^|/)(?:notify|callback|paycallback|alipaynotify|wxnotify)(?:/|$|\?)",
    re.IGNORECASE,
)

# Base sensitive / internal endpoints that must never return real 200 data on public ingress
_BASE_SENSITIVE_PATTERNS = (
    r"/user$",
    r"/actuator(?:/env|/heapdump|/mappings|/gateway/routes|/beans|/configprops)(?:/|$)",
    r"/\.env(?:/|$)",
    r"/\.git/config(?:/|$)",
)

# Brute-force / SMS abuse targets
_BRUTEFORCE_PATH_RE = re.compile(
    r"(?:/captcha/validate|/v1/sms/send/[a-z0-9_-]+|/pwdchecker|/login/async)",
    re.IGNORECASE,
)

# Exploit payload patterns (SQLi, traversal, JNDI, RCE, PHP/ASP webshells)
_EXPLOIT_PAYLOAD_RE = re.compile(
    r"(?:"
    r"union(?:\+|%20|\s)+select|"
    r"waitfor(?:\+|%20|\s)+delay|"
    r"sleep\s*\(|"
    r"etc/passwd|"
    r"\.\.;/|"
    r"\.\.%2f|"
    r"jndi:|"
    r"/actuator/gateway/routes|"
    r"eval-stdin\.php|"
    r"config\.inc\.php|"
    r"wp-login\.php|"
    r"xp_cmdshell"
    r")",
    re.IGNORECASE,
)

# Fallback regexes when raw log JSON contains broken binary escape sequences
_FALLBACK_FIELD_RES = {
    k: re.compile(rf'"{k}"\s*:\s*"([^"]*)"')
    for k in (
        "server_name",
        "http_host",
        "client_ip",
        "remote_addr",
        "request",
        "status",
        "body_bytes_sent",
        "time_local",
        "hostname",
        "http_user_agent",
    )
}


def parse_csv_set(raw: str | set[str] | frozenset[str] | None, *, lower: bool = True) -> frozenset[str]:
    """Normalize a comma-separated string or set into a clean frozenset."""
    if not raw:
        return frozenset()
    if isinstance(raw, (set, frozenset)):
        items = raw
    else:
        items = str(raw).split(",")
    return frozenset(
        (s.strip().lower() if lower else s.strip())
        for s in items
        if s and str(s).strip()
    )


def build_sensitive_path_re(extra_sensitive_paths: str = "") -> re.Pattern[str]:
    """Build combined regex for sensitive endpoints from base + configured patterns."""
    patterns = list(_BASE_SENSITIVE_PATTERNS)
    for item in (extra_sensitive_paths or "").split(","):
        token = item.strip()
        if token:
            patterns.append(token)
    return re.compile(r"^(?:" + "|".join(patterns) + r")", re.IGNORECASE)


def build_trading_scraper_re(scraper_terms: str = "") -> re.Pattern[str] | None:
    """Build regex matching configured high-frequency marketplace scraper endpoints."""
    terms = [re.escape(t.strip()) for t in (scraper_terms or "").split(",") if t.strip()]
    if not terms:
        return None
    return re.compile(r"(?:" + "|".join(terms) + r")", re.IGNORECASE)


@dataclass(frozen=True)
class AccessRecord:
    """Normalized HTTP access log entry from Ingress or Nginx."""

    client_ip: str
    domain: str
    node: str
    method: str
    path: str
    raw_request: str
    status: int
    body_bytes: int
    timestamp: str
    user_agent: str = ""
    source: str = "ingress"


@dataclass
class SecurityFinding:
    """Actionable security finding produced by deterministic patrol rules."""

    rule_id: str
    priority: str  # "P0" | "P1"
    title: str
    attacker_ip: str
    count: int
    domains: list[str] = field(default_factory=list)
    sample_paths: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)
    status_summary: dict[str, int] = field(default_factory=dict)
    body_sizes: list[int] = field(default_factory=list)
    latest_time: str = ""
    recommendation: str = ""
    webhook_url: str = ""
    source_name: str = ""

    @property
    def dedup_key(self) -> str:
        top_domain = self.domains[0] if self.domains else "global"
        return f"{self.rule_id}:{self.attacker_ip}:{top_domain}"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


def parse_access_hit(
    raw_hit: dict[str, Any] | str,
    source: str = "ingress",
    ignored_hosts: set[str] | frozenset[str] | str = frozenset(),
) -> AccessRecord | None:
    """Fault-tolerantly parse an ES hit or raw JSON line into an ``AccessRecord``."""
    obj: dict[str, Any] | None = None
    if isinstance(raw_hit, dict):
        inner = raw_hit.get("_source") or raw_hit.get("source") or raw_hit
        if isinstance(inner, str):
            raw_hit = inner
        elif isinstance(inner, dict):
            obj = inner
            msg = obj.get("message")
            if isinstance(msg, str) and msg.startswith("{"):
                try:
                    obj = json.loads(msg)
                except Exception:
                    pass

    if obj is None and isinstance(raw_hit, str):
        try:
            parsed = json.loads(raw_hit)
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            obj = {
                k: (m.group(1) if (m := rx.search(raw_hit)) else "")
                for k, rx in _FALLBACK_FIELD_RES.items()
            }

    if not obj:
        return None

    # Prefer client_ip for CDN-fronted sites so CDN origin IPs are never flagged as attackers.
    raw_client_ip = str(obj.get("client_ip") or "").strip()
    raw_remote_addr = str(obj.get("remote_addr") or "").strip()
    client_ip = (raw_client_ip or raw_remote_addr).split(",")[0].strip()
    if not client_ip or _PRIVATE_IP_RE.match(client_ip):
        return None

    domain = str(obj.get("server_name") or obj.get("http_host") or "_").strip().lower()
    ignored_set = parse_csv_set(ignored_hosts)
    if domain in ignored_set:
        return None

    host_field = obj.get("host")
    if isinstance(host_field, dict):
        node = str(host_field.get("name") or obj.get("hostname") or "").strip()
    else:
        node = str(obj.get("hostname") or host_field or "").strip()

    raw_req = str(obj.get("request") or obj.get("request_uri") or "").strip()
    if not raw_req or "git-upload-pack" in raw_req:
        return None

    parts = raw_req.split()
    if len(parts) >= 2 and parts[0].isupper():
        method = parts[0]
        uri = parts[1]
    else:
        method = "GET"
        uri = parts[0]
    path = uri.split("?", 1)[0]

    # Ignore Istio/Envoy unrouted 404 noise (e.g. random scanners hitting raw public IPs)
    response_flags = str(obj.get("response_flags") or "").strip()
    status_code = _safe_int(obj.get("status"), 0)
    if response_flags == "NoRouteFound" and status_code == 404:
        return None

    return AccessRecord(
        client_ip=client_ip,
        domain=domain,
        node=node,
        method=method,
        path=path,
        raw_request=raw_req[:240],
        status=status_code,
        body_bytes=_safe_int(obj.get("body_bytes_sent") or obj.get("bytes_sent"), 0),
        timestamp=str(obj.get("time_local") or obj.get("@timestamp") or ""),
        user_agent=str(obj.get("http_user_agent") or "")[:120],
        source=source,
    )


def is_spa_fallback_false_positive(
    record: AccessRecord,
    fallback_sizes: frozenset[int] = DEFAULT_FALLBACK_BODY_SIZES,
    spa_fallback_domains: frozenset[str] = frozenset({"_"}),
    min_real_body_bytes: int = 128,
) -> bool:
    """Return True if a 200 response is a short auth-error stub or SPA fallback HTML."""
    if record.status != 200:
        return False
    if record.body_bytes < min_real_body_bytes:
        return True
    if record.domain == "_" or record.domain in spa_fallback_domains:
        if record.body_bytes in fallback_sizes or record.body_bytes in EXTENDED_SPA_FALLBACK_SIZES:
            return True
    if record.body_bytes in fallback_sizes:
        return True
    return False


def _is_multi_path_same_size_spa_fallback(
    recs: list[AccessRecord],
    *,
    max_size_spread: int = 24,
) -> bool:
    """Detect SPA ``try_files $uri /index.html`` fallback across >=2 distinct probe paths.

    Real files like ``/.env``, ``/.git/config``, and ``/actuator/env`` (or
    ``/swagger-ui.html`` vs ``/v2/api-docs``) never return virtually identical
    byte lengths, whereas a static SPA frontend returns the exact same
    ``index.html`` (with <=24B gzip variance) for every unknown path.
    """
    by_domain: dict[str, list[AccessRecord]] = defaultdict(list)
    for r in recs:
        by_domain[r.domain].append(r)

    if not by_domain:
        return False

    for dom_recs in by_domain.values():
        distinct_paths = {r.path.lower() for r in dom_recs}
        if len(distinct_paths) < 2:
            return False
        sizes = [r.body_bytes for r in dom_recs]
        if max(sizes) - min(sizes) > max_size_spread:
            return False
    return True


def _is_unbreached_financial_probe(
    recs: list[AccessRecord],
    *,
    spa_fallback_domains: frozenset[str],
    min_real_body_bytes: int,
) -> bool:
    """Return True when all probe responses are 404/405 or SPA fallback fake-200s.

    Pure 404/405 blind scans (e.g. PHPUnit payloads against a .NET/Java site)
    and multi-path identical-size SPA fallback HTML responses (e.g. fixed 749B
    on ``spa.example.com``) never reached real backend handlers and should stay
    at P1 instead of paging P0.
    """
    if not recs:
        return True
    non_200 = [r for r in recs if r.status != 200]
    if any(r.status not in (404, 405) for r in non_200):
        return False
    ok_200 = [r for r in recs if r.status == 200]
    if not ok_200:
        return True
    remaining_200 = [
        r
        for r in ok_200
        if not is_spa_fallback_false_positive(
            r,
            spa_fallback_domains=spa_fallback_domains,
            min_real_body_bytes=min_real_body_bytes,
        )
    ]
    if not remaining_200:
        return True
    return _is_multi_path_same_size_spa_fallback(remaining_200)


def _block_location_hint(
    domains: list[str],
    nodes: list[str],
    *,
    ingress_domains: frozenset[str] = frozenset(),
    ingress_node_prefixes: tuple[str, ...] = ("ingress",),
) -> str:
    """Return actionable edge blocking location (Ingress vs Nginx)."""
    upper_prefixes = tuple(p.upper() for p in ingress_node_prefixes if p)
    if any(
        (upper_prefixes and n.upper().startswith(upper_prefixes)) or "ingress" in n.lower()
        for n in nodes
    ):
        return "external-ingress-nginx 全局 ConfigMap (deny)"
    if ingress_domains and any(d in ingress_domains for d in domains):
        return "external-ingress-nginx 全局 ConfigMap (deny)"
    node_desc = ", ".join(nodes) if nodes else "边缘网关节点"
    return f"传统 Nginx 接入节点（{node_desc}）deny / 防火墙"


def parse_allowlist_networks(raw_csv: str) -> list[ipaddress._BaseNetwork]:
    """Parse comma-separated IPs or CIDRs into ip_network objects."""
    nets: list[ipaddress._BaseNetwork] = []
    for item in (raw_csv or "").split(","):
        token = item.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return nets


def is_ip_allowlisted(ip: str, networks: list[ipaddress._BaseNetwork]) -> bool:
    """Return True when ``ip`` belongs to any allowlisted IP/CIDR."""
    if not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def evaluate_security_events(
    records: list[AccessRecord],
    *,
    blocked_ips: set[str] | frozenset[str] = frozenset(),
    allowlist_ips: str = "",
    financial_domains: set[str] | frozenset[str] | str = frozenset(),
    internal_domains: set[str] | frozenset[str] | str = frozenset(),
    trading_domains: set[str] | frozenset[str] | str = frozenset(),
    ingress_domains: set[str] | frozenset[str] | str = frozenset(),
    spa_fallback_domains: set[str] | frozenset[str] | str = frozenset(),
    ingress_node_prefixes: str = "ingress",
    extra_sensitive_paths: str = "",
    trading_scraper_terms: str = "",
    bruteforce_threshold: int = 50,
    bruteforce_p0_threshold: int = 500,
    exploit_threshold: int = 5,
    sensitive_threshold: int = 1,
    financial_probe_threshold: int = 5,
    financial_probe_p0_threshold: int = 30,
    min_exposure_body_bytes: int = 128,
    financial_verify_400_threshold: int = 20,
    financial_write_err_threshold: int = 10,
    financial_write_hits_threshold: int = 50,
    financial_callback_err_threshold: int = 10,
    trading_scraper_p1_threshold: int = 300,
    trading_scraper_p0_threshold: int = 1500,
) -> list[SecurityFinding]:
    """Evaluate normalized access records and return deduplicated P0/P1 findings."""
    findings: list[SecurityFinding] = []
    if not records:
        return findings

    allow_nets = parse_allowlist_networks(allowlist_ips)
    if allow_nets:
        records = [r for r in records if not is_ip_allowlisted(r.client_ip, allow_nets)]
        if not records:
            return findings

    fin_t0_set = parse_csv_set(financial_domains)
    fin_internal_set = parse_csv_set(internal_domains)
    trading_set = parse_csv_set(trading_domains)
    ingress_dom_set = parse_csv_set(ingress_domains)
    spa_dom_set = parse_csv_set(spa_fallback_domains) | {"_"}
    node_prefixes = tuple(
        p.strip() for p in (ingress_node_prefixes or "ingress").split(",") if p.strip()
    )
    sensitive_path_re = build_sensitive_path_re(extra_sensitive_paths)
    trading_scraper_re = build_trading_scraper_re(trading_scraper_terms)

    def _loc(doms: list[str], nds: list[str]) -> str:
        return _block_location_hint(
            doms,
            nds,
            ingress_domains=ingress_dom_set,
            ingress_node_prefixes=node_prefixes,
        )

    # 1. Blocked-IP bypass detection (P0)
    if blocked_ips:
        bypass_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if rec.client_ip in blocked_ips and rec.status != 403:
                bypass_by_ip[rec.client_ip].append(rec)
        for ip, recs in bypass_by_ip.items():
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            statuses = dict(Counter(str(r.status) for r in recs))
            findings.append(
                SecurityFinding(
                    rule_id="block_bypass",
                    priority="P0",
                    title="已封禁 IP 仍被放行（封禁未生效/被绕过）",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"IP {ip} 在观察清单内但仍穿透节点 {', '.join(nodes) or '未知'}，"
                        "请核对宿主机 ipset/LB 安全组绕过，直接在 external-ingress-nginx 全局 ConfigMap 加 deny。"
                    ),
                )
            )

    # 2. Sensitive / internal endpoint returning real 200 OK (P0)
    sensitive_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
    for rec in records:
        if rec.status == 200 and sensitive_path_re.match(rec.path):
            if not is_spa_fallback_false_positive(
                rec,
                spa_fallback_domains=spa_dom_set,
                min_real_body_bytes=min_exposure_body_bytes,
            ):
                sensitive_by_ip[rec.client_ip].append(rec)

    for ip, recs in sensitive_by_ip.items():
        if len(recs) < sensitive_threshold:
            continue
        if _is_multi_path_same_size_spa_fallback(recs):
            continue
        domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
        paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
        nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
        sizes = sorted({r.body_bytes for r in recs})[:5]
        findings.append(
            SecurityFinding(
                rule_id="sensitive_exposure",
                priority="P0",
                title="公网敏感/内部接口返回真实 200 数据（疑似暴露泄露）",
                attacker_ip=ip,
                count=len(recs),
                domains=domains,
                sample_paths=paths,
                nodes=nodes,
                status_summary={"200": len(recs)},
                body_sizes=sizes,
                latest_time=max((r.timestamp for r in recs), default=""),
                recommendation=(
                    f"立即核查 {', '.join(domains)} 网关白名单路由与 Ingress 封禁规则，"
                    f"并在 {_loc(domains, nodes)} 封禁 {ip}。"
                ),
            )
        )

    # 3. High-frequency brute-force / SMS abuse (P0/P1)
    brute_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
    for rec in records:
        if rec.status != 403 and _BRUTEFORCE_PATH_RE.search(rec.path):
            brute_by_ip[rec.client_ip].append(rec)

    for ip, recs in brute_by_ip.items():
        if len(recs) < bruteforce_threshold:
            continue
        priority = "P0" if len(recs) >= bruteforce_p0_threshold else "P1"
        domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
        paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
        nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
        statuses = dict(Counter(str(r.status) for r in recs))
        findings.append(
            SecurityFinding(
                rule_id="bruteforce_abuse",
                priority=priority,
                title="验证码/短信/登录接口高频暴力探测",
                attacker_ip=ip,
                count=len(recs),
                domains=domains,
                sample_paths=paths,
                nodes=nodes,
                status_summary=statuses,
                latest_time=max((r.timestamp for r in recs), default=""),
                recommendation=(
                    f"在 {_loc(domains, nodes)} 拉黑 {ip}，并核查 {', '.join(domains)} "
                    "是否存在共享 Ingress 旁路或缺失图形验证码校验。"
                ),
            )
        )

    # 4. Financial / payment / billing / exchange dedicated P0 rules
    # 4a. Pure internal module domain hit by public IP (P0)
    if fin_internal_set:
        fin_internal_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if rec.domain in fin_internal_set and rec.status != 403:
                fin_internal_by_ip[rec.client_ip].append(rec)

        for ip, recs in fin_internal_by_ip.items():
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            statuses = dict(Counter(str(r.status) for r in recs))
            sizes = sorted({r.body_bytes for r in recs if r.status == 200})[:5]
            findings.append(
                SecurityFinding(
                    rule_id="financial_internal_exposure",
                    priority="P0",
                    title="内部资金模块域名遭公网 IP 访问（疑似内网域暴露）",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    body_sizes=sizes,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"立即在 {_loc(domains, nodes)} 封禁 {ip}，"
                        "并对该内部资金域名配置仅允许内网网段访问（allow/deny）。"
                    ),
                )
            )

    promoted_financial_keys: set[tuple[str, str]] = set()
    if fin_t0_set:
        # 4b. Financial T0 domain doc/console real 200 exposure (P0)
        fin_doc_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if (
                rec.domain in fin_t0_set
                and rec.status == 200
                and _FINANCIAL_DOC_CONSOLE_PATH_RE.search(rec.path)
                and not is_spa_fallback_false_positive(
                    rec,
                    spa_fallback_domains=spa_dom_set,
                    min_real_body_bytes=min_exposure_body_bytes,
                )
            ):
                fin_doc_by_ip[rec.client_ip].append(rec)

        for ip, recs in fin_doc_by_ip.items():
            if _is_multi_path_same_size_spa_fallback(recs):
                continue
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            sizes = sorted({r.body_bytes for r in recs})[:5]
            findings.append(
                SecurityFinding(
                    rule_id="financial_doc_exposure",
                    priority="P0",
                    title="资金核心站点文档/控制台返回真实 200（高危暴露）",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary={"200": len(recs)},
                    body_sizes=sizes,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"立即在 {_loc(domains, nodes)} 直接 403 封堵 swagger/druid/actuator，"
                        f"并拉黑 {ip}。"
                    ),
                )
            )

        # 4c. Targeted exploit/doc probe on T0 financial domains (P1 for drive-by scans, P0 at >= 30 hits)
        fin_probe_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if rec.domain in fin_t0_set and rec.status != 403:
                if _EXPLOIT_PAYLOAD_RE.search(rec.raw_request) or _FINANCIAL_DOC_CONSOLE_PATH_RE.search(rec.path):
                    fin_probe_by_ip[rec.client_ip].append(rec)

        for ip, recs in fin_probe_by_ip.items():
            if len(recs) < financial_probe_threshold:
                continue
            unbreached = _is_unbreached_financial_probe(
                recs,
                spa_fallback_domains=spa_dom_set,
                min_real_body_bytes=min_exposure_body_bytes,
            )
            priority = (
                "P0"
                if (len(recs) >= financial_probe_p0_threshold and not unbreached)
                else "P1"
            )
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            for d in domains:
                promoted_financial_keys.add((ip, d))
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            statuses = dict(Counter(str(r.status) for r in recs))
            findings.append(
                SecurityFinding(
                    rule_id="financial_targeted_probe",
                    priority=priority,
                    title="支付/充值/计费/兑换核心站点遭高频定向渗透扫描",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"立即在 {_loc(domains, nodes)} 封禁扫描源 {ip}，"
                        "并核查响应字节数确认未击穿鉴权或返回真实业务数据。"
                    ),
                )
            )

        # 4d. Financial verification brute-force / transfer abuse / callback forgery (P0)
        verify_400_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        fin_write_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        fin_cb_err_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if rec.domain not in fin_t0_set or rec.status == 403:
                continue
            if rec.status == 400 and _PAYMENT_VERIFY_PATH_RE.search(rec.path):
                verify_400_by_ip[rec.client_ip].append(rec)
            if _FINANCIAL_WRITE_PATH_RE.search(rec.path):
                fin_write_by_ip[rec.client_ip].append(rec)
            if rec.status in (400, 500) and _PAYMENT_CALLBACK_PATH_RE.search(rec.path):
                fin_cb_err_by_ip[rec.client_ip].append(rec)

        for ip, recs in verify_400_by_ip.items():
            if len(recs) < financial_verify_400_threshold:
                continue
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            findings.append(
                SecurityFinding(
                    rule_id="financial_abuse_bruteforce",
                    priority="P0",
                    title="充值验密/余额支付接口高频 400 暴破探测",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary={"400": len(recs)},
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"立即在 {_loc(domains, nodes)} 封禁 {ip}，"
                        "并核查该订单/账号是否触发密码或短验证码暴破。"
                    ),
                )
            )

        for ip, recs in fin_write_by_ip.items():
            err_cnt = sum(1 for r in recs if r.status in (400, 500))
            if err_cnt < financial_write_err_threshold and len(recs) < financial_write_hits_threshold:
                continue
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            statuses = dict(Counter(str(r.status) for r in recs))
            findings.append(
                SecurityFinding(
                    rule_id="financial_abuse_bruteforce",
                    priority="P0",
                    title="转账/直充/兑换核心接口高频异常探测",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"立即在 {_loc(domains, nodes)} 封禁 {ip}，"
                        "核查是否绕过前端鉴权或批量刷取账单/兑换接口。"
                    ),
                )
            )

        for ip, recs in fin_cb_err_by_ip.items():
            if len(recs) < financial_callback_err_threshold:
                continue
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            statuses = dict(Counter(str(r.status) for r in recs))
            findings.append(
                SecurityFinding(
                    rule_id="financial_callback_probe",
                    priority="P0",
                    title="支付回调/通知接口高频异常探测（疑似伪造回调）",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"核对 {ip} 是否为第三方支付渠道官方回调 IP，若非渠道 IP 请立即在 "
                        f"{_loc(domains, nodes)} 封禁并排查验签日志。"
                    ),
                )
            )

    # 4e. High-volume trading/marketplace scraper abuse (P1 -> P0)
    if trading_set and trading_scraper_re is not None:
        trading_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
        for rec in records:
            if rec.domain in trading_set and rec.status != 403 and trading_scraper_re.search(rec.path):
                trading_by_ip[rec.client_ip].append(rec)

        for ip, recs in trading_by_ip.items():
            if len(recs) < trading_scraper_p1_threshold:
                continue
            priority = "P0" if len(recs) >= trading_scraper_p0_threshold else "P1"
            domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
            paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
            nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
            statuses = dict(Counter(str(r.status) for r in recs))
            findings.append(
                SecurityFinding(
                    rule_id="trading_scraper_abuse",
                    priority=priority,
                    title="高流量交易平台接口高频扫货/爬虫抓取",
                    attacker_ip=ip,
                    count=len(recs),
                    domains=domains,
                    sample_paths=paths,
                    nodes=nodes,
                    status_summary=statuses,
                    latest_time=max((r.timestamp for r in recs), default=""),
                    recommendation=(
                        f"在 {_loc(domains, nodes)} 封禁高频脚本 IP {ip}，"
                        "防止打爆缓存/数据库连接池或引发恶意抢单。"
                    ),
                )
            )

    # 5. General exploit / injection / traversal / webshell probes (P1)
    exploit_by_ip: dict[str, list[AccessRecord]] = defaultdict(list)
    for rec in records:
        if (rec.client_ip, rec.domain) in promoted_financial_keys:
            continue
        if rec.status != 403 and _EXPLOIT_PAYLOAD_RE.search(rec.raw_request):
            exploit_by_ip[rec.client_ip].append(rec)

    for ip, recs in exploit_by_ip.items():
        if len(recs) < exploit_threshold:
            continue
        domains = [d for d, _ in Counter(r.domain for r in recs).most_common(5)]
        paths = [p for p, _ in Counter(f"{r.method} {r.path}" for r in recs).most_common(3)]
        nodes = [n for n, _ in Counter(r.node for r in recs if r.node).most_common(5)]
        statuses = dict(Counter(str(r.status) for r in recs))
        findings.append(
            SecurityFinding(
                rule_id="exploit_probe",
                priority="P1",
                title="疑似注入/路径穿越/RCE 载荷持续扫描",
                attacker_ip=ip,
                count=len(recs),
                domains=domains,
                sample_paths=paths,
                nodes=nodes,
                status_summary=statuses,
                latest_time=max((r.timestamp for r in recs), default=""),
                recommendation=f"确认未击穿后在 {_loc(domains, nodes)} 封禁扫描源 {ip}。",
            )
        )

    rank = {"P0": 0, "P1": 1}
    findings.sort(key=lambda f: (rank.get(f.priority, 9), -f.count))
    return findings


def format_security_alert_markdown(
    findings: list[SecurityFinding],
    window_start: datetime,
    window_end: datetime,
) -> str:
    """Format security findings into a concise WeChat Work markdown alert."""
    if not findings:
        return ""
    start_cst = window_start.astimezone(_CST).strftime("%Y-%m-%d %H:%M")
    end_cst = window_end.astimezone(_CST).strftime("%H:%M")
    p0_cnt = sum(1 for f in findings if f.priority == "P0")
    p1_cnt = sum(1 for f in findings if f.priority == "P1")
    header_icon = "🔴" if p0_cnt > 0 else "🟡"

    lines = [
        f"{header_icon} **安全探测渗透巡检告警**",
        f"时间窗口: {start_cst} ~ {end_cst} (北京时间)",
        f"需要关注: P0 {p0_cnt}个，P1 {p1_cnt}个",
        "",
    ]
    for idx, f in enumerate(findings[:8], start=1):
        icon = "🔴" if f.priority == "P0" else "🟡"
        status_str = ", ".join(f"{k}:{v}" for k, v in sorted(f.status_summary.items()))
        size_str = f" | 响应大小: {','.join(f'{s}B' for s in f.body_sizes)}" if f.body_sizes else ""
        node_str = f" | 节点: {', '.join(f.nodes)}" if f.nodes else ""
        if f.rule_id in {"sensitive_exposure", "financial_doc_exposure"} or (
            f.rule_id == "financial_internal_exposure" and "200" in f.status_summary
        ):
            breach_str = "疑似击穿（返回真实 200 非兜底响应，需立刻核查泄露面）"
        else:
            breach_str = "探测/暴破/绕过阶段（未见敏感接口真实 200 泄露）"
        lines.append(f"{idx}. {icon} **[{f.priority}] {f.title}**")
        lines.append(f"- 攻击源 IP: `{f.attacker_ip}`（{f.count} 次{node_str}）")
        lines.append(f"- 目标站点: {', '.join(f.domains)}")
        lines.append(f"- 代表接口: {', '.join(f.sample_paths)}")
        lines.append(f"- 状态分布: {status_str}{size_str}")
        lines.append(f"- 击穿研判: {breach_str}")
        lines.append(f"- 处置建议: {f.recommendation}")
        lines.append("")
    return "\n".join(lines).strip()
