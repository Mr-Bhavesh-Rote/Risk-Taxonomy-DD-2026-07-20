"""FastAPI application entrypoint (§6).

Validates required config and fails fast on startup; registers the Langfuse prompt
templates; mounts all routers; configures CORS for the Vite frontend.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import json
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from app.api import auth, models, runs, uploads
from app.ui.viewer import router as ui_router
from app.core.config import REQUIRED_FOR_SERVER, get_settings, validate_required
from app.core.prompts import register_templates
from app.core.ratelimit import RateLimitMiddleware
from app.core.security import decode_token


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    validate_required(settings, REQUIRED_FOR_SERVER)  # fail fast on missing keys
    register_templates()  # idempotent Langfuse prompt registration (no-op if disabled)
    from app.background.share_loop import start_share_loop
    start_share_loop()  # daemon thread — no-op if WEBHOOK_ENABLED=false

    # Postgres queue loop — replaces Redis/RQ worker process
    _queue_stop: asyncio.Event | None = None
    _queue_task: asyncio.Task | None = None
    if settings.queue_enabled:
        from app.background.queue_loop import run_queue_loop
        _queue_stop = asyncio.Event()
        _queue_task = asyncio.create_task(run_queue_loop(_queue_stop), name="queue_loop")

    yield

    if _queue_stop is not None:
        _queue_stop.set()
    if _queue_task is not None:
        try:
            await asyncio.wait_for(_queue_task, timeout=5)
        except Exception:
            pass


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Deep Due-Diligence Research Platform",
        version="1.0.0",
        lifespan=lifespan,
        root_path=settings.app_root_path,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RateLimitMiddleware, max_requests=120, window_seconds=60)

    app.include_router(auth.router)
    app.include_router(runs.router)
    app.include_router(models.router)
    app.include_router(uploads.router)
    app.include_router(ui_router)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    # ALB health-check routes — the load balancer probes these bare paths before
    # the root_path prefix is applied. Must return 200 or ALB marks target unhealthy
    # and returns 502 to clients hitting /dev/v3.0 or /.
    @app.get("/", include_in_schema=False)
    @app.get("/healthz", include_in_schema=False)
    @app.get("/dev/v3.0", include_in_schema=False)
    @app.get("/dev/v3.0/", include_in_schema=False)
    @app.get("/dev", include_in_schema=False)
    @app.get("/dev/", include_in_schema=False)
    async def alb_health() -> dict:
        return {"status": "ok"}

    @app.exception_handler(RuntimeError)
    async def runtime_error_handler(_request, exc: RuntimeError) -> JSONResponse:
        return JSONResponse(status_code=500, content={"error": str(exc)})

    return app


_fastapi_app = create_app()

# ALB health-check wrapper — intercepts bare paths that the ALB probes BEFORE
# the FastAPI root_path prefix is stripped. Without this, FastAPI 307-redirects
# or 404s these paths, causing the ALB to mark the target unhealthy → 502.
_ALB_HEALTH_PATHS = {"/", "/healthz", "/dev", "/dev/", "/dev/v3.0", "/dev/v3.0/"}
_HEALTH_BODY = json.dumps({"status": "ok"}).encode()

_DOCS_PATHS = {"/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"}
_401_BODY = json.dumps({"detail": "Authentication Failed, Please Contact your administrator"}).encode()
_403_BODY = json.dumps({"detail": "Authentication Failed, Please Contact your administrator"}).encode()


class _ALBHealthWrapper:
    """Thin ASGI wrapper: handles ALB health-check paths and gates /docs behind JWT."""

    def __init__(self, inner):
        self._inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._inner(scope, receive, send)
            return

        path = scope.get("path", "")

        if path in _ALB_HEALTH_PATHS:
            await send({"type": "http.response.start", "status": 200,
                        "headers": [[b"content-type", b"application/json"],
                                    [b"content-length", str(len(_HEALTH_BODY)).encode()]]})
            await send({"type": "http.response.body", "body": _HEALTH_BODY})
            return

        if path in _DOCS_PATHS:
            headers = dict(scope.get("headers", []))
            auth_header = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")
            if not auth_header.lower().startswith("bearer "):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [[b"content-type", b"application/json"],
                                        [b"content-length", str(len(_401_BODY)).encode()],
                                        [b"www-authenticate", b"Bearer"]]})
                await send({"type": "http.response.body", "body": _401_BODY})
                return
            token = auth_header.split(" ", 1)[1].strip()
            if not decode_token(token):
                await send({"type": "http.response.start", "status": 403,
                            "headers": [[b"content-type", b"application/json"],
                                        [b"content-length", str(len(_403_BODY)).encode()]]})
                await send({"type": "http.response.body", "body": _403_BODY})
                return

        await self._inner(scope, receive, send)


app = _ALBHealthWrapper(_fastapi_app)
