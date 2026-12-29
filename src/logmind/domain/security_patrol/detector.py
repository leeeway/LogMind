"""ES/Redis-backed security patrol detector and blocked-IP watchlist manager."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import ipaddress
import json
import re
from typing import Any

import httpx

from logmind.core.config import Settings, get_settings
from logmind.core.logging import get_logger
from logmind.domain.security_patrol.rules import (
    AccessRecord,
    SecurityFinding,
    _PRIVATE_IP_RE,
    evaluate_security_events,
    is_ip_allowlisted,
    parse_access_hit,
    parse_allowlist_networks,
    parse_csv_set,
)

logger = get_logger(__name__)

_BLOCKED_IP_SET_KEY = "logmind:security_patrol:blocked_ips"
_DEDUP_KEY_PREFIX = "logmind:security_patrol:dedup:"
_VERIFY_CACHE_PREFIX = "logmind:security_patrol:live_verify:"
_HTML_ALLOWED_DOC_PATHS = ("/swagger-ui", "/doc.html", "/druid")
_VERIFY_NONEXISTENT_PATH = "/__logmind_nonexistent_probe_404__"
_SAFE_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")

_BASE_INGRESS_TERMS = (
    '"/actuator"',
    '".env"',
    '".git"',
    '"UNION"',
    '"WAITFOR"',
    '"SLEEP("',
    '"etc/passwd"',
    '"..;/"',
    '"jndi:"',
    '"captcha/validate"',
    '"user?account="',
    '"User?account="',
    '"/v1/sms/send/"',
)

_BASE_NGINX_TERMS = (
    '"UNION"',
    '"etc/passwd"',
    '"jndi:"',
    '"/actuator"',
    '"eval-stdin.php"',
    '"config.inc.php"',
    '"wp-login.php"',
    '"/.env"',
    '"/.git"',
)


def _lucene_or_quoted(items: frozenset[str] | list[str]) -> str:
    return " OR ".join(f'"{item}"' for item in sorted(items) if item)


def build_ingress_security_query(settings: Settings) -> str:
    """Build vendor-neutral Lucene query enriched by configured domains/terms."""
    ignored = parse_csv_set(settings.security_patrol_ignored_hosts)
    not_prefix = "".join(f'NOT "{h}" AND ' for h in sorted(ignored))

    clauses = list(_BASE_INGRESS_TERMS)
    for term in parse_csv_set(settings.security_patrol_extra_ingress_terms, lower=False):
        clauses.append(f'"{term}"')

    ingress_fin_domains = (
        parse_csv_set(settings.security_patrol_financial_domains)
        & parse_csv_set(settings.security_patrol_ingress_domains)
    ) or parse_csv_set(settings.security_patrol_ingress_domains)
    if ingress_fin_domains:
        dom_expr = _lucene_or_quoted(ingress_fin_domains)
        clauses.append(
            f"(server_name:({dom_expr}) AND "
            '("swagger" OR "api-docs" OR "doc.html" OR "druid" OR "/transfer/" '
            'OR "/create" OR "/change/" OR "notify" OR "callback" OR status:(400 OR 500)))'
        )
    return f"{not_prefix}({' OR '.join(clauses)})"


def build_nginx_security_query(settings: Settings) -> str:
    """Build Nginx access-log Lucene query from base exploit signatures + configured financial domains."""
    ignored = parse_csv_set(settings.security_patrol_ignored_hosts)
    exclusions = ['NOT "git-upload-pack"'] + [f'NOT "{h}"' for h in sorted(ignored)]
    not_prefix = " AND ".join(exclusions) + " AND "

    clauses = list(_BASE_NGINX_TERMS)
    internal_domains = parse_csv_set(settings.security_patrol_internal_domains)
    if internal_domains:
        clauses.append(
            f"(server_name:({_lucene_or_quoted(internal_domains)}) AND NOT remote_addr:10.*)"
        )

    nginx_fin_domains = (
        parse_csv_set(settings.security_patrol_financial_domains)
        - parse_csv_set(settings.security_patrol_ingress_domains)
    )
    if nginx_fin_domains:
        clauses.append(
            f"(server_name:({_lucene_or_quoted(nginx_fin_domains)}) AND "
            '("swagger" OR "api-docs" OR "doc.html" OR "druid" OR status:(400 OR 500)))'
        )
    return f"{not_prefix}({' OR '.join(clauses)})"


def parse_extra_sources(raw: str | None) -> list[dict[str, Any]]:
    """Parse ``SECURITY_PATROL_EXTRA_SOURCES`` JSON array safely."""
    if not raw or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        logger.warning("security_patrol_extra_sources_parse_failed", error=str(exc))
        return []
    if not isinstance(parsed, list):
        return []
    result: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        index_pattern = str(item.get("index") or "").strip()
        if not index_pattern:
            continue
        result.append(
            {
                "name": str(item.get("name") or index_pattern).strip(),
                "data_source_id": str(item.get("data_source_id") or "").strip() or None,
                "index": index_pattern,
                "source": str(item.get("source") or "ingress").strip().lower(),
                "webhook_url": str(item.get("webhook_url") or "").strip(),
                "ignored_hosts": str(item.get("ignored_hosts") or "").strip(),
                "spa_fallback_domains": str(item.get("spa_fallback_domains") or "").strip(),
                "extra_sensitive_paths": str(item.get("extra_sensitive_paths") or "").strip(),
                "admin_domains": str(item.get("admin_domains") or "").strip(),
            }
        )
    return result


def build_extra_source_security_query(
    settings: Settings,
    extra_source: dict[str, Any],
    blocked_ips: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Build Lucene query for an additional patrol data source."""
    ignored = parse_csv_set(settings.security_patrol_ignored_hosts) | parse_csv_set(
        extra_source.get("ignored_hosts")
    )
    exclusions = ['NOT "git-upload-pack"'] + [f'NOT "{h}"' for h in sorted(ignored)]
    not_prefix = " AND ".join(exclusions) + " AND "

    clauses = list(
        dict.fromkeys(
            [
                *_BASE_INGRESS_TERMS,
                *_BASE_NGINX_TERMS,
                '"/swagger"',
                '"/api-docs"',
                '"/doc.html"',
                '"/druid"',
            ]
        )
    )
    if blocked_ips:
        clauses.extend(f'"{ip}"' for ip in sorted(blocked_ips))
    return f"{not_prefix}({' OR '.join(clauses)})"


def build_trading_scraper_query(settings: Settings) -> str:
    """Build Lucene query for high-volume trading scraper aggregation, or empty string if unconfigured."""
    trading_domains = parse_csv_set(settings.security_patrol_trading_domains)
    scraper_terms = parse_csv_set(settings.security_patrol_trading_scraper_terms, lower=False)
    if not trading_domains or not scraper_terms:
        return ""
    return (
        f"server_name:({_lucene_or_quoted(trading_domains)}) "
        f"AND NOT status:403 AND ({_lucene_or_quoted(scraper_terms)})"
    )


class SecurityPatrolService:
    """Runs periodic ES security patrols and manages the blocked-IP watchlist."""

    async def add_blocked_ip(self, ip: str, ttl_seconds: int = 86400) -> bool:
        """Add an IP to the blocked-IP verification watchlist."""
        from logmind.core.redis import get_redis_client

        clean_ip = ip.strip()
        if not clean_ip:
            return False
        redis = get_redis_client()
        await redis.sadd(_BLOCKED_IP_SET_KEY, clean_ip)
        if ttl_seconds > 0:
            await redis.expire(_BLOCKED_IP_SET_KEY, ttl_seconds)
        return True

    async def remove_blocked_ip(self, ip: str) -> bool:
        from logmind.core.redis import get_redis_client

        clean_ip = ip.strip()
        if not clean_ip:
            return False
        redis = get_redis_client()
        await redis.srem(_BLOCKED_IP_SET_KEY, clean_ip)
        return True

    async def list_blocked_ips(self) -> set[str]:
        from logmind.core.redis import get_redis_client

        try:
            redis = get_redis_client()
            raw_members = await redis.smembers(_BLOCKED_IP_SET_KEY)
            return {
                (m.decode("utf-8") if isinstance(m, bytes) else str(m)).strip()
                for m in (raw_members or ())
                if m
            }
        except Exception as exc:
            logger.warning("security_patrol_list_blocked_ips_failed", error=str(exc))
            return set()

    async def _query_es_records(
        self,
        es_client: Any,
        index_pattern: str,
        query_string: str,
        window_start: datetime,
        window_end: datetime,
        source_label: str,
        *,
        ignored_hosts: str = "",
        size: int = 500,
    ) -> list[AccessRecord]:
        body = {
            "size": size,
            "sort": [{"@timestamp": {"order": "desc"}}],
            "query": {
                "bool": {
                    "must": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": window_start.isoformat(),
                                    "lte": window_end.isoformat(),
                                }
                            }
                        },
                        {"query_string": {"query": query_string}},
                    ]
                }
            },
        }
        try:
            resp = await es_client.search(index=index_pattern, body=body)
        except Exception as exc:
            logger.warning(
                "security_patrol_es_query_failed",
                index=index_pattern,
                error=str(exc),
            )
            return []

        hits = (resp or {}).get("hits", {}).get("hits", [])
        records: list[AccessRecord] = []
        for hit in hits:
            rec = parse_access_hit(hit, source=source_label, ignored_hosts=ignored_hosts)
            if rec is not None:
                records.append(rec)
        return records

    async def filter_uncooled(
        self,
        findings: list[SecurityFinding],
    ) -> list[SecurityFinding]:
        """Return findings not currently cooled down (allowing P1 -> P0 escalation)."""
        if not findings:
            return []
        from logmind.core.redis import get_redis_client

        redis = get_redis_client()
        fresh: list[SecurityFinding] = []
        for f in findings:
            key = f"{_DEDUP_KEY_PREFIX}{f.dedup_key}"
            try:
                raw_already = await redis.get(key)
                if raw_already:
                    already = (
                        raw_already.decode("utf-8")
                        if isinstance(raw_already, bytes)
                        else str(raw_already)
                    ).strip()
                    if not (already == "P1" and f.priority == "P0"):
                        continue
            except Exception as exc:
                logger.warning("security_patrol_dedup_read_failed", error=str(exc))
            fresh.append(f)
        return fresh

    async def mark_cooled_down(
        self,
        findings: list[SecurityFinding],
        cooldown_minutes: int = 60,
    ) -> None:
        """Persist cooldown keys only after notifications are actually delivered."""
        if not findings:
            return
        from logmind.core.redis import get_redis_client

        redis = get_redis_client()
        ttl_seconds = max(cooldown_minutes, 1) * 60
        for f in findings:
            key = f"{_DEDUP_KEY_PREFIX}{f.dedup_key}"
            try:
                await redis.setex(key, ttl_seconds, f.priority)
            except Exception as exc:
                logger.warning("security_patrol_dedup_write_failed", error=str(exc))

    async def _query_trading_scraper_findings(
        self,
        es_client: Any,
        index_pattern: str,
        query_string: str,
        window_start: datetime,
        window_end: datetime,
        *,
        p1_threshold: int = 300,
        p0_threshold: int = 1500,
        allowlist_ips: str = "",
        ignored_hosts: str = "",
        fallback_domain: str = "marketplace",
    ) -> list[SecurityFinding]:
        """Lightweight ES terms aggregation to catch high-volume scrapers without overflowing hit buffers."""
        if not query_string:
            return []
        body = {
            "size": 0,
            "query": {
                "bool": {
                    "must": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": window_start.isoformat(),
                                    "lte": window_end.isoformat(),
                                }
                            }
                        },
                        {"query_string": {"query": query_string}},
                    ]
                }
            },
            "aggs": {
                "by_ip": {
                    "terms": {
                        "field": "remote_addr.keyword",
                        "size": 10,
                        "min_doc_count": p1_threshold,
                    },
                    "aggs": {
                        "top_domains": {
                            "terms": {"field": "server_name.keyword", "size": 3}
                        },
                        "sample": {
                            "top_hits": {"size": 1}
                        },
                    },
                }
            },
        }
        try:
            resp = await es_client.search(index=index_pattern, body=body)
        except Exception as exc:
            logger.warning("security_patrol_trading_agg_failed", error=str(exc))
            return []

        allow_nets = parse_allowlist_networks(allowlist_ips)
        buckets = (
            (resp or {})
            .get("aggregations", {})
            .get("by_ip", {})
            .get("buckets", [])
        )
        findings: list[SecurityFinding] = []
        for bucket in buckets:
            ip = str(bucket.get("key") or "").strip()
            count = int(bucket.get("doc_count") or 0)
            sample_hits = (
                bucket.get("sample", {}).get("hits", {}).get("hits", [])
            )
            nodes: list[str] = []
            sample_paths: list[str] = []
            if sample_hits:
                sample_rec = parse_access_hit(
                    sample_hits[0], source="nginx", ignored_hosts=ignored_hosts
                )
                if sample_rec is None:
                    continue
                if sample_rec.client_ip != ip:
                    continue
                if sample_rec.node:
                    nodes = [sample_rec.node]
                if sample_rec.path:
                    sample_paths = [f"{sample_rec.method} {sample_rec.path}"]
            if (
                not ip
                or _PRIVATE_IP_RE.match(ip)
                or is_ip_allowlisted(ip, allow_nets)
                or count < p1_threshold
            ):
                continue
            domain_buckets = bucket.get("top_domains", {}).get("buckets", [])
            domains = [str(b.get("key")) for b in domain_buckets if b.get("key")] or [fallback_domain]
            priority = "P0" if count >= p0_threshold else "P1"
            node_desc = ", ".join(nodes) if nodes else "边缘网关节点"
            findings.append(
                SecurityFinding(
                    rule_id="trading_scraper_abuse",
                    priority=priority,
                    title="高流量交易平台接口高频扫货/爬虫抓取",
                    attacker_ip=ip,
                    count=count,
                    domains=domains,
                    sample_paths=sample_paths or ["高频列表/详情查询接口"],
                    nodes=nodes,
                    status_summary={"non_403": count},
                    latest_time=window_end.isoformat(),
                    recommendation=(
                        f"在传统 Nginx 接入节点（{node_desc}）封禁高频脚本 IP {ip}，"
                        "防止打爆缓存/数据库连接池或引发恶意抢单。"
                    ),
                )
            )
        return findings

    async def _verify_live_exposure(
        self,
        domain: str,
        path: str,
        *,
        http_client: Any | None = None,
        cache_ttl_seconds: int = 3600,
    ) -> tuple[bool, str]:
        """Read-only live verification to eliminate SPA HTML & auth-stub false positives.

        Compares ``GET https://<domain><path>`` against a nonexistent baseline path on
        the same host. Cached in Redis for 1 hour per ``(domain, path)``.
        """
        clean_domain = (domain or "").strip().lower()
        clean_path = (path or "/").strip()
        if not clean_path.startswith("/"):
            clean_path = f"/{clean_path}"

        # Never probe bare/catch-all/IP/internal hosts
        if not clean_domain or not _SAFE_HOST_RE.match(clean_domain):
            return True, "skip_unverifiable_host"
        try:
            ipaddress.ip_address(clean_domain)
            return True, "skip_ip_host"
        except ValueError:
            pass

        cache_key = f"{_VERIFY_CACHE_PREFIX}{clean_domain}:{clean_path}"
        redis = None
        try:
            from logmind.core.redis import get_redis_client

            redis = get_redis_client()
            cached = await redis.get(cache_key)
            if cached:
                val = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
                if val.startswith("false:"):
                    return False, val[6:]
                if val.startswith("true:"):
                    return True, val[5:]
        except Exception:
            redis = None

        async def _probe(client: Any) -> tuple[bool, str]:
            r_target = None
            scheme = "https"
            for candidate_scheme in ("https", "http"):
                try:
                    r_target = await client.get(f"{candidate_scheme}://{clean_domain}{clean_path}")
                    scheme = candidate_scheme
                    break
                except Exception:
                    continue
            if r_target is None:
                return True, "verify_unreachable"

            if r_target.status_code != 200:
                return False, f"live_status_{r_target.status_code}"

            ct = (r_target.headers.get("content-type") or "").lower()
            body_bytes = r_target.content or b""
            body_head = body_bytes[:256].decode("utf-8", errors="ignore").lstrip().lower()
            allow_html = any(tok in clean_path.lower() for tok in _HTML_ALLOWED_DOC_PATHS)

            if not allow_html and (
                "text/html" in ct or body_head.startswith(("<!doctype html", "<html"))
            ):
                return False, "html_spa_fallback"

            # Compare against a nonexistent baseline path on the same host
            try:
                r_base = await client.get(f"{scheme}://{clean_domain}{_VERIFY_NONEXISTENT_PATH}")
                if r_base.status_code == 200:
                    base_bytes = r_base.content or b""
                    base_ct = (r_base.headers.get("content-type") or "").lower()
                    if body_bytes.strip() == base_bytes.strip():
                        return False, "matches_nonexistent_baseline"
                    if (
                        ct.split(";")[0] == base_ct.split(";")[0]
                        and abs(len(body_bytes) - len(base_bytes)) <= 24
                    ):
                        return False, "similar_to_nonexistent_baseline"
            except Exception:
                pass

            return True, f"verified_200_{len(body_bytes)}B"

        if http_client is not None:
            is_real, reason = await _probe(http_client)
        else:
            async with httpx.AsyncClient(
                timeout=4.0,
                follow_redirects=False,
                verify=False,
                headers={"User-Agent": "LogMind-SecurityPatrol-Verify/1.0"},
            ) as client:
                is_real, reason = await _probe(client)

        if redis is not None and reason != "verify_unreachable":
            try:
                prefix = "true:" if is_real else "false:"
                await redis.setex(cache_key, cache_ttl_seconds, f"{prefix}{reason}")
            except Exception:
                pass
        return is_real, reason

    async def _filter_verified_exposures(
        self,
        findings: list[SecurityFinding],
        *,
        http_client: Any | None = None,
    ) -> list[SecurityFinding]:
        """Drop sensitive_exposure / financial_doc_exposure findings that fail live verification."""
        verified: list[SecurityFinding] = []
        for f in findings:
            if f.rule_id not in {"sensitive_exposure", "financial_doc_exposure"}:
                verified.append(f)
                continue
            domain = f.domains[0] if f.domains else ""
            raw_sample = f.sample_paths[0] if f.sample_paths else ""
            parts = raw_sample.split(None, 1)
            path = parts[1] if len(parts) == 2 else raw_sample
            if not domain or not path:
                verified.append(f)
                continue
            is_real, reason = await self._verify_live_exposure(
                domain, path, http_client=http_client
            )
            if not is_real:
                logger.info(
                    "security_patrol_exposure_suppressed_by_live_verify",
                    domain=domain,
                    path=path,
                    attacker_ip=f.attacker_ip,
                    reason=reason,
                )
                continue
            verified.append(f)
        return verified

    async def run_patrol(
        self,
        window_minutes: int | None = None,
        es_client: Any | None = None,
        now: datetime | None = None,
        mark_cooldown: bool = False,
        http_client: Any | None = None,
    ) -> tuple[list[SecurityFinding], datetime, datetime]:
        """Run one security patrol window and return uncooled findings."""
        settings = get_settings()
        win_mins = window_minutes or settings.security_patrol_window_minutes
        window_end = now or datetime.now(UTC)
        window_start = window_end - timedelta(minutes=win_mins)
        combined_allowlist = ",".join(
            part
            for part in (
                settings.security_patrol_allowlist_ips,
                settings.http_access_attack_allowlist_ips,
            )
            if part
        )

        if es_client is None:
            from logmind.core.elasticsearch import get_es_client

            es_client = get_es_client()

        blocked_ips = await self.list_blocked_ips()
        ingress_query = build_ingress_security_query(settings)
        if blocked_ips:
            ip_clauses = " OR ".join(f'"{ip}"' for ip in sorted(blocked_ips))
            ingress_query = f"({ingress_query}) OR ({ip_clauses})"
        nginx_query = build_nginx_security_query(settings)

        records: list[AccessRecord] = []
        records.extend(
            await self._query_es_records(
                es_client,
                settings.security_patrol_ingress_index,
                ingress_query,
                window_start,
                window_end,
                source_label="ingress",
                ignored_hosts=settings.security_patrol_ignored_hosts,
            )
        )
        records.extend(
            await self._query_es_records(
                es_client,
                settings.security_patrol_nginx_index,
                nginx_query,
                window_start,
                window_end,
                source_label="nginx",
                ignored_hosts=settings.security_patrol_ignored_hosts,
            )
        )

        findings = evaluate_security_events(
            records,
            blocked_ips=blocked_ips,
            allowlist_ips=combined_allowlist,
            financial_domains=settings.security_patrol_financial_domains,
            internal_domains=settings.security_patrol_internal_domains,
            trading_domains=settings.security_patrol_trading_domains,
            ingress_domains=settings.security_patrol_ingress_domains,
            spa_fallback_domains=settings.security_patrol_spa_fallback_domains,
            ingress_node_prefixes=settings.security_patrol_ingress_node_prefixes,
            extra_sensitive_paths=settings.security_patrol_extra_sensitive_paths,
            trading_scraper_terms=settings.security_patrol_trading_scraper_terms,
            bruteforce_threshold=settings.security_patrol_bruteforce_threshold,
            bruteforce_p0_threshold=settings.security_patrol_bruteforce_p0_threshold,
            exploit_threshold=settings.security_patrol_exploit_threshold,
            financial_probe_threshold=settings.security_patrol_financial_probe_threshold,
            financial_probe_p0_threshold=settings.security_patrol_financial_probe_p0_threshold,
            min_exposure_body_bytes=settings.security_patrol_min_exposure_body_bytes,
            financial_verify_400_threshold=settings.security_patrol_financial_verify_400_threshold,
            financial_write_err_threshold=settings.security_patrol_financial_write_err_threshold,
            financial_write_hits_threshold=settings.security_patrol_financial_write_hits_threshold,
            financial_callback_err_threshold=settings.security_patrol_financial_callback_err_threshold,
            trading_scraper_p1_threshold=settings.security_patrol_trading_scraper_p1_threshold,
            trading_scraper_p0_threshold=settings.security_patrol_trading_scraper_p0_threshold,
        )
        trading_query = build_trading_scraper_query(settings)
        if trading_query:
            default_trading_dom = next(
                iter(sorted(parse_csv_set(settings.security_patrol_trading_domains))),
                "marketplace",
            )
            trading_findings = await self._query_trading_scraper_findings(
                es_client,
                settings.security_patrol_nginx_index,
                trading_query,
                window_start,
                window_end,
                p1_threshold=settings.security_patrol_trading_scraper_p1_threshold,
                p0_threshold=settings.security_patrol_trading_scraper_p0_threshold,
                allowlist_ips=combined_allowlist,
                ignored_hosts=settings.security_patrol_ignored_hosts,
                fallback_domain=default_trading_dom,
            )
            existing_dedup = {f.dedup_key for f in findings}
            for tf in trading_findings:
                if tf.dedup_key not in existing_dedup:
                    findings.append(tf)

        # Scan optional extra data sources (e.g. secondary Kibana/ES clusters)
        extra_sources = parse_extra_sources(
            getattr(settings, "security_patrol_extra_sources", "")
        )
        for extra_src in extra_sources:
            extra_client = None
            should_close_extra = False
            try:
                if extra_src.get("data_source_id"):
                    from logmind.core.elasticsearch import get_log_client

                    extra_client = await get_log_client(
                        data_source_id=extra_src["data_source_id"]
                    )
                    should_close_extra = False
                else:
                    extra_client = es_client

                extra_ignored = ",".join(
                    p
                    for p in (
                        settings.security_patrol_ignored_hosts,
                        extra_src.get("ignored_hosts", ""),
                    )
                    if p
                )
                extra_spa = ",".join(
                    p
                    for p in (
                        settings.security_patrol_spa_fallback_domains,
                        extra_src.get("spa_fallback_domains", ""),
                    )
                    if p
                )
                extra_sensitive = ",".join(
                    p
                    for p in (
                        settings.security_patrol_extra_sensitive_paths,
                        extra_src.get("extra_sensitive_paths", ""),
                    )
                    if p
                )
                extra_query = build_extra_source_security_query(
                    settings, extra_src, blocked_ips=blocked_ips
                )
                extra_records = await self._query_es_records(
                    extra_client,
                    extra_src["index"],
                    extra_query,
                    window_start,
                    window_end,
                    source_label=extra_src["source"],
                    ignored_hosts=extra_ignored,
                )
                if not extra_records:
                    continue
                extra_findings = evaluate_security_events(
                    extra_records,
                    blocked_ips=blocked_ips,
                    allowlist_ips=combined_allowlist,
                    financial_domains=extra_src.get("admin_domains", ""),
                    internal_domains="",
                    trading_domains="",
                    ingress_domains="",
                    spa_fallback_domains=extra_spa,
                    ingress_node_prefixes=settings.security_patrol_ingress_node_prefixes,
                    extra_sensitive_paths=extra_sensitive,
                    trading_scraper_terms="",
                    bruteforce_threshold=settings.security_patrol_bruteforce_threshold,
                    bruteforce_p0_threshold=settings.security_patrol_bruteforce_p0_threshold,
                    exploit_threshold=settings.security_patrol_exploit_threshold,
                    financial_probe_threshold=settings.security_patrol_financial_probe_threshold,
                    financial_probe_p0_threshold=settings.security_patrol_financial_probe_p0_threshold,
                    min_exposure_body_bytes=settings.security_patrol_min_exposure_body_bytes,
                )
                for ef in extra_findings:
                    ef.webhook_url = extra_src.get("webhook_url", "")
                    ef.source_name = extra_src.get("name", "")
                    findings.append(ef)
            except Exception as exc:
                logger.warning(
                    "security_patrol_extra_source_failed",
                    source_name=extra_src.get("name"),
                    index=extra_src.get("index"),
                    error=str(exc),
                )
            finally:
                if should_close_extra and extra_client is not None:
                    await extra_client.close()

        if settings.security_patrol_live_verify_enabled and findings:
            findings = await self._filter_verified_exposures(
                findings, http_client=http_client
            )

        fresh = await self.filter_uncooled(findings)
        if mark_cooldown and fresh:
            await self.mark_cooled_down(
                fresh,
                cooldown_minutes=settings.security_patrol_cooldown_minutes,
            )
        return fresh, window_start, window_end


security_patrol_service = SecurityPatrolService()
