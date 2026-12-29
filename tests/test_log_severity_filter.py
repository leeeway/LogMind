import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_csharp_error_filter_never_uses_mixed_filetype_as_error(monkeypatch):
    from logmind.domain.log import service

    monkeypatch.setattr(
        "logmind.domain.log.error_signals.get_all_error_signals",
        lambda _business_line_id="": _async_value([]),
    )

    predicate = await service.build_severity_filter(
        "error",
        business_line_id="biz-1",
        language="csharp",
    )
    serialized = json.dumps(predicate)

    assert "sys.log.txt" not in serialized
    assert "application.log" not in serialized
    assert "error.log" in serialized
    assert "[ERR]" in serialized
    # Semantic exceptions are handled by the concrete-fault channel; the
    # volume filter must not count INFO lines merely mentioning exceptions.
    assert "Unhandled exception" not in serialized


@pytest.mark.asyncio
async def test_all_csharp_levels_have_message_markers(monkeypatch):
    from logmind.domain.log import service

    monkeypatch.setattr(
        "logmind.domain.log.error_signals.get_all_error_signals",
        lambda _business_line_id="": _async_value([]),
    )

    expectations = {
        "error": "[ERR]",
        "warning": "[WRN]",
        "info": "[INF]",
        "debug": "[DBG]",
    }
    for severity, marker in expectations.items():
        predicate = await service.build_severity_filter(severity, language="csharp")
        assert marker in json.dumps(predicate)


@pytest.mark.asyncio
async def test_log_search_requests_exact_total_hits(monkeypatch):
    from logmind.domain.log.schemas import LogQueryRequest
    from logmind.domain.log.service import LogService

    fake_es = AsyncMock()
    fake_es.search.return_value = {
        "hits": {"total": {"value": 15023}, "hits": []},
        "took": 1,
    }
    monkeypatch.setattr("logmind.core.elasticsearch.get_es_client", lambda: fake_es)

    result = await LogService().search_logs(LogQueryRequest(
        index_pattern="csharp-*",
        time_from=datetime(2026, 6, 28, 10, 0, tzinfo=UTC),
        time_to=datetime(2026, 6, 28, 11, 0, tzinfo=UTC),
        size=10,
    ))

    assert fake_es.search.await_args.kwargs["body"]["track_total_hits"] is True
    assert result.total == 15023


async def _async_value(value):
    return value


def test_event_budget_keeps_latest_complete_evidence():
    from logmind.domain.analysis.stages.log_preprocess import _fit_complete_events

    events = [
        "old-header\nold-stack",
        "middle-" + ("x" * 200),
        "recent-error\nInnerException: database timeout",
    ]

    rendered = _fit_complete_events(events, 100)

    assert "old-header\nold-stack" in rendered
    assert "recent-error\nInnerException: database timeout" in rendered
    assert "middle events omitted" in rendered


def test_gy_log_level_and_query_body_fields_supported():
    from logmind.domain.analysis.stages.log_preprocess import LogPreprocessStage
    from logmind.domain.log.events import metadata
    from logmind.domain.log.service import LogService, build_base_severity_filter

    predicate = build_base_severity_filter("error")
    should = predicate["bool"]["should"]
    assert {"term": {"gy.log_level": "ERROR"}} in should
    assert {"term": {"gy.log_level.keyword": "ERROR"}} in should

    doc = {
        "@timestamp": "2026-12-29T02:38:46.000Z",
        "gy": {"log_level": "ERROR"},
        "class": "com.zaxxer.hikari.pool.HikariPool",
        "query": "HikariPool-1 - Exception during pool initialization.",
        "kubernetes": {"deployment": {"name": "stream-worker-master"}},
    }
    assert LogService._extract_level(doc) == "error"
    assert LogPreprocessStage._extract_level(doc) == "ERROR"
    msg = LogService._extract_message(doc)
    assert msg == "[com.zaxxer.hikari.pool.HikariPool] HikariPool-1 - Exception during pool initialization."
    assert LogPreprocessStage._extract_message(doc) == msg
    assert metadata(doc)["domain"] == "stream-worker-master"


@pytest.mark.asyncio
async def test_concrete_faults_detects_exceptions_in_query_field():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from logmind.domain.anomaly.detector import AnomalyDetector

    hit = {
        "_id": "doc-q1",
        "_index": "stream-worker-master-2026.12.29",
        "_source": {
            "gy": {"log_level": "ERROR"},
            "class": "com.zaxxer.hikari.pool.HikariPool",
            "query": (
                "HikariPool-1 - Exception during pool initialization.\n"
                "java.sql.SQLNonTransientConnectionException: Could not create connection\n"
                "\tat com.mysql.cj.jdbc.exceptions.SQLError.createSQLException(SQLError.java:110)"
            ),
        },
    }
    fake_es = SimpleNamespace(search=AsyncMock(return_value={"hits": {"hits": [hit]}}))
    now = datetime(2026, 12, 29, 3, 0, tzinfo=UTC)
    count, refs = await AnomalyDetector()._concrete_faults(fake_es, "stream-worker-*", now, now)
    assert count == 1
    assert refs[0]["id"] == "doc-q1"
    requested_source = fake_es.search.await_args.kwargs["body"]["_source"]
    assert "query" in requested_source and "class" in requested_source


@pytest.mark.asyncio
async def test_anomaly_detector_applies_extra_filters_to_all_queries(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from logmind.domain.anomaly.detector import AnomalyDetector

    fake_es = SimpleNamespace(
        search=AsyncMock(
            side_effect=[
                {"hits": {"total": {"value": 0}}},
                {"aggregations": {"timeline": {"buckets": []}}},
                {"hits": {"hits": []}},
                {"hits": {"hits": []}},
            ]
        )
    )
    monkeypatch.setattr("logmind.core.elasticsearch.get_log_client", AsyncMock(return_value=fake_es))

    await AnomalyDetector().detect(
        index_pattern="shared-stream-*",
        inspect_concrete_faults=True,
        extra_filters={"kubernetes.namespace.keyword": "prod-ns"},
    )

    assert fake_es.search.await_count == 4
    for call in fake_es.search.await_args_list:
        filters = call.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"kubernetes.namespace.keyword": "prod-ns"}} in filters
