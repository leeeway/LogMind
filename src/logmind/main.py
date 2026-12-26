"""
LogMind — AI 智能日志分析平台

FastAPI Application Entry Point
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.responses import Response

from logmind.core.config import get_settings
from logmind.core.exceptions import (
    AllProvidersFailedError,
    AuthenticationError,
    AuthorizationError,
    LogMindError,
    NotFoundError,
    PipelineError,
    ProviderError,
    QuotaExceededError,
)
from logmind.core.logging import setup_logging
from logmind.core.middleware import RequestLoggingMiddleware, TenantMiddleware
from logmind.core.rate_limiter import RateLimitMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle."""
    settings = get_settings()

    # Startup
    setup_logging(
        log_level="DEBUG" if settings.debug else "INFO",
        json_format=settings.app_env != "development",
    )

    # Import all models to register them with SQLAlchemy
    import logmind.domain.alert.models  # noqa: F401
    import logmind.domain.analysis.models  # noqa: F401
    import logmind.domain.prompt.models  # noqa: F401

    # Import provider adapters to trigger registration
    import logmind.domain.provider.adapters  # noqa: F401
    import logmind.domain.provider.models  # noqa: F401
    import logmind.domain.rag.models  # noqa: F401
    import logmind.domain.tenant.models  # noqa: F401
    import logmind.domain.http_access.site_config  # noqa: F401

    # Initialize database
    from logmind.core.database import init_db
    from logmind.core.logging import get_logger

    log = get_logger(__name__)
    try:
        await init_db()
    except Exception as e:
        log.error("database_init_failed_at_startup", error=str(e))

    yield

    # Shutdown
    from logmind.core.database import close_db
    from logmind.core.elasticsearch import close_es
    from logmind.core.redis import close_redis
    from logmind.domain.provider.manager import ProviderManager

    await ProviderManager.clear_cache()
    await close_es()
    await close_redis()
    await close_db()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    app = FastAPI(
        title="LogMind — AI 智能日志分析平台",
        description=(
            "Enterprise-grade AI-powered log analysis platform. "
            "Supports multiple AI providers, RAG knowledge base, "
            "multi-tenant isolation, and configurable prompt templates."
        ),
        version="2.1.0",
        docs_url="/docs" if settings.debug else None,
        redoc_url="/redoc" if settings.debug else None,
        lifespan=lifespan,
    )

    # ── Middleware ────────────────────────────────────────
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if settings.debug else ["https://logmind.internal"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(TenantMiddleware)

    # ── Exception Handlers ───────────────────────────────
    @app.exception_handler(NotFoundError)
    async def not_found_handler(request: Request, exc: NotFoundError):
        return JSONResponse(status_code=404, content={"error": exc.message, "detail": exc.detail})

    @app.exception_handler(AuthenticationError)
    async def auth_handler(request: Request, exc: AuthenticationError):
        return JSONResponse(status_code=401, content={"error": exc.message})

    @app.exception_handler(AuthorizationError)
    async def authz_handler(request: Request, exc: AuthorizationError):
        return JSONResponse(status_code=403, content={"error": exc.message})

    @app.exception_handler(ProviderError)
    async def provider_handler(request: Request, exc: ProviderError):
        return JSONResponse(status_code=502, content={"error": exc.message, "detail": exc.detail})

    @app.exception_handler(AllProvidersFailedError)
    async def all_providers_handler(request: Request, exc: AllProvidersFailedError):
        return JSONResponse(status_code=503, content={"error": exc.message})

    @app.exception_handler(PipelineError)
    async def pipeline_handler(request: Request, exc: PipelineError):
        return JSONResponse(status_code=500, content={"error": exc.message, "detail": exc.detail})

    @app.exception_handler(QuotaExceededError)
    async def quota_handler(request: Request, exc: QuotaExceededError):
        return JSONResponse(status_code=429, content={"error": exc.message})

    @app.exception_handler(LogMindError)
    async def logmind_handler(request: Request, exc: LogMindError):
        return JSONResponse(status_code=400, content={"error": exc.message, "detail": exc.detail})

    # ── Routes ───────────────────────────────────────────
    _register_routes(app)

    return app


def _register_routes(app: FastAPI):
    """Register all domain routers under /api/v1 prefix."""
    from fastapi import APIRouter

    from logmind.core.health import get_system_health

    api_router = APIRouter(prefix="/api/v1")

    # Deep health check (readiness probe — checks all components)
    @api_router.get("/health", tags=["System"])
    async def health_check():
        health = await get_system_health()
        status_code = 200 if health.status != "down" else 503
        from fastapi.responses import JSONResponse
        return JSONResponse(content=health.to_dict(), status_code=status_code)

    # Lightweight liveness probe (no dependency checks)
    @api_router.get("/health/live", tags=["System"])
    async def liveness_check():
        return {"status": "ok", "version": "2.1.0"}

    # Prometheus metrics endpoint
    @api_router.get("/metrics", tags=["System"], include_in_schema=False)
    async def prometheus_metrics():
        from logmind.core.metrics import get_metrics_response
        return Response(content=get_metrics_response(), media_type="text/plain")

    # Domain routers
    from logmind.domain.alert.context_router import router as alert_context_router
    from logmind.domain.alert.router import router as alert_router
    from logmind.domain.analysis.known_issues_router import router as known_issues_router
    from logmind.domain.analysis.report_router import router as report_router
    from logmind.domain.analysis.rootcause_router import router as rootcause_router
    from logmind.domain.analysis.router import router as analysis_router
    from logmind.domain.analysis.timeline_router import router as timeline_router
    from logmind.domain.chat.router import router as chat_router
    from logmind.domain.dashboard.heatmap_router import router as heatmap_router
    from logmind.domain.dashboard.patrol_router import router as patrol_router
    from logmind.domain.dashboard.pivot_router import router as pivot_router
    from logmind.domain.dashboard.report_generator import router as weekly_report_router
    from logmind.domain.dashboard.router import router as dashboard_router
    from logmind.domain.dashboard.sla_router import router as sla_router
    from logmind.domain.dashboard.topology_router import router as topology_router
    from logmind.domain.http_access.router import router as http_access_router
    from logmind.domain.http_access.repo_router import router as http_access_repo_router
    from logmind.domain.log.nl_query_router import router as nl_query_router
    from logmind.domain.log.replay_router import router as replay_router
    from logmind.domain.log.router import router as log_router
    from logmind.domain.prompt.router import router as prompt_router
    from logmind.domain.provider.router import router as provider_router
    from logmind.domain.rag.router import router as rag_router
    from logmind.domain.tenant.audit_router import router as audit_router
    from logmind.domain.tenant.datasource_router import router as datasource_router
    from logmind.domain.tenant.router import auth_router, biz_router
    from logmind.domain.tenant.router import router as tenant_router

    api_router.include_router(auth_router)
    api_router.include_router(tenant_router)
    api_router.include_router(datasource_router)
    api_router.include_router(biz_router)
    api_router.include_router(provider_router)
    api_router.include_router(prompt_router)
    api_router.include_router(log_router)
    api_router.include_router(nl_query_router)
    api_router.include_router(analysis_router)
    api_router.include_router(known_issues_router)
    api_router.include_router(report_router)
    api_router.include_router(alert_router)
    api_router.include_router(http_access_router)
    api_router.include_router(http_access_repo_router)
    api_router.include_router(dashboard_router)
    api_router.include_router(sla_router)
    api_router.include_router(rag_router)
    api_router.include_router(audit_router)
    api_router.include_router(chat_router)
    api_router.include_router(topology_router)
    api_router.include_router(timeline_router)
    api_router.include_router(heatmap_router)
    api_router.include_router(replay_router)
    api_router.include_router(alert_context_router)
    api_router.include_router(rootcause_router)
    api_router.include_router(weekly_report_router)
    api_router.include_router(pivot_router)
    api_router.include_router(patrol_router)

    from logmind.domain.incident.router import router as incident_router
    api_router.include_router(incident_router)

    from logmind.domain.dashboard.builder_router import router as builder_router
    api_router.include_router(builder_router)

    from logmind.domain.alert.runbook_templates import router as runbook_tpl_router
    api_router.include_router(runbook_tpl_router)

    from logmind.domain.dashboard.standup_router import router as standup_router
    api_router.include_router(standup_router)

    from logmind.domain.analysis.change_router import router as change_router
    api_router.include_router(change_router)

    from logmind.domain.oncall.router import router as oncall_router
    api_router.include_router(oncall_router)

    from logmind.domain.analysis.error_dna_router import router as error_dna_router
    api_router.include_router(error_dna_router)

    from logmind.domain.dashboard.fatigue_router import router as fatigue_router
    api_router.include_router(fatigue_router)

    from logmind.domain.dashboard.correlation_router import router as correlation_router
    api_router.include_router(correlation_router)

    from logmind.domain.dashboard.mttr_router import router as mttr_router
    api_router.include_router(mttr_router)

    from logmind.domain.dashboard.health_score_router import router as health_score_router
    api_router.include_router(health_score_router)

    from logmind.domain.dashboard.cost_router import router as cost_router
    api_router.include_router(cost_router)

    from logmind.domain.analysis.playbook_router import router as playbook_router
    api_router.include_router(playbook_router)

    from logmind.domain.dashboard.efficiency_router import router as efficiency_router
    api_router.include_router(efficiency_router)

    app.include_router(api_router)

    # ── WebSocket Endpoints ──────────────────────────────
    from logmind.core.websocket import websocket_endpoint
    app.add_api_websocket_route("/ws/events", websocket_endpoint)

    from logmind.domain.log.live_tail import live_tail_endpoint
    app.add_api_websocket_route("/ws/logs/live", live_tail_endpoint)

    # ── Frontend Static Files (SPA) ──────────────────────
    # Only serve frontend in production (Docker).
    # In local dev, Vite dev server handles the frontend on :3000.
    import os
    from pathlib import Path

    serve_frontend = os.environ.get("LOGMIND_SERVE_FRONTEND", "").lower() in ("1", "true", "yes")
    frontend_dist = Path(__file__).parent.parent.parent / "frontend" / "dist"

    if serve_frontend and frontend_dist.is_dir():
        from fastapi.staticfiles import StaticFiles
        from starlette.responses import FileResponse

        print(f"[logmind] SPA enabled, serving from: {frontend_dist}")

        # Mount static assets (JS/CSS/images) directly
        assets_dir = frontend_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="static-assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            """Serve frontend SPA with fallback to index.html."""
            # Never intercept API or docs paths
            if full_path.startswith(("api/", "docs", "redoc", "openapi.json")):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    status_code=404,
                    content={"detail": f"Not found: /{full_path}"},
                )
            file_path = frontend_dist / full_path
            if file_path.is_file():
                return FileResponse(file_path)
            return FileResponse(frontend_dist / "index.html")


# Create the application instance
app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("logmind.main:app", host="127.0.0.1", port=8000, reload=True)
