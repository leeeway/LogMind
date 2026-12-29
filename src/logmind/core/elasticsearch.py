"""
Elasticsearch & Multi-Datasource Log Client

Supports:
1. Direct Elasticsearch clusters (``es_direct``) via ``AsyncElasticsearch``.
2. Kibana Console Proxy spaces (``kibana_proxy``) via ``httpx.AsyncClient``,
   allowing log search/count/mget and index-pattern discovery through Kibana
   without requiring direct ES port access or cluster-level monitoring privileges.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import httpx
from elasticsearch import AsyncElasticsearch

from logmind.core.config import get_settings
from logmind.core.logging import get_logger
from logmind.core.runtime import is_celery_runtime

logger = get_logger(__name__)

is_celery = is_celery_runtime()
_celery_es_client: AsyncElasticsearch | None = None
_celery_ds_clients: dict[str, Any] = {}
_cached_ds_clients: dict[str, Any] = {}


@dataclass(frozen=True)
class DataSourceConfig:
    """Resolved connection configuration for a log data source."""

    id: str
    name: str
    source_type: str  # "es_direct" | "kibana_proxy"
    hosts: str
    kibana_space: str = ""
    username: str = ""
    password: str = ""
    verify_certs: bool = False
    request_timeout: int = 30

    @property
    def hosts_list(self) -> list[str]:
        return [h.strip().rstrip("/") for h in self.hosts.split(",") if h.strip()]


class _KibanaProxyCatAPI:
    """Minimal ``client.cat`` compatibility shim backed by Kibana Saved Objects."""

    def __init__(self, proxy: KibanaProxyClient):
        self._proxy = proxy

    async def indices(
        self,
        index: str = "*",
        format: str = "json",
        h: str | None = None,
        **_: Any,
    ) -> list[dict[str, str]]:
        patterns = await self._proxy.list_index_patterns()
        match_globs = [p.strip() for p in (index or "*").split(",") if p.strip()]
        results: list[dict[str, str]] = []
        for title in patterns:
            if match_globs and not any(fnmatch.fnmatch(title, g) for g in match_globs):
                continue
            results.append(
                {
                    "index": title,
                    "health": "green",
                    "status": "open",
                    "docs.count": "0",
                    "store.size": "0b",
                }
            )
        return results


class _KibanaProxyClusterAPI:
    """Minimal ``client.cluster`` compatibility shim using Kibana Saved Objects probe."""

    def __init__(self, proxy: KibanaProxyClient):
        self._proxy = proxy

    async def health(self) -> dict[str, Any]:
        total = await self._proxy.probe_saved_objects()
        space_label = self._proxy.kibana_space or "default"
        return {
            "status": "green",
            "cluster_name": f"kibana-proxy:{space_label}",
            "number_of_nodes": 1,
            "index_patterns": total,
        }


class _KibanaProxyIndicesAPI:
    """Minimal ``client.indices`` compatibility shim."""

    def __init__(self, proxy: KibanaProxyClient):
        self._proxy = proxy

    async def exists(self, index: str) -> bool:
        try:
            await self._proxy.search(index=index, size=0)
            return True
        except Exception:
            return False


class KibanaProxyClient:
    """
    Async Elasticsearch-compatible client that routes queries through
    Kibana's ``/api/console/proxy`` endpoint and lists index patterns via
    ``/api/saved_objects/_find``.
    """

    def __init__(
        self,
        base_url: str,
        kibana_space: str = "",
        username: str = "",
        password: str = "",
        verify_certs: bool = False,
        request_timeout: int = 30,
    ):
        self.base_url = base_url.rstrip("/")
        self.kibana_space = kibana_space.strip().strip("/")
        self._auth = (username, password) if username else None
        self._verify_certs = verify_certs
        self._timeout = float(request_timeout or 30)
        self._http: httpx.AsyncClient | None = None
        self._use_internal_search: bool = False

        self.cat = _KibanaProxyCatAPI(self)
        self.cluster = _KibanaProxyClusterAPI(self)
        self.indices = _KibanaProxyIndicesAPI(self)

    @property
    def _space_prefix(self) -> str:
        if self.kibana_space and self.kibana_space.lower() != "default":
            return f"/s/{self.kibana_space}"
        return ""

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                verify=self._verify_certs,
                timeout=self._timeout,
                trust_env=False,
                auth=self._auth,
                headers={
                    "kbn-xsrf": "true",
                    "Content-Type": "application/json",
                },
            )
        return self._http

    async def _proxy_request(
        self,
        es_path: str,
        method: str = "POST",
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        encoded_path = quote(es_path.lstrip("/"), safe="/,*-?=&")
        url = (
            f"{self.base_url}{self._space_prefix}"
            f"/api/console/proxy?path={encoded_path}&method={method.upper()}"
        )
        client = self._get_http()
        resp = await client.post(
            url,
            json=payload if payload is not None else {},
            timeout=timeout if timeout is not None else self._timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Kibana proxy HTTP {resp.status_code} for {es_path}: {resp.text[:300]}"
            )
        data = resp.json()
        if isinstance(data, dict) and "error" in data and "hits" not in data:
            raise RuntimeError(
                f"Elasticsearch error via Kibana proxy for {es_path}: {str(data['error'])[:300]}"
            )
        return data

    @staticmethod
    def _is_console_proxy_unavailable(err: Exception) -> bool:
        msg = str(err)
        return (
            "Kibana proxy HTTP 400" in msg
            and "is not available with the current configuration" in msg
        ) or ("Kibana proxy HTTP 403" in msg) or ("Kibana proxy HTTP 404" in msg)

    async def _internal_search(
        self,
        index: str,
        body: dict[str, Any],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Fallback to Kibana Discover's /internal/search/es when DevTools Console is disabled."""
        url = f"{self.base_url}{self._space_prefix}/internal/search/es"
        client = self._get_http()
        resp = await client.post(
            url,
            headers={
                "kbn-xsrf": "kibana",
                "x-elastic-internal-origin": "Kibana",
                "Content-Type": "application/json",
            },
            json={"params": {"index": index, "body": body}},
            timeout=timeout if timeout is not None else self._timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Kibana internal search HTTP {resp.status_code} for {index}: {resp.text[:300]}"
            )
        data = resp.json()
        raw = data.get("rawResponse") if isinstance(data, dict) and "rawResponse" in data else data
        if isinstance(raw, dict):
            hits = raw.get("hits")
            if isinstance(hits, dict) and isinstance(hits.get("total"), int):
                hits["total"] = {"value": hits["total"], "relation": "eq"}
        return raw

    async def search(
        self,
        index: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        size: int | None = None,
        from_: int | None = None,
        sort: Any = None,
        aggs: dict[str, Any] | None = None,
        source: Any = None,
        _source: Any = None,
        track_total_hits: Any = None,
        ignore_unavailable: bool | None = None,
        request_timeout: float | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = dict(body) if body else {}
        if query is not None:
            payload["query"] = query
        if size is not None:
            payload["size"] = size
        if from_ is not None:
            payload["from"] = from_
        if sort is not None:
            payload["sort"] = sort
        if aggs is not None:
            payload["aggs"] = aggs
        src = _source if _source is not None else source
        if src is not None:
            payload["_source"] = src
        if track_total_hits is not None:
            payload["track_total_hits"] = track_total_hits
        for k, v in extra.items():
            if v is not None and k not in {"allow_no_indices", "expand_wildcards"}:
                payload[k] = v

        if self._use_internal_search:
            return await self._internal_search(index, payload, timeout=request_timeout)

        es_path = f"{index}/_search"
        if ignore_unavailable:
            es_path += "?ignore_unavailable=true"
        try:
            return await self._proxy_request(
                es_path, method="POST", payload=payload, timeout=request_timeout
            )
        except RuntimeError as exc:
            if self._is_console_proxy_unavailable(exc):
                self._use_internal_search = True
                return await self._internal_search(index, payload, timeout=request_timeout)
            raise

    async def count(
        self,
        index: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = dict(body) if body else {}
        if query is not None:
            payload["query"] = query

        async def _count_via_internal() -> dict[str, Any]:
            raw = await self._internal_search(
                index, {**payload, "size": 0, "track_total_hits": True}
            )
            tot = (raw.get("hits") or {}).get("total", 0)
            val = tot.get("value", 0) if isinstance(tot, dict) else int(tot or 0)
            return {"count": int(val)}

        if self._use_internal_search:
            return await _count_via_internal()

        try:
            return await self._proxy_request(f"{index}/_count", method="POST", payload=payload)
        except RuntimeError as exc:
            if self._is_console_proxy_unavailable(exc):
                self._use_internal_search = True
                return await _count_via_internal()
            raise

    async def mget(
        self,
        docs: list[dict[str, Any]] | None = None,
        body: dict[str, Any] | None = None,
        index: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = dict(body) if body else {}
        if docs is not None:
            payload["docs"] = docs

        async def _mget_via_internal() -> dict[str, Any]:
            doc_specs = list(payload.get("docs") or [])
            if not doc_specs and payload.get("ids") and index:
                doc_specs = [{"_index": index, "_id": str(i)} for i in payload["ids"]]
            if not doc_specs:
                return {"docs": []}

            by_index: dict[str, list[str]] = {}
            for spec in doc_specs:
                idx = str(spec.get("_index") or index or "").strip()
                doc_id = str(spec.get("_id") or "").strip()
                if idx and doc_id:
                    by_index.setdefault(idx, []).append(doc_id)

            found_map: dict[tuple[str, str], dict[str, Any]] = {}
            for idx, ids in by_index.items():
                unique_ids = list(dict.fromkeys(ids))
                raw = await self._internal_search(
                    idx,
                    {
                        "size": len(unique_ids),
                        "query": {"ids": {"values": unique_ids}},
                    },
                )
                for hit in (raw.get("hits") or {}).get("hits") or []:
                    h_idx = str(hit.get("_index") or idx)
                    h_id = str(hit.get("_id") or "")
                    entry = {
                        "_index": h_idx,
                        "_id": h_id,
                        "found": True,
                        "_source": hit.get("_source") or {},
                    }
                    found_map[(idx, h_id)] = entry
                    found_map[(h_idx, h_id)] = entry

            results: list[dict[str, Any]] = []
            for spec in doc_specs:
                idx = str(spec.get("_index") or index or "").strip()
                doc_id = str(spec.get("_id") or "").strip()
                hit_doc = found_map.get((idx, doc_id))
                if hit_doc is not None:
                    results.append(hit_doc)
                else:
                    results.append({"_index": idx, "_id": doc_id, "found": False})
            return {"docs": results}

        if self._use_internal_search:
            return await _mget_via_internal()

        es_path = f"{index}/_mget" if index else "_mget"
        try:
            return await self._proxy_request(es_path, method="POST", payload=payload)
        except RuntimeError as exc:
            if self._is_console_proxy_unavailable(exc):
                self._use_internal_search = True
                return await _mget_via_internal()
            raise

    async def probe_saved_objects(self) -> int:
        url = (
            f"{self.base_url}{self._space_prefix}"
            "/api/saved_objects/_find?type=index-pattern&per_page=1"
        )
        client = self._get_http()
        resp = await client.get(url)
        if resp.status_code < 400:
            return int(resp.json().get("total", 0))
        dv_resp = await client.get(f"{self.base_url}{self._space_prefix}/api/data_views")
        if dv_resp.status_code < 400:
            return len(dv_resp.json().get("data_view", []))
        raise RuntimeError(
            f"Kibana saved_objects HTTP {resp.status_code}: {resp.text[:300]}"
        )

    async def list_index_patterns(self, per_page: int = 500) -> list[str]:
        """Fetch all Kibana index-pattern / data-view titles in this space."""
        client = self._get_http()
        page = 1
        titles: list[str] = []
        while True:
            url = (
                f"{self.base_url}{self._space_prefix}"
                f"/api/saved_objects/_find?type=index-pattern&per_page={per_page}&page={page}"
            )
            resp = await client.get(url)
            if resp.status_code >= 400:
                if page == 1:
                    dv_resp = await client.get(
                        f"{self.base_url}{self._space_prefix}/api/data_views"
                    )
                    if dv_resp.status_code < 400:
                        return [
                            v.get("title", "")
                            for v in dv_resp.json().get("data_view", [])
                            if v.get("title")
                        ]
                raise RuntimeError(
                    f"Kibana saved_objects HTTP {resp.status_code}: {resp.text[:300]}"
                )
            data = resp.json()
            objs = data.get("saved_objects", [])
            for obj in objs:
                title = (obj.get("attributes") or {}).get("title", "")
                if title:
                    titles.append(title)
            total = int(data.get("total", len(titles)))
            if not objs or len(titles) >= total:
                break
            page += 1
        return titles

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None


async def batch_probe_error_counts(
    client: AsyncElasticsearch | KibanaProxyClient,
    probes: list[tuple[str, dict[str, Any]]],
    *,
    max_concurrency: int = 8,
) -> list[int]:
    """
    Execute lightweight ``size=0`` error-count probes for multiple indices.

    - Direct ``AsyncElasticsearch``: packs all probes into a single ``_msearch``
      HTTP request (eliminates per-service round-trip latency).
    - ``KibanaProxyClient``: runs bounded parallel ``size=0`` probes over the
      shared HTTP keep-alive pool.

    Returns a list of hit counts aligned 1:1 with ``probes`` (0 on error/missing index).
    """
    if not probes:
        return []

    if isinstance(client, KibanaProxyClient):
        import asyncio

        sem = asyncio.Semaphore(max_concurrency)

        async def _probe_one(index_pattern: str, query_body: dict[str, Any]) -> int:
            async with sem:
                try:
                    res = await client.search(
                        index=index_pattern,
                        body=query_body,
                        ignore_unavailable=True,
                    )
                    total = res.get("hits", {}).get("total", 0)
                    return int(total.get("value", 0) if isinstance(total, dict) else total)
                except Exception as e:
                    logger.debug("fast_probe_kibana_error", index=index_pattern, error=str(e))
                    return 0

        return list(await asyncio.gather(*(_probe_one(idx, body) for idx, body in probes)))

    # Direct ES: single _msearch round trip
    searches: list[dict[str, Any]] = []
    for index_pattern, query_body in probes:
        searches.append({"index": index_pattern, "ignore_unavailable": True})
        searches.append(query_body)

    try:
        resp = await client.msearch(searches=searches)
        responses = resp.get("responses", [])
        counts: list[int] = []
        for item in responses:
            if not isinstance(item, dict) or "error" in item:
                counts.append(0)
                continue
            total = item.get("hits", {}).get("total", 0)
            counts.append(int(total.get("value", 0) if isinstance(total, dict) else total))
        while len(counts) < len(probes):
            counts.append(0)
        return counts[: len(probes)]
    except Exception as e:
        logger.warning("fast_probe_msearch_failed", count=len(probes), error=str(e))
        return [0] * len(probes)


# ── Client Creation Helpers ──────────────────────────────

def _create_es_client() -> AsyncElasticsearch:
    settings = get_settings()

    kwargs: dict[str, Any] = {
        "hosts": settings.es_hosts_list,
        "verify_certs": settings.es_verify_certs,
        "request_timeout": settings.es_request_timeout,
    }

    if settings.es_username and settings.es_password:
        kwargs["basic_auth"] = (settings.es_username, settings.es_password)

    return AsyncElasticsearch(**kwargs)


def create_client_from_config(cfg: DataSourceConfig) -> AsyncElasticsearch | KibanaProxyClient:
    """Instantiate a direct ES or Kibana Proxy client from a DataSourceConfig."""
    if cfg.source_type == "kibana_proxy":
        hosts = cfg.hosts_list
        if not hosts:
            raise ValueError(f"DataSource '{cfg.name}' has no host URL configured")
        return KibanaProxyClient(
            base_url=hosts[0],
            kibana_space=cfg.kibana_space,
            username=cfg.username,
            password=cfg.password,
            verify_certs=cfg.verify_certs,
            request_timeout=cfg.request_timeout,
        )

    kwargs: dict[str, Any] = {
        "hosts": cfg.hosts_list,
        "verify_certs": cfg.verify_certs,
        "request_timeout": cfg.request_timeout,
    }
    if cfg.username and cfg.password:
        kwargs["basic_auth"] = (cfg.username, cfg.password)
    return AsyncElasticsearch(**kwargs)


# ── Default Client Accessors (backward compatible) ───────

def get_es_client() -> AsyncElasticsearch:
    """Create or return the cached default Elasticsearch async client."""
    global _celery_es_client
    if is_celery:
        if _celery_es_client is None:
            _celery_es_client = _create_es_client()
        return _celery_es_client
    return _get_cached_es_client()


@lru_cache
def _get_cached_es_client() -> AsyncElasticsearch:
    return _create_es_client()


# ── Multi-Datasource Client Resolution ───────────────────

async def _load_datasource_config(data_source_id: str) -> DataSourceConfig | None:
    """Load and decrypt a LogDataSource record from the database."""
    from logmind.core.database import get_db_context
    from logmind.domain.tenant.models import LogDataSource
    from logmind.shared.encryption import decrypt_value

    async with get_db_context() as session:
        ds = await session.get(LogDataSource, data_source_id)
        if not ds or not ds.is_active:
            return None
        password = ""
        if ds.encrypted_password:
            try:
                password = decrypt_value(ds.encrypted_password)
            except ValueError:
                logger.warning("datasource_password_decrypt_failed", data_source_id=data_source_id)
                password = ""
        return DataSourceConfig(
            id=ds.id,
            name=ds.name,
            source_type=ds.source_type or "es_direct",
            hosts=ds.hosts,
            kibana_space=ds.kibana_space or "",
            username=ds.username or "",
            password=password,
            verify_certs=bool(ds.verify_certs),
            request_timeout=int(ds.request_timeout or 30),
        )


async def get_log_client(
    data_source_id: str | None = None,
) -> AsyncElasticsearch | KibanaProxyClient:
    """
    Resolve an async log client for the given ``data_source_id``.
    Falls back to the global default ES client when ``data_source_id`` is None/empty.
    """
    if not data_source_id:
        return get_es_client()

    cache = _celery_ds_clients if is_celery else _cached_ds_clients
    existing = cache.get(data_source_id)
    if existing is not None:
        return existing

    cfg = await _load_datasource_config(data_source_id)
    if cfg is None:
        logger.warning(
            "datasource_not_found_fallback_default",
            data_source_id=data_source_id,
        )
        return get_es_client()

    client = create_client_from_config(cfg)
    cache[data_source_id] = client
    return client


async def invalidate_datasource_cache(data_source_id: str | None = None) -> None:
    """Close and evict cached datasource client(s) after config updates."""
    for cache in (_cached_ds_clients, _celery_ds_clients):
        if data_source_id is None:
            clients = list(cache.values())
            cache.clear()
        else:
            c = cache.pop(data_source_id, None)
            clients = [c] if c is not None else []
        for client in clients:
            try:
                await client.close()
            except Exception:
                pass


async def test_datasource_connection(cfg: DataSourceConfig) -> dict[str, Any]:
    """Test connectivity to a direct ES or Kibana Proxy data source."""
    client = create_client_from_config(cfg)
    try:
        health = await client.cluster.health()
        return {
            "ok": True,
            "source_type": cfg.source_type,
            "status": health.get("status", "green"),
            "cluster_name": health.get("cluster_name", ""),
            "number_of_nodes": health.get("number_of_nodes", 1),
            "index_patterns": health.get("index_patterns"),
        }
    except Exception as e:
        return {
            "ok": False,
            "source_type": cfg.source_type,
            "status": "unavailable",
            "error": str(e),
        }
    finally:
        try:
            await client.close()
        except Exception:
            pass


# ── Lifecycle & Default Health Check ─────────────────────

async def close_celery_es_client() -> None:
    """Close default ES client and all per-datasource clients after Celery task completes."""
    global _celery_es_client
    if _celery_es_client:
        await _celery_es_client.close()
        _celery_es_client = None
    for client in list(_celery_ds_clients.values()):
        try:
            await client.close()
        except Exception:
            pass
    _celery_ds_clients.clear()


async def close_es() -> None:
    """Close default ES client and all cached datasource clients on shutdown."""
    client = get_es_client()
    await client.close()
    await invalidate_datasource_cache(None)


async def check_es_health() -> dict[str, Any]:
    """Check default ES cluster health status."""
    client = get_es_client()
    try:
        health = await client.cluster.health()
        return {
            "status": health["status"],
            "cluster_name": health["cluster_name"],
            "number_of_nodes": health["number_of_nodes"],
        }
    except Exception as e:
        return {"status": "unavailable", "error": str(e)}
