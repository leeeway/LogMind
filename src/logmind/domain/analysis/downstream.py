"""Deterministic downstream dependency failure extraction & correlation helpers.

Extracts downstream HTTP / Feign / RPC targets directly from application logs so
LogMind can:
  1. Auto-discover downstream BusinessLines even when ``related_services`` is
     not manually configured.
  2. Inject explicit downstream-blame guidance into the AI prompt.
  3. Surface a dedicated ``下游依赖:`` line and correlated downstream error
     summary directly in operator-facing alerts so upstream services are not
     misdiagnosed as the primary root cause.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

# Feign: feign.FeignException$InternalServerError: [500] during [GET] to [http://host:8081/path?a=1] [GatewayFeign#checkRealName(String)]
_FEIGN_RE = re.compile(
    r"feign\.FeignException(?:\$(?P<subtype>[A-Za-z0-9_]+))?:\s*"
    r"\[(?P<status>\d{3})\]\s+during\s+\[(?P<method>[A-Z]+)\]\s+to\s+"
    r"\[(?P<url>https?://[^\s\]]+)\]"
    r"(?:\s+\[(?P<client>[^\]]+)\])?",
    re.IGNORECASE,
)

# Spring RestTemplate / ResourceAccessException:
# I/O error on GET request for "http://upstream-auth.example.com/api/RealName/Verify": connect timed out
_REST_IO_RE = re.compile(
    r"I/O\s+error\s+on\s+(?P<method>[A-Z]+)\s+request\s+for\s+[\"\'](?P<url>https?://[^\"\']+)[\"\']\s*:\s*(?P<reason>[^\n;]{1,120})",
    re.IGNORECASE,
)

# Node / Next.js / generic HTTP client:
# request error: [http://apij-dao-web-internal:8081/v1/forum/... 13.0ms] ...
_REQ_ERR_RE = re.compile(
    r"request\s+error:\s*\[(?P<url>https?://[^\s\]]+)",
    re.IGNORECASE,
)

# Generic URL appearing alongside timeout / connection / 5xx errors on the same line
_LINE_URL_RE = re.compile(r"(?P<url>https?://[A-Za-z0-9._:-]+(?:/[^\s\]\"\'<>?,]*)?)")
_DOWNSTREAM_ERR_HINT_RE = re.compile(
    r"(connect\s+timed\s+out|read\s+timed\s+out|sockettimeoutexception|connection\s+refused|"
    r"connection\s+reset|unknownhostexception|no\s+route\s+to\s+host|50[0234]\b|"
    r"internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+timeout)",
    re.IGNORECASE,
)

# Downstream root-hint extraction from correlated downstream error samples
_HTML_RESPONSE_RE = re.compile(r"<!DOCTYPE\s+html|<html\b", re.IGNORECASE)
_TIMEOUT_HINT_RE = re.compile(
    r"(connect\s+timed\s+out|read\s+timed\s+out|connection\s+refused|sockettimeoutexception)",
    re.IGNORECASE,
)
_EXCEPTION_LINE_RE = re.compile(r"([A-Za-z0-9_]+(?:Exception|Error))(?::\s*([^\n]{1,100}))?")


def _clean_url(raw_url: str) -> tuple[str, str, str]:
    """Return (host, clean_path, display_target) with query string stripped."""
    try:
        parsed = urlsplit(raw_url.strip())
    except Exception:
        return "", "", ""
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "0.0.0.0"}:
        return "", "", ""
    path = (parsed.path or "/").strip()
    if len(path) > 80:
        path = path[:77] + "..."
    display = f"{host}{path}" if path and path != "/" else host
    return host, path, display


def _classify_error_kind(status: int | None, reason: str) -> str:
    lower = reason.lower()
    if "timed out" in lower or "timeout" in lower:
        return "timeout"
    if "refused" in lower or "reset" in lower or "unknownhost" in lower or "no route" in lower:
        return "connect_error"
    if status is not None:
        if status >= 500:
            return "http_5xx"
        if status >= 400:
            return "http_4xx"
    return "downstream_error"


def extract_downstream_failures(
    text: str,
    max_items: int = 5,
    exclude_hosts: list[str] | set[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Extract deduplicated downstream HTTP/Feign/RPC failure targets from log text."""
    if not text or not isinstance(text, str):
        return []

    excluded_norms: set[str] = set()
    for raw_excl in exclude_hosts or ():
        norm_excl = normalize_service_token(str(raw_excl or ""))
        if norm_excl:
            excluded_norms.add(norm_excl)

    aggregated: dict[tuple[str, str, int | None], dict[str, Any]] = {}

    def record(
        *,
        protocol: str,
        raw_url: str,
        status: int | None = None,
        method: str = "",
        client: str = "",
        reason: str = "",
    ) -> None:
        host, path, display = _clean_url(raw_url)
        if not host:
            return
        if excluded_norms and normalize_service_token(host) in excluded_norms:
            return
        key = (host, path, status)
        existing = aggregated.get(key)
        if existing:
            existing["count"] += 1
            if client and not existing.get("client"):
                existing["client"] = client
            if reason and not existing.get("reason"):
                existing["reason"] = reason[:100]
            return
        aggregated[key] = {
            "protocol": protocol,
            "target_host": host,
            "target_path": path,
            "target_label": display,
            "status": status,
            "method": method.upper(),
            "client": client.strip(),
            "error_kind": _classify_error_kind(status, reason),
            "reason": reason.strip()[:100],
            "count": 1,
        }

    # 1. Feign exceptions (highest precision)
    for m in _FEIGN_RE.finditer(text):
        status_val = int(m.group("status"))
        client = (m.group("client") or "").split("(")[0].strip()
        record(
            protocol="feign",
            raw_url=m.group("url"),
            status=status_val,
            method=m.group("method") or "",
            client=client,
            reason=m.group("subtype") or f"HTTP {status_val}",
        )

    # 2. Spring RestTemplate / I/O error
    for m in _REST_IO_RE.finditer(text):
        record(
            protocol="http",
            raw_url=m.group("url"),
            status=None,
            method=m.group("method") or "",
            reason=m.group("reason") or "",
        )

    # 3. Node / Next.js request error
    for m in _REQ_ERR_RE.finditer(text):
        record(
            protocol="http",
            raw_url=m.group("url"),
            status=None,
            reason="request error",
        )

    # 4. Fallback line scan for URLs co-occurring with timeout/connect/5xx hints
    if not aggregated:
        for line in text.splitlines():
            hint_m = _DOWNSTREAM_ERR_HINT_RE.search(line)
            if not hint_m:
                continue
            url_m = _LINE_URL_RE.search(line)
            if not url_m:
                continue
            status_val = None
            st_m = re.search(r"\b(50[0234])\b", line)
            if st_m:
                status_val = int(st_m.group(1))
            record(
                protocol="http",
                raw_url=url_m.group("url"),
                status=status_val,
                reason=hint_m.group(1),
            )

    ranked = sorted(
        aggregated.values(),
        key=lambda item: (item["count"], item["protocol"] == "feign", item["status"] or 0),
        reverse=True,
    )
    return ranked[:max_items]


def normalize_service_token(value: str) -> str:
    """Normalize a K8s service name / domain / ES index pattern for fuzzy matching.

    Examples:
        stage-account-internal-gateway-example-com -> stage-account-internal-gateway.example.com
        master-stage-account-internal-gateway.example.com* -> stage-account-internal-gateway.example.com
    """
    if not value:
        return ""
    s = value.strip().lower()
    s = re.sub(r"^\*?\.?ds-", "", s)
    s = re.sub(r"^(?:master|develop|release|prod|test)-", "", s)
    s = s.strip("*._-")
    # Convert trailing K8s dash-encoded domains like -example-com -> .example.com
    s = re.sub(r"-([a-z0-9]{2,24})-(cn|com|net|org|io|internal)$", r".\1.\2", s)
    return s


def _strip_base_domain(host: str) -> str:
    return re.sub(r"\.[a-z0-9-]{2,24}\.(?:cn|com|net|org|io|internal)$", "", host)


def match_business_lines_by_hosts(
    target_hosts: list[str],
    business_lines: list[Any],
    exclude_ids: set[str] | None = None,
) -> list[Any]:
    """Match extracted downstream hostnames against active BusinessLine rows."""
    exclude_ids = exclude_ids or set()
    normalized_targets: list[tuple[str, str]] = []
    for host in target_hosts:
        norm = normalize_service_token(host)
        if not norm:
            continue
        short = _strip_base_domain(norm)
        normalized_targets.append((norm, short))

    if not normalized_targets:
        return []

    matched: list[Any] = []
    seen: set[str] = set()
    for biz in business_lines:
        biz_id = getattr(biz, "id", "")
        if not biz_id or biz_id in exclude_ids or biz_id in seen:
            continue
        candidates = [
            normalize_service_token(getattr(biz, "name", "") or ""),
            normalize_service_token(getattr(biz, "es_index_pattern", "") or ""),
        ]
        for norm, short in normalized_targets:
            hit = False
            for cand in candidates:
                if not cand:
                    continue
                cand_short = _strip_base_domain(cand)
                if norm == cand or (len(short) >= 6 and (short == cand_short or short in cand)):
                    hit = True
                    break
            if hit:
                seen.add(biz_id)
                matched.append(biz)
                break
    return matched


def extract_downstream_root_hint(samples: list[str]) -> str:
    """Distill a concise root-cause hint from correlated downstream error samples."""
    if not samples:
        return ""
    joined = "\n".join(str(s) for s in samples[:5] if s)
    parts: list[str] = []

    # Check if downstream itself calls a deeper external host (e.g. third-party verification API)
    deeper = extract_downstream_failures(joined, max_items=1)
    if deeper:
        d = deeper[0]
        parts.append(f"更深层依赖 {d['target_label']} ({d['reason'] or d['error_kind']})")

    timeout_m = _TIMEOUT_HINT_RE.search(joined)
    if timeout_m:
        parts.append(timeout_m.group(1))
    elif _HTML_RESPONSE_RE.search(joined):
        parts.append("返回HTML错误页(非JSON)")

    exc_m = _EXCEPTION_LINE_RE.search(joined)
    if exc_m:
        exc_name = exc_m.group(1)
        if exc_name not in " ".join(parts):
            parts.append(exc_name)

    return " / ".join(parts[:3]) if parts else str(samples[0]).strip()[:100]


def format_downstream_alert_line(targets: list[dict[str, Any]]) -> str:
    """Format the operator-facing ``下游依赖:`` line for webhook alerts."""
    if not targets:
        return ""
    top = targets[0]
    label = top.get("target_label") or top.get("target_host") or ""
    if not label:
        return ""
    meta: list[str] = []
    if top.get("status"):
        meta.append(f"HTTP {top['status']}")
    elif top.get("error_kind") == "timeout":
        meta.append("连接/响应超时")
    elif top.get("error_kind") == "connect_error":
        meta.append("连接失败")
    if top.get("client"):
        meta.append(str(top["client"]))
    suffix = f" ({', '.join(meta)})" if meta else ""
    extra = f" 等 {len(targets)} 个下游" if len(targets) > 1 else ""
    return f"{label}{suffix}{extra} [当前服务受下游牵连]"
