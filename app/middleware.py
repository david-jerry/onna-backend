"""
middleware.py
─────────────
Production middleware stack for Onna LGA.

Registration order matters — FastAPI wraps middleware in reverse, so the
first added is the outermost (runs first on request, last on response).

Order (outermost → innermost):
    1. RequestIDMiddleware      — assigns X-Request-ID, seeds REQUEST_ID_CTX
    2. RequestLoggingMiddleware — logs every request with ID, timing, status
    3. CORSMiddleware
    4. TrustedHostMiddleware
    5. GZipMiddleware
"""

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from app.core.config import settings
from app.core.logging import REQUEST_ID_CTX, CLogger as log


# ─────────────────────────────────────────────────────────────────────────────
# 1. Request ID middleware
# ─────────────────────────────────────────────────────────────────────────────

class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    Reads ``X-Request-ID`` from incoming request headers (or generates a
    UUID4 if absent), stores it in ``REQUEST_ID_CTX`` for the lifetime of
    the request, and echoes the ID back in the response headers.

    Every ``log.*`` call made anywhere in the request lifecycle — routes,
    services, repositories — will automatically include this ID in both
    the console output and the structured JSON sink.

    Example console output
    ----------------------
    2026-03-17 14:22:01 | INFO     | [a3f1c2d4-...] | app.api.orders:create:58 - Order created

    Example JSON sink field
    -----------------------
    {"request_id": "a3f1c2d4-...", "level": "INFO", "message": "Order created", ...}
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = REQUEST_ID_CTX.set(request_id)
        try:
            response: Response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            # Always reset — prevents ID leaking into the next request on the
            # same worker if the contextvar is not properly cleaned up.
            REQUEST_ID_CTX.reset(token)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Request logging middleware
# ─────────────────────────────────────────────────────────────────────────────

class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Logs every HTTP request and response.

    Log fields (also present as structured keys in the JSON sink):
        request_id  — correlation ID set by RequestIDMiddleware
        method      — HTTP verb
        path        — URL path
        status      — HTTP response status code
        duration_ms — wall-clock time for the full request cycle
        client_ip   — remote client address

    Log levels:
        ERROR   — 5xx responses
        WARNING — 4xx responses
        INFO    — 2xx/3xx (only when DEBUG=True; suppressed in prod)

    Sits *inside* RequestIDMiddleware in the stack so REQUEST_ID_CTX is
    always populated before any log call is made here.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        # Root redirect before timing starts — no point timing a redirect
        if request.url.path in ("/", "/api/v1/"):
            dest = (
                f"{settings.API_V1_STR}/docs"
            )
            return RedirectResponse(url=dest, status_code=307)

        start = time.monotonic()
        response: Response = await call_next(request)
        duration_ms = (time.monotonic() - start) * 1000

        client_ip = request.client.host if request.client else "unknown"
        request_id = REQUEST_ID_CTX.get()

        # Structured fields appear in JSON sink; message appears in console
        bound = log.bind(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=round(duration_ms, 2),
            client_ip=client_ip,
        )

        msg = (
            f"{client_ip} {request.method} {request.url.path} "
            f"→ {response.status_code} ({duration_ms:.2f}ms) [{request_id}]"
        )

        if response.status_code >= 500:
            bound.error(msg)
        elif response.status_code >= 400:
            bound.warning(msg)
        elif settings.DEBUG:
            bound.info(msg)

        if settings.DEBUG:
            response.headers["X-Process-Time"] = f"{duration_ms:.2f}ms"

        return response


# ─────────────────────────────────────────────────────────────────────────────
# Stack registration
# ─────────────────────────────────────────────────────────────────────────────

def register_middleware(app: FastAPI) -> None:
    """
    Registers the full middleware stack in wrap order (outermost first).

    Call once from your app factory or lifespan before any routes are hit::

        from app.core.middleware import register_middleware
        register_middleware(app)
    """

    # 1. Request ID — outermost so the ID is available to everything below
    app.add_middleware(RequestIDMiddleware)

    # 2. Request logging — sits just inside ID middleware so REQUEST_ID_CTX
    #    is already populated when we read it
    app.add_middleware(RequestLoggingMiddleware)

    # 3. CORS
    origins = [str(o).rstrip("/") for o in settings.BACKEND_CORS_ORIGINS]
    if not origins and settings.ENVIRONMENT == "development":
        origins = ["*"]  # local dev only; never reaches production

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
        max_age=600,
    )

    # 4. Trusted host — guards against Host header injection
    allowed_hosts = (
        ["*"]
        if settings.ENVIRONMENT == "development"
        else (settings.ALLOWED_HOSTS or ["localhost", "127.0.0.1", "::1"])
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    # 5. GZip — innermost; compresses after all processing is done
    app.add_middleware(GZipMiddleware, minimum_size=500)

    log.info(
        "Middleware stack registered | env={} | cors_origins={}",
        settings.ENVIRONMENT,
        len(origins),
    )
