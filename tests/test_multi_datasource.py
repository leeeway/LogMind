"""Tests for multi-datasource log client (es_direct & kibana_proxy) and wiring."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from logmind.core.elasticsearch import (
    DataSourceConfig,
    KibanaProxyClient,
    create_client_from_config,
    get_log_client,
    invalidate_datasource_cache,
    test_datasource_connection as check_datasource_connection,
)


def _mock_httpx_response(status_code: int = 200, json_data: dict | None = None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


@pytest.mark.asyncio
async def test_kibana_proxy_search_count_mget():
    client = KibanaProxyClient(
        base_url="https://kibana.example.com/",
        kibana_space="team-a",
        username="reader",
        password="secret",
        verify_certs=False,
        request_timeout=15,
    )
    assert client._space_prefix == "/s/team-a"

    mock_http = AsyncMock()
    mock_http.is_closed = False
    mock_http.post.side_effect = [
        _mock_httpx_response(200, {"took": 5, "hits": {"total": {"value": 1}, "hits": [{"_id": "1", "_source": {"message": "boom"}}]}}),
        _mock_httpx_response(200, {"count": 42}),
        _mock_httpx_response(200, {"docs": [{"_index": "app-1", "_id": "1", "found": True, "_source": {"message": "boom"}}]}),
    ]
    client._http = mock_http

    search_res = await client.search(index="app-*", query={"match_all": {}}, size=10, ignore_unavailable=True)
    assert search_res["hits"]["total"]["value"] == 1
    first_url = mock_http.post.call_args_list[0].args[0]
    assert first_url.startswith("https://kibana.example.com/s/team-a/api/console/proxy?path=app-*/_search")
    assert "method=POST" in first_url

    count_res = await client.count(index="app-*", query={"match_all": {}})
    assert count_res["count"] == 42

    mget_res = await client.mget(docs=[{"_index": "app-1", "_id": "1"}])
    assert mget_res["docs"][0]["found"] is True

    await client.close()
    mock_http.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_kibana_proxy_default_space_and_saved_objects():
    client = KibanaProxyClient(base_url="https://kibana.example.com", kibana_space="default")
    assert client._space_prefix == ""

    mock_http = AsyncMock()
    mock_http.is_closed = False
    mock_http.get.side_effect = [
        _mock_httpx_response(
            200,
            {
                "total": 3,
                "saved_objects": [
                    {"attributes": {"title": "app-service-a*"}},
                    {"attributes": {"title": "app-service-b*"}},
                    {"attributes": {"title": "metrics-*"}},
                ],
            },
        ),
        _mock_httpx_response(200, {"total": 3, "saved_objects": []}),
    ]
    client._http = mock_http

    indices = await client.cat.indices(index="app-*")
    assert [i["index"] for i in indices] == ["app-service-a*", "app-service-b*"]

    health = await client.cluster.health()
    assert health["status"] == "green"
    assert health["index_patterns"] == 3


@pytest.mark.asyncio
async def test_kibana_proxy_raises_on_http_error():
    client = KibanaProxyClient(base_url="https://kibana.example.com", kibana_space="ops")
    mock_http = AsyncMock()
    mock_http.is_closed = False
    mock_http.post.return_value = _mock_httpx_response(403, text="Forbidden")
    client._http = mock_http

    with pytest.raises(RuntimeError, match="HTTP 403"):
        await client.search(index="app-*", size=1)


@pytest.mark.asyncio
async def test_create_client_and_cache_lifecycle():
    cfg = DataSourceConfig(
        id="ds-kibana-1",
        name="Kibana Space A",
        source_type="kibana_proxy",
        hosts="https://kibana.example.com",
        kibana_space="team-a",
        username="u",
        password="p",
    )
    proxy_client = create_client_from_config(cfg)
    assert isinstance(proxy_client, KibanaProxyClient)

    await invalidate_datasource_cache(None)
    with patch("logmind.core.elasticsearch._load_datasource_config", new=AsyncMock(return_value=cfg)):
        c1 = await get_log_client("ds-kibana-1")
        c2 = await get_log_client("ds-kibana-1")
        assert c1 is c2
        assert isinstance(c1, KibanaProxyClient)

    await invalidate_datasource_cache("ds-kibana-1")


@pytest.mark.asyncio
async def test_test_datasource_connection_handles_success_and_failure():
    cfg = DataSourceConfig(
        id="ds-test",
        name="Test Kibana",
        source_type="kibana_proxy",
        hosts="https://kibana.example.com",
        kibana_space="team-a",
    )
    fake_client = MagicMock()
    fake_client.cluster.health = AsyncMock(
        return_value={"status": "green", "cluster_name": "kibana-proxy:team-a", "number_of_nodes": 1, "index_patterns": 12}
    )
    fake_client.close = AsyncMock()

    with patch("logmind.core.elasticsearch.create_client_from_config", return_value=fake_client):
        res = await check_datasource_connection(cfg)
        assert res["ok"] is True
        assert res["index_patterns"] == 12
        fake_client.close.assert_awaited_once()

    fake_fail = MagicMock()
    fake_fail.cluster.health = AsyncMock(side_effect=RuntimeError("connection refused"))
    fake_fail.close = AsyncMock()
    with patch("logmind.core.elasticsearch.create_client_from_config", return_value=fake_fail):
        res_fail = await check_datasource_connection(cfg)
        assert res_fail["ok"] is False
        assert "connection refused" in res_fail["error"]
        fake_fail.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_log_service_forwards_data_source_id():
    from logmind.domain.log.schemas import LogQueryRequest
    from logmind.domain.log.service import LogService

    svc = LogService()
    fake_es = MagicMock()
    fake_es.search = AsyncMock(return_value={"took": 2, "hits": {"total": {"value": 0}, "hits": []}})

    with patch("logmind.core.elasticsearch.get_log_client", new=AsyncMock(return_value=fake_es)) as mock_get:
        req = LogQueryRequest(
            index_pattern="app-*",
            time_from=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
            time_to=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc),
            data_source_id="ds-custom-1",
        )
        res = await svc.search_logs(req)
        assert res.total == 0
        mock_get.assert_awaited_once_with("ds-custom-1")


@pytest.mark.asyncio
async def test_kibana_proxy_mget_falls_back_to_internal_search():
    from logmind.core.elasticsearch import KibanaProxyClient

    client = KibanaProxyClient(base_url="https://kibana.example.com")
    client._proxy_request = AsyncMock(
        side_effect=RuntimeError(
            'Kibana proxy HTTP 400 for _mget: {"statusCode":400,"message":"uri [/api/console/proxy] with method [post] exists but is not available with the current configuration"}'
        )
    )
    client._internal_search = AsyncMock(
        return_value={
            "hits": {
                "hits": [
                    {"_index": "app-2026.12.29", "_id": "doc-1", "_source": {"query": "boom"}},
                ]
            }
        }
    )

    resp = await client.mget(
        docs=[
            {"_index": "app-2026.12.29", "_id": "doc-1"},
            {"_index": "app-2026.12.29", "_id": "doc-missing"},
        ]
    )
    assert client._use_internal_search is True
    assert len(resp["docs"]) == 2
    assert resp["docs"][0]["found"] is True
    assert resp["docs"][0]["_source"]["query"] == "boom"
    assert resp["docs"][1]["found"] is False
