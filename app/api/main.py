from contextlib import asynccontextmanager
import hmac
import logging
import hashlib
from typing import Optional
import uuid

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text

from app.api.routers import admin, ads, dashboard, games, inventory, live, nss, platform, users, voting
from app.bot.instance import bot
from app.bot.outbound_logger import install_outbound_audit_middleware
from app.config import settings
from app.core.logging_config import configure_logging, request_id_var
from app.core.metrics import TENANT_RATE_LIMIT_REJECTIONS_TOTAL

configure_logging(settings.log_format, level=logging.DEBUG if settings.debug else logging.INFO)
logger = logging.getLogger(__name__)

_enable_api_docs = settings.debug or settings.app_env != "production"


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    try:
        install_outbound_audit_middleware(bot)
        if settings.demo_sandbox_enabled and settings.app_env != "production":
            from app.bot.sandbox_middleware import install_sandbox_middleware

            install_sandbox_middleware(bot)
        if settings.run_migrations:
            from app.db.database import init_models

            await init_models()

        from app.scheduler.main import start_scheduler

        if settings.run_scheduler:
            await start_scheduler(paused=False)
        else:
            await start_scheduler(paused=True)

        if settings.run_consumer:
            from app.infrastructure.messaging import consumer as msg_consumer

            await msg_consumer.start()

        if settings.run_bot:
            import asyncio
            from app.bot.main import dp, start_bot

            async def safe_start_bot():
                try:
                    await start_bot()
                except Exception as e:
                    logger.error(f"Failed to set commands/webhook: {e}")

            logger.info(
                f"Startup config: APP_ENV={settings.app_env}, USE_POLLING={settings.use_polling}"
            )

            if not hasattr(app_instance.state, "bg_tasks"):
                app_instance.state.bg_tasks = []

            if not settings.use_polling:
                logger.info("Starting Bot in Webhook mode...")
                setup_task = asyncio.create_task(safe_start_bot())
                app_instance.state.bg_tasks.append(setup_task)
            else:
                logger.info("Starting Bot in Polling mode...")
                await bot.delete_webhook(drop_pending_updates=True)
                polling_task = asyncio.create_task(dp.start_polling(bot))
                app_instance.state.bg_tasks.append(polling_task)
                setup_task = asyncio.create_task(safe_start_bot())
                app_instance.state.bg_tasks.append(setup_task)
        else:
            from app.core.events import event_bus
            from app.infrastructure.messaging import producer

            event_bus.set_stream_forwarder(producer.publish_message)
            if not settings.bot_username or settings.bot_username == "sports_manager_bot":
                try:
                    me = await bot.get_me()
                    if getattr(me, "username", None):
                        settings.bot_username = me.username
                        logger.info(
                            f"API container resolved bot username: {settings.bot_username}"
                        )
                except Exception as e:
                    logger.warning(
                        f"API container could not resolve bot username via get_me: {e}"
                    )

        logger.info("Application started successfully")
    except Exception as e:
        logger.error(f"Startup error: {e}", exc_info=True)

    yield

    if settings.run_consumer:
        from app.infrastructure.messaging import consumer as msg_consumer

        try:
            await msg_consumer.stop()
        except Exception as e:
            logger.error(f"Failed to stop messaging consumer: {e}")

    if settings.run_scheduler:
        try:
            from app.scheduler.main import stop_scheduler

            await stop_scheduler()
        except Exception as e:
            logger.error(f"Failed to stop scheduler: {e}")

    if settings.run_bot:
        from app.bot.main import stop_bot

        await stop_bot()


app = FastAPI(
    title="Sports & Team Logistics Platform API",
    docs_url="/docs" if _enable_api_docs else None,
    redoc_url="/redoc" if _enable_api_docs else None,
    openapi_url="/openapi.json" if _enable_api_docs else None,
    lifespan=lifespan,
)

Instrumentator().instrument(app).expose(app, include_in_schema=False)


_STATIC_ASSET_EXTS = (
    ".js",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".svg",
    ".woff",
    ".woff2",
    ".ico",
)


@app.middleware("http")
async def add_no_cache_and_rate_limit(request: Request, call_next):
    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    req_token = request_id_var.set(req_id)
    try:
        if request.url.path.startswith("/api/"):
            from app.api.auth import get_user_from_init_data, validate_init_data
            from app.core.services.saas import check_tenant_rate_limit_async

            client_ip = request.client.host if request.client else "global"
            allowed = await check_tenant_rate_limit_async(f"api:ip:{client_ip}", limit_rps=120)

            auth_hdr = request.headers.get("Authorization") or ""
            if allowed and auth_hdr.startswith("tma ") and len(auth_hdr) > 12:
                raw_init = auth_hdr.split(" ", 1)[1]
                if validate_init_data(raw_init, settings.bot_token):
                    uid = get_user_from_init_data(raw_init)
                    if uid is not None:
                        allowed = await check_tenant_rate_limit_async(
                            f"api:user:{uid}", limit_rps=120
                        )

            if not allowed:
                TENANT_RATE_LIMIT_REJECTIONS_TOTAL.inc()
                resp_429 = JSONResponse(
                    status_code=429, content={"detail": "Tenant rate limit exceeded"}
                )
                resp_429.headers["X-Request-ID"] = req_id
                return resp_429

        response = await call_next(request)
        if request.url.path.startswith("/web"):
            path_lower = request.url.path.lower()
            if path_lower.endswith(_STATIC_ASSET_EXTS):
                # Static JS/CSS/images use ?v=... cache-busting query params and can be cached aggressively
                response.headers["Cache-Control"] = "public, max-age=604800"
            else:
                response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"
        response.headers["X-Request-ID"] = req_id
        return response
    finally:
        request_id_var.reset(req_token)


_allowed_origins = ["https://t.me", "https://web.telegram.org", settings.webapp_url]
if settings.app_env == "local_dev":
    _allowed_origins.extend(["http://localhost:8000", "http://127.0.0.1:8000"])

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Routers
app.include_router(live.router, prefix="/api", tags=["LiveStreamAndCalendar"])
app.include_router(platform.router, prefix="/api/v1", tags=["Platform"])
app.include_router(platform.router, prefix="/api", tags=["PlatformLegacy"])
app.include_router(games.router, prefix="/api", tags=["Games"])
app.include_router(admin.router, prefix="/api", tags=["Admin"])
app.include_router(admin.router, prefix="/api/admin", tags=["AdminNew"])
app.include_router(voting.router, prefix="/api", tags=["Voting"])
app.include_router(users.router, prefix="/api", tags=["Users"])
app.include_router(ads.router, prefix="/api", tags=["Ads"])
app.include_router(dashboard.router, prefix="/api", tags=["Dashboard"])
app.include_router(inventory.router, prefix="/api", tags=["Inventory"])
app.include_router(inventory.router, prefix="/api/dashboard", tags=["InventoryDashboard"])

if _enable_api_docs:
    app.include_router(nss.router, prefix="/api", tags=["Diagnostics"])

if settings.demo_sandbox_enabled and settings.app_env != "production":
    from app.api.routers import sandbox

    app.include_router(sandbox.router, prefix="/api/sandbox", tags=["Sandbox"])


@app.get("/web", include_in_schema=False)
@app.get("/web/", include_in_schema=False)
async def redirect_web_root():
    return RedirectResponse(url="/web/profile.html")


if not (settings.demo_sandbox_enabled and settings.app_env != "production"):
    @app.get("/web/sandbox.html", include_in_schema=False)
    @app.get("/web/js/sandbox.js", include_in_schema=False)
    @app.get("/web/css/sandbox.css", include_in_schema=False)
    async def block_sandbox_static_when_disabled():
        raise HTTPException(status_code=404, detail="Not found")


app.mount("/web", StaticFiles(directory="app/web", html=True), name="web")


@app.get("/health", tags=["Health"])
@app.get("/health/live", tags=["Health"])
async def health_live():
    """Kubernetes liveness probe: verifies ASGI event-loop responsiveness."""
    return {"status": "ok", "env": settings.app_env}


@app.get("/health/ready", tags=["Health"])
async def health_ready():
    """Kubernetes readiness probe: verifies live PostgreSQL and Redis connectivity."""
    from app.core.services.cache import cache_service
    from app.db.database import async_session_maker

    checks = {"postgres": "down", "redis": "down"}
    healthy = True

    try:
        async with async_session_maker() as session:
            await session.execute(text("SELECT 1"))
            checks["postgres"] = "up"
    except Exception as e:
        healthy = False
        logger.error(f"Readiness check PostgreSQL failure: {e}")

    try:
        if await cache_service.ping():
            checks["redis"] = "up"
    except Exception as e:
        healthy = False
        logger.error(f"Readiness check Redis failure: {e}")

    status_code = 200 if healthy else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": "ready" if healthy else "degraded", "checks": checks},
    )


@app.post("/api/webhook")
async def webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(None),
):
    expected_token = settings.webhook_secret_token
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, expected_token
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    from aiogram.types import Update
    from app.bot.main import dp

    update = Update.model_validate(await request.json(), context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


@app.get("/")
async def root():
    return {"message": "Sports & Team Logistics Platform API is running"}
