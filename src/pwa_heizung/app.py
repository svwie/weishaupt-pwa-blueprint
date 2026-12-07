"""aiohttp Micro-API wiring, lifecycle hooks, and Static PWA server."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from .alert_manager import AlertManager, TrackedAlert
from .auth import (
    ALERT_MANAGER_KEY,
    CAPI_KEY,
    COLLECTOR_KEY,
    CONFIG_KEY,
    DB_KEY,
    PUSH_SERVICE_KEY,
    RATE_LIMITER_KEY,
    SCHEDULE_CACHE_KEY,
    SecurityRateLimiter,
    _JWKS_CACHE,
    _verify_rs256_pkcs1_v15,
    cf_access_auth_middleware,
    csrf_and_content_type_middleware,
    get_cf_jwks,
    security_headers_middleware,
    verify_cf_access_jwt,
)
from .capi import CanApiClient
from .collector import TelemetryCollector
from .config import AppConfig
from .db import TelemetryDB
from .push import PushService, load_or_create_vapid
from .routes_control import handle_admin_verify, handle_control, handle_rollback
from .routes_push import (
    handle_ack_alert,
    handle_push_subscribe,
    handle_push_test,
    handle_push_vapid_key,
)
from .routes_telemetry import (
    POLL_COOLDOWN_S,
    handle_diagnostics,
    handle_efficiency,
    handle_energy,
    handle_export,
    handle_get_events,
    handle_health,
    handle_history,
    handle_live,
    handle_poll_now,
    handle_post_event,
    handle_schedule,
)

__all__ = [
    "ALERT_MANAGER_KEY",
    "CAPI_KEY",
    "COLLECTOR_KEY",
    "CONFIG_KEY",
    "DB_KEY",
    "POLL_COOLDOWN_S",
    "PUSH_SERVICE_KEY",
    "_JWKS_CACHE",
    "_verify_rs256_pkcs1_v15",
    "create_app",
    "get_cf_jwks",
    "verify_cf_access_jwt",
]


def create_app(
    cfg: AppConfig | None = None,
    db: TelemetryDB | None = None,
    capi_client: Any | None = None,
) -> web.Application:
    config = cfg or AppConfig.from_env()
    database = db or TelemetryDB(config.db_path)
    database.init_schema()
    capi = capi_client or CanApiClient(
        host=config.boiler_host,
        port=config.boiler_port,
        username=config.boiler_user,
        password=config.boiler_password,
    )
    vapid_path = Path(config.db_path).resolve().parent / "vapid_private_key.pem"
    vapid_obj, pub_key_b64 = load_or_create_vapid(vapid_path, config.vapid_private_key)
    push_service = PushService(database, vapid_obj, pub_key_b64, subject=config.vapid_subject)

    async def handle_alert_dispatch(alert: TrackedAlert) -> None:
        prefix = "🚨 Weishaupt WTC Störung" if alert.severity == "error" else "⚠️ Weishaupt WTC Warnung"
        await push_service.broadcast(
            {
                "title": f"{prefix}: {alert.title}",
                "body": f"{alert.code}: {alert.hint} (anhaltend seit > 3 Min.)",
                "tag": f"wtc-alert-{alert.code}",
                "severity": alert.severity,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "url": "/",
            }
        )

    async def handle_alert_recovery(alert: TrackedAlert, now_ts: float) -> None:
        await push_service.broadcast(
            {
                "title": "✅ Weishaupt WTC: Normalbetrieb wiederhergestellt",
                "body": f"{alert.code} ({alert.title}) wurde von der Heizung quittiert/behoben.",
                "tag": f"wtc-alert-{alert.code}",
                "severity": "ok",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "url": "/",
            }
        )

    alert_manager = AlertManager(
        debounce_seconds=config.alert_debounce_seconds,
        on_alert_dispatch=handle_alert_dispatch,
        on_alert_recovery=handle_alert_recovery,
    )
    collector = TelemetryCollector(
        capi_client=capi,
        db=database,
        poll_interval_s=config.poll_interval_s,
        alert_manager=alert_manager,
    )

    app = web.Application(
        middlewares=[
            security_headers_middleware,
            csrf_and_content_type_middleware,
            cf_access_auth_middleware,
        ]
    )
    app[CONFIG_KEY] = config
    app[DB_KEY] = database
    app[CAPI_KEY] = capi
    app[COLLECTOR_KEY] = collector
    app[ALERT_MANAGER_KEY] = alert_manager
    app[PUSH_SERVICE_KEY] = push_service
    app[RATE_LIMITER_KEY] = SecurityRateLimiter()
    app[SCHEDULE_CACHE_KEY] = {}

    async def on_startup(app_instance: web.Application) -> None:
        if config.enable_background_poller:
            collector.start()

    async def on_cleanup(app_instance: web.Application) -> None:
        active_col = app_instance.get(COLLECTOR_KEY, collector)
        await active_col.stop()
        await asyncio.to_thread(database.close)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    # API Routes
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/live", handle_live)
    app.router.add_get("/api/history", handle_history)
    app.router.add_get("/api/energy", handle_energy)
    app.router.add_get("/api/efficiency", handle_efficiency)
    app.router.add_get("/api/schedule", handle_schedule)
    app.router.add_get("/api/diagnostics", handle_diagnostics)
    app.router.add_get("/api/events", handle_get_events)
    app.router.add_post("/api/events", handle_post_event)
    app.router.add_get("/api/export", handle_export)
    app.router.add_post("/api/admin/verify", handle_admin_verify)
    app.router.add_post("/api/control", handle_control)
    app.router.add_post("/api/rollback", handle_rollback)
    app.router.add_post("/api/poll", handle_poll_now)
    app.router.add_post("/api/alerts/ack", handle_ack_alert)
    app.router.add_get("/api/push/vapid-public-key", handle_push_vapid_key)
    app.router.add_post("/api/push/subscribe", handle_push_subscribe)
    app.router.add_post("/api/push/test", handle_push_test)

    # Static PWA routes
    static_dir = config.static_dir
    if static_dir.exists():
        async def handle_index(request: web.Request) -> web.FileResponse:
            return web.FileResponse(
                static_dir / "index.html",
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )

        async def handle_manifest(request: web.Request) -> web.FileResponse:
            return web.FileResponse(
                static_dir / "manifest.json",
                headers={"Content-Type": "application/manifest+json"},
            )

        async def handle_sw(request: web.Request) -> web.FileResponse:
            return web.FileResponse(
                static_dir / "service-worker.js",
                headers={"Content-Type": "application/javascript", "Cache-Control": "no-cache"},
            )

        app.router.add_get("/", handle_index)
        app.router.add_get("/index.html", handle_index)
        app.router.add_get("/manifest.json", handle_manifest)
        app.router.add_get("/service-worker.js", handle_sw)
        if (static_dir / "assets").exists():
            app.router.add_static("/assets", static_dir / "assets", show_index=False)

    return app
