"""
Tenant Domain — Log Data Source API Router

Manages multiple Elasticsearch / Kibana Proxy log data sources per tenant.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from logmind.core.dependencies import CurrentUser, DBSession
from logmind.core.elasticsearch import (
    DataSourceConfig,
    KibanaProxyClient,
    get_log_client,
    invalidate_datasource_cache,
    test_datasource_connection,
)
from logmind.domain.tenant.models import BusinessLine, LogDataSource
from logmind.shared.base_schema import BaseSchema, MessageResponse
from logmind.shared.encryption import decrypt_value, encrypt_value

router = APIRouter(prefix="/datasources", tags=["DataSources"])


# ── Schemas ──────────────────────────────────────────────

class LogDataSourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = ""
    source_type: str = Field("es_direct", pattern=r"^(es_direct|kibana_proxy)$")
    hosts: str = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="ES hosts (comma-separated) or Kibana base URL",
    )
    kibana_space: str = Field("", max_length=100)
    username: str = Field("", max_length=200)
    password: str = Field("", max_length=500)
    verify_certs: bool = False
    request_timeout: int = Field(30, ge=5, le=120)
    is_default: bool = False


class LogDataSourceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = None
    source_type: str | None = Field(None, pattern=r"^(es_direct|kibana_proxy)$")
    hosts: str | None = Field(None, min_length=1, max_length=1000)
    kibana_space: str | None = Field(None, max_length=100)
    username: str | None = Field(None, max_length=200)
    password: str | None = Field(None, max_length=500)
    verify_certs: bool | None = None
    request_timeout: int | None = Field(None, ge=5, le=120)
    is_default: bool | None = None
    is_active: bool | None = None


class LogDataSourceTestRequest(BaseModel):
    source_type: str = Field("es_direct", pattern=r"^(es_direct|kibana_proxy)$")
    hosts: str = Field(..., min_length=1, max_length=1000)
    kibana_space: str = Field("", max_length=100)
    username: str = Field("", max_length=200)
    password: str = Field("", max_length=500)
    verify_certs: bool = False
    request_timeout: int = Field(30, ge=5, le=120)


class LogDataSourceResponse(BaseSchema):
    id: str
    tenant_id: str
    name: str
    description: str = ""
    source_type: str = "es_direct"
    hosts: str
    kibana_space: str = ""
    username: str = ""
    has_password: bool = False
    verify_certs: bool = False
    request_timeout: int = 30
    is_default: bool = False
    is_active: bool = True
    created_at: datetime | None = None


def _to_response(ds: LogDataSource) -> LogDataSourceResponse:
    return LogDataSourceResponse(
        id=ds.id,
        tenant_id=ds.tenant_id,
        name=ds.name,
        description=ds.description or "",
        source_type=ds.source_type or "es_direct",
        hosts=ds.hosts,
        kibana_space=ds.kibana_space or "",
        username=ds.username or "",
        has_password=bool(ds.encrypted_password),
        verify_certs=bool(ds.verify_certs),
        request_timeout=int(ds.request_timeout or 30),
        is_default=bool(ds.is_default),
        is_active=bool(ds.is_active),
        created_at=ds.created_at,
    )


# ── Endpoints ────────────────────────────────────────────

@router.get("", response_model=list[LogDataSourceResponse])
async def list_datasources(session: DBSession, user: CurrentUser):
    """List all log data sources configured for the current tenant."""
    stmt = (
        select(LogDataSource)
        .where(LogDataSource.tenant_id == user.tenant_id)
        .order_by(LogDataSource.is_default.desc(), LogDataSource.created_at.desc())
    )
    items = (await session.execute(stmt)).scalars().all()
    return [_to_response(ds) for ds in items]


@router.post("", response_model=LogDataSourceResponse, status_code=201)
async def create_datasource(
    req: LogDataSourceCreate, session: DBSession, user: CurrentUser
):
    """Create a new ES or Kibana Proxy log data source."""
    encrypted_pw = encrypt_value(req.password) if req.password else ""
    ds = LogDataSource(
        tenant_id=user.tenant_id,
        name=req.name.strip(),
        description=req.description,
        source_type=req.source_type,
        hosts=req.hosts.strip(),
        kibana_space=req.kibana_space.strip().strip("/"),
        username=req.username.strip(),
        encrypted_password=encrypted_pw,
        verify_certs=req.verify_certs,
        request_timeout=req.request_timeout,
        is_default=req.is_default,
        is_active=True,
    )
    session.add(ds)
    await session.flush()
    await session.refresh(ds)
    return _to_response(ds)


@router.post("/test")
async def test_unsaved_datasource(req: LogDataSourceTestRequest, user: CurrentUser):
    """Test connectivity for an unsaved data source configuration."""
    cfg = DataSourceConfig(
        id="test",
        name="test",
        source_type=req.source_type,
        hosts=req.hosts.strip(),
        kibana_space=req.kibana_space.strip().strip("/"),
        username=req.username.strip(),
        password=req.password,
        verify_certs=req.verify_certs,
        request_timeout=req.request_timeout,
    )
    return await test_datasource_connection(cfg)


@router.put("/{ds_id}", response_model=LogDataSourceResponse)
async def update_datasource(
    ds_id: str, req: LogDataSourceUpdate, session: DBSession, user: CurrentUser
):
    """Update an existing log data source."""
    ds = await session.get(LogDataSource, ds_id)
    if not ds or ds.tenant_id != user.tenant_id:
        raise HTTPException(status_code=404, detail="Data source not found")

    values = req.model_dump(exclude_none=True)
    if "password" in values:
        raw_pw = values.pop("password")
        if raw_pw:
            ds.encrypted_password = encrypt_value(raw_pw)
    if "hosts" in values:
        values["hosts"] = values["hosts"].strip()
    if "kibana_space" in values:
        values["kibana_space"] = values["kibana_space"].strip().strip("/")
    if "name" in values:
        values["name"] = values["name"].strip()
    if "username" in values:
        values["username"] = values["username"].strip()

    for key, val in values.items():
        setattr(ds, key, val)

    await session.flush()
    await session.refresh(ds)
    await invalidate_datasource_cache(ds_id)
    return _to_response(ds)


@router.delete("/{ds_id}", response_model=MessageResponse)
async def delete_datasource(ds_id: str, session: DBSession, user: CurrentUser):
    """Delete a log data source (blocked if active business lines still reference it)."""
    ds = await session.get(LogDataSource, ds_id)
    if not ds or ds.tenant_id != user.tenant_id:
        raise HTTPException(status_code=404, detail="Data source not found")

    ref_stmt = select(BusinessLine.id).where(
        BusinessLine.tenant_id == user.tenant_id,
        BusinessLine.data_source_id == ds_id,
        BusinessLine.is_active == True,  # noqa: E712
    ).limit(1)
    ref_exists = (await session.execute(ref_stmt)).first()
    if ref_exists:
        raise HTTPException(
            status_code=409,
            detail="Cannot delete data source while active business lines reference it",
        )

    await session.delete(ds)
    await session.flush()
    await invalidate_datasource_cache(ds_id)
    return MessageResponse(message="Deleted successfully")


@router.post("/{ds_id}/test")
async def test_saved_datasource(ds_id: str, session: DBSession, user: CurrentUser):
    """Test connectivity for a saved data source."""
    ds = await session.get(LogDataSource, ds_id)
    if not ds or ds.tenant_id != user.tenant_id:
        raise HTTPException(status_code=404, detail="Data source not found")

    password = ""
    if ds.encrypted_password:
        try:
            password = decrypt_value(ds.encrypted_password)
        except ValueError:
            return {"ok": False, "status": "unavailable", "error": "Failed to decrypt password"}

    cfg = DataSourceConfig(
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
    return await test_datasource_connection(cfg)


@router.get("/{ds_id}/indices")
async def list_datasource_indices(
    ds_id: str,
    session: DBSession,
    user: CurrentUser,
    pattern: str = Query("*", description="Glob filter for index names"),
):
    """List indices or Kibana index patterns available on a data source."""
    ds = await session.get(LogDataSource, ds_id)
    if not ds or ds.tenant_id != user.tenant_id:
        raise HTTPException(status_code=404, detail="Data source not found")

    client = await get_log_client(ds_id)
    try:
        if isinstance(client, KibanaProxyClient):
            raw = await client.cat.indices(index=pattern)
        else:
            raw = await client.cat.indices(
                index=pattern, format="json", h="index,docs.count,store.size,status"
            )
        return {
            "data_source_id": ds_id,
            "source_type": ds.source_type,
            "indices": [
                {
                    "name": item.get("index", ""),
                    "docs_count": int(item.get("docs.count", 0) or 0),
                    "size": item.get("store.size", "0b"),
                    "status": item.get("status", "open"),
                }
                for item in raw
                if item.get("index")
            ],
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to list indices: {e}")
