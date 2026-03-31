import os
import sys
import asyncio
from contextlib import asynccontextmanager

import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

# Task Engine Imports

from arq import create_pool
from arq.connections import RedisSettings


# ORM & Core Imports
from app.core.config import settings
from app.core.logging import CLogger
from app.core.exceptions import global_exception_handler
from app.middleware import register_middleware
from app.db.base import init_db, close_db

# Router Imports
from app.api.v1.auth.endpoints import router as auth_router
from app.api.v1.profile.endpoints import router as profile_router
from app.api.v1.users.endpoints import router as users_router
# from app.api.v1.categories.endpoints import router as categories_router
# from app.api.v1.tags.endpoints import router as tags_router
# from app.api.v1.news.endpoints import router as blog_router
# from app.api.v1.legislatives.endpoints import router as legislatives_router
# from app.api.v1.marketplace.compliance.endpoints import router as compliance_router
# from app.api.v1.marketplace.products.endpoints import router as products_router
# from app.api.v1.marketplace.vendors.endpoints import router as vendors_router
# from app.api.v1.marketplace.cart.endpoints import router as orders_router
# from app.api.v1.villages.endpoints import router as village_router

# Monitoring
from prometheus_fastapi_instrumentator import Instrumentator

# --- Sentry Initialization (Production Only) ---


@asynccontextmanager
async def lifespan(app: FastAPI):
    CLogger.info(f"🚀 {settings.PROJECT_NAME} starting up on {settings.ENVIRONMENT} mode...")

    # 1. Redis Pool Setup
    # We initialize it here so the get_redis dependency can pull from app.state.redis
    redis_instance = redis.from_url(str(settings.REDIS_URL), decode_responses=False)
    app.state.redis = redis_instance

    # 2. Task Scheduler Initialization

    # Arq needs a persistent pool stored in state for the dependency to access
    from arq import create_pool
    from arq.connections import RedisSettings
    app.state.arq_pool = await create_pool(RedisSettings.from_dsn(str(settings.REDIS_URL)))
    CLogger.info("✅ Arq Pool Initialized and stored in app.state")



    # 3. Database Initialization
    try:
        await init_db()
        CLogger.info("🗄️ Database connections established")
    except Exception as e:
        CLogger.critical(f"🛑 Application failed to start: Database unreachable. Error: {e}")
        sys.exit(1)

    yield

    # --- Shutdown Logic ---

    # Close Task Scheduler

    if hasattr(app.state, "arq_pool"):
        await app.state.arq_pool.close()
        CLogger.info("🔌 Arq Pool closed")


    # Close Redis
    await app.state.redis.close()
    CLogger.info("🔌 Redis connection closed")

    # Close Database Connections
    await close_db()
    CLogger.info("🔌 Database connections closed")

    CLogger.info("👋 Application shutting down complete")

# --- API Documentation Intro ---
description = """
# Onna LGA API Documentation

This API provides secure endpoints for user registration, authentication, and management. It supports password-based login, passkey (WebAuthn), magic links, and Google SSO. All operations prioritize security with features like rate limiting, token expiration, and anti-enumeration.

## Response Structure
Every endpoint returns a standardized APIResponse object to ensure consistency:

success: Boolean indicating if the operation succeeded.
message: Human-readable string describing the result (always present).
data: Payload data or null if no data is returned.

Access tokens issued by authentication endpoints (e.g., /login, /refresh-token) expire after 30 minutes (configurable via settings).
Endpoints Overview

### 1. POST /register
*Description*: Registers a new user and sends a verification email.
*Requires Authentication*: No
*Rate Limited*: Yes
*Common Errors*: 400 (Email already registered), 500 (Internal error).
### 2. POST /login
*Description*: Authenticates with email and password, returns JWT if verified.
*Requires Authentication*: No
*Common Errors*: 401 (Incorrect credentials), 403 (Email not verified), 500 (Internal error).
### 3. POST /verify-email
*Description*: Verifies email using the token from the verification link.
*Requires Authentication*: No
*Common Errors*: 400 (Invalid/expired token).
### 4. GET /google
*Description*: Provides Google OAuth authorization URL.
*Requires Authentication*: No
### 5. GET /google/callback?code=...
*Description*: Handles Google OAuth callback and logs in/creates user.
*Requires Authentication*: No
*Common Errors*: 401 (Authentication failed), 500 (Internal error).
### 6. POST /login/passkey-initializing
*Description*: Generates WebAuthn options for passkey login.
*Requires Authentication*: No
*Common Errors*: 404 (No passkeys registered), 500 (Internal error).
### 7. POST /login/passkey-verify
*Description*: Verifies passkey assertion and issues JWT.
*Requires Authentication*: No
*Common Errors*: 400 (Invalid assertion), 404 (User not found), 500 (Internal error).
### 8. POST /forget-password
*Description*: Initiates password reset if email exists (anti-enumeration).
*Requires Authentication*: No
*Common Errors*: 500 (Internal error).
### 9. POST /reset-password
*Description*: Resets password using a valid token.
*Requires Authentication*: No
*Common Errors*: 400 (Invalid/expired token), 404 (User not found), 500 (Internal error).
### 10. POST /refresh-token
*Description*: Issues a new access token for authenticated users.
*Requires Authentication*: Yes
*Common Errors*: 401 (Unauthorized).
### 11. POST /check-email-exists
*Description*: Checks if an email is registered and verified.
*Requires Authentication*: No
*Common Errors*: 500 (Internal error).

## Security & Behavior Highlights

Email verification required for password login.
Tokens stored in Redis with 24-hour TTL.
Emails sent asynchronously via queue.
Row-level locking prevents race conditions.
Google SSO auto-creates/links accounts.

## Recommended Client Flows

*Password*: Check email → Login → Verify (if 403) → Login.
*Passkey*: Check email → Initialize → Verify.
*Google*: Get URL → Redirect → Callback → Store token.
"""

# --- FastAPI Instance Configuration ---
app = FastAPI(
    title=settings.PROJECT_NAME,
    description=description,
    version="1.0.0",
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    # Conditionally enable Swagger/Redoc based on cookiecutter choice
    docs_url=None,
    redoc_url=f"{settings.API_V1_STR}/redoc",
    lifespan=lifespan,
    swagger_ui_parameters={"persistAuthorization": True, "docExpansion": "list"},
)


# ──── Scalar API Reference Integration ─────────────────────────────────────────────────────
from scalar_fastapi import get_scalar_api_reference

@app.get(f"{settings.API_V1_STR}/docs", include_in_schema=False)
async def scalar_html():
    return get_scalar_api_reference(
        openapi_url=app.openapi_url,
        title=f"{app.title} - API Reference",
        # Customizing based on your provided configuration options
        dark_mode=True,
        # search_hot_key="K",
        # Ensure authentication persists across refreshes
        persist_auth=True,
    )


# Exception Handlers (Standardized)
app.add_exception_handler(StarletteHTTPException, global_exception_handler)
app.add_exception_handler(RequestValidationError, global_exception_handler)
app.add_exception_handler(Exception, global_exception_handler)

# Custom Middleware (CORS, GZip, Logging, Trusted Hosts)
register_middleware(app)
# Metrics Middleware (Prometheus) - only in development to avoid overhead in production

if settings.ENVIRONMENT == "development":
    Instrumentator().instrument(app).expose(app)
    CLogger.info("📊 Prometheus Metrics exposed at /metrics")

# --- Routes & Static Files ---

app.include_router(auth_router, prefix=f"{settings.API_V1_STR}/auth", tags=["AUTHENTICATION MANAGEMENT"])
app.include_router(profile_router, prefix=f"{settings.API_V1_STR}/profile", tags=["PROFILE MANAGEMENT"])
app.include_router(users_router, prefix=f"{settings.API_V1_STR}/users", tags=["USER MANAGEMENT"])
# app.include_router(legislatives_router, prefix=f"{settings.API_V1_STR}/legislatives", tags=["LEGISLATIVE MANAGEMENT"])
# app.include_router(categories_router, prefix=f"{settings.API_V1_STR}/categories", tags=["CATEGORY MANAGEMENT"])
# app.include_router(tags_router, prefix=f"{settings.API_V1_STR}/tags", tags=["TAGS MANAGEMENT"])
# app.include_router(blog_router, prefix=f"{settings.API_V1_STR}/news", tags=["NEWS & BLOG"])
# app.include_router(vendors_router, prefix=f"{settings.API_V1_STR}/vendors", tags=["VENDOR MANAGEMENT"])
# app.include_router(compliance_router, prefix=f"{settings.API_V1_STR}/compliance", tags=["COMPLIANCE & REGULATIONS"])
# app.include_router(products_router, prefix=f"{settings.API_V1_STR}/products", tags=["PRODUCT MANAGEMENT"])
# app.include_router(orders_router, prefix=f"{settings.API_V1_STR}", tags=["CART / ORDERS / WISHLIST / BULK"])
# app.include_router(village_router, prefix=f"{settings.API_V1_STR}/villages", tags=["VILLAGE MANAGEMENT"])

# Temporary File Storage Mount
TEMP_DIR = "temp_uploads"
os.makedirs(TEMP_DIR, exist_ok=True)
app.mount("/temp", StaticFiles(directory=TEMP_DIR), name="temp")

@app.get("/health", tags=["System"])
async def health_check():
    return {"status": "healthy", "project": settings.PROJECT_NAME, "version": settings.API_V1_STR}

# --- OpenAPI Customization (Bearer Auth) ---

def custom_openapi():
    """
    Customizes the OpenAPI schema to include Global Bearer Auth
    and auto-apply security to protected routes.
    """
    if app.openapi_schema:
        return app.openapi_schema

    from fastapi.openapi.utils import get_openapi

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )

    # Define Security Scheme
    openapi_schema["components"]["securitySchemes"] = {
        "bearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": "Enter your JWT token: Bearer <token>"
        }
    }

    # Dynamic Public Paths List
    # We use settings.API_V1_STR to ensure paths match the current version prefix
    v1 = settings.API_V1_STR
    public_paths = [
        f"{v1}/auth/login",
        f"{v1}/auth/login/passkey-initialize",
        f"{v1}/auth/login/passkey-verify",
        f"{v1}/auth/register",
        f"{v1}/auth/google",
        f"{v1}/auth/google/callback",
        f"{v1}/auth/forgot-password",
        f"{v1}/auth/reset-password",
        f"{v1}/auth/verify-email",
        f"{v1}/auth/resend-verification-email",
        f"{v1}/auth/check-email-exists",
        f"{v1}/auth/login/verify-password-reset-token",
        "/health",
        "/docs",
        "/redoc",
        "/scalar",
        "/openapi.json"
    ]

    # Auto-apply security to all paths NOT in the public list
    for path, methods in openapi_schema.get("paths", {}).items():
        if not any(path.startswith(p) for p in public_paths):
            for method in methods:
                # Add security requirement to the method
                openapi_schema["paths"][path][method]["security"] = [{"bearerAuth": []}]

    app.openapi_schema = openapi_schema
    return app.openapi_schema

# Assign the custom generator to the app
app.openapi = custom_openapi

# --- Execution Entrypoint ---

async def run_server():
    config = uvicorn.Config(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=(settings.ENVIRONMENT == "development"),
        loop="uvloop"
    )
    server = uvicorn.Server(config)
    await server.serve()

if __name__ == "__main__":
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    asyncio.run(run_server())
