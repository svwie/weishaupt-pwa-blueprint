"""Web Push subscription, VAPID public key, and alert acknowledgment routes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any
import uuid

from aiohttp import web

from . import auth
from .auth import (
    CONFIG_KEY,
    DB_KEY,
    PUSH_SERVICE_KEY,
    RATE_LIMITER_KEY,
    resolve_actor_and_admin,
)
from .push import is_valid_push_endpoint

_ALERT_CODE_RE = re.compile(r"^[A-Z0-9_\-]{1,32}$")


async def handle_ack_alert(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]

    actor, _ = resolve_actor_and_admin(request, config)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    if not isinstance(body, dict):
        return web.json_response({"error": "JSON body must be an object"}, status=400)

    raw_code = body.get("code")
    code = raw_code.strip().upper() if isinstance(raw_code, str) else ""
    if not code or not _ALERT_CODE_RE.fullmatch(code):
        return web.json_response({"error": "Invalid alert code"}, status=400)

    raw_action = body.get("action")
    action = "ack" if raw_action is None else (
        raw_action.strip().lower() if isinstance(raw_action, str) else ""
    )
    if action not in ("ack", "unack"):
        return web.json_response({"error": "action must be 'ack' or 'unack'"}, status=400)

    if action == "unack":
        await asyncio.to_thread(database.unacknowledge_alert, code)
    else:
        await asyncio.to_thread(database.acknowledge_alert, code, actor=actor)

    ack_codes = await asyncio.to_thread(database.get_acknowledged_alerts)
    return web.json_response(
        {
            "ok": True,
            "code": code,
            "action": action,
            "acknowledged_alerts": ack_codes,
        }
    )


async def handle_push_vapid_key(request: web.Request) -> web.Response:
    push_service = request.app[PUSH_SERVICE_KEY]
    return web.json_response({"publicKey": push_service.public_key_b64})


async def handle_push_subscribe(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    actor, _ = resolve_actor_and_admin(request, config)
    sub_retry = limiter.check_push_subscribe_rate_limit(f"{actor}:{auth._client_rate_key(request)}")
    if sub_retry is not None:
        return web.json_response(
            {
                "error": "Zu viele Push-Registrierungen pro Minute. Bitte kurz warten.",
                "retry_after_s": sub_retry,
            },
            status=429,
            headers={"Retry-After": str(sub_retry)},
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    if not isinstance(body, dict):
        return web.json_response({"error": "JSON body must be an object"}, status=400)

    sub = body.get("subscription")
    if not isinstance(sub, dict):
        return web.json_response({"error": "Incomplete Web-Push subscription object"}, status=400)
    keys = sub.get("keys")
    if not isinstance(keys, dict):
        return web.json_response({"error": "Incomplete Web-Push subscription object"}, status=400)

    raw_endpoint = sub.get("endpoint")
    raw_p256dh = keys.get("p256dh")
    raw_auth = keys.get("auth")
    if not all(isinstance(v, str) for v in (raw_endpoint, raw_p256dh, raw_auth)):
        return web.json_response({"error": "Incomplete Web-Push subscription object"}, status=400)

    endpoint = raw_endpoint.strip()
    p256dh = raw_p256dh.strip()
    auth_secret = raw_auth.strip()

    if (
        not endpoint
        or not p256dh
        or not auth_secret
        or len(endpoint) > 1024
        or len(p256dh) > 512
        or len(auth_secret) > 256
    ):
        return web.json_response({"error": "Invalid Web-Push subscription field lengths"}, status=400)

    if not is_valid_push_endpoint(endpoint):
        return web.json_response(
            {"error": "Disallowed push endpoint host (SSRF protection)"},
            status=400,
        )

    raw_device_id = body.get("device_id")
    if raw_device_id is not None:
        if not isinstance(raw_device_id, str) or len(raw_device_id.strip()) > 128:
            return web.json_response({"error": "Invalid device_id"}, status=400)
        device_id = raw_device_id.strip() or str(uuid.uuid4())
    else:
        device_id = str(uuid.uuid4())

    user_agent = request.headers.get("User-Agent", "")[:255]
    await asyncio.to_thread(
        database.save_push_subscription,
        device_id,
        endpoint,
        p256dh,
        auth_secret,
        user_agent,
    )

    full_hash = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
    push_token_hash = f"sha256:{full_hash[:4]}...{full_hash[-4:]}"

    return web.json_response(
        {
            "status": "subscribed",
            "device_id": device_id,
            "push_token_hash": push_token_hash,
        }
    )


async def handle_push_test(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    push_service = request.app[PUSH_SERVICE_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    actor, _ = resolve_actor_and_admin(request, config)
    push_retry = limiter.check_push_test_rate_limit(f"{actor}:{auth._client_rate_key(request)}")
    if push_retry is not None:
        return web.json_response(
            {
                "error": "Zu viele Push-Test-Anfragen. Bitte kurz warten.",
                "retry_after_s": push_retry,
            },
            status=429,
            headers={"Retry-After": str(push_retry)},
        )

    raw_text = await request.text()
    if not raw_text.strip():
        body: dict[str, Any] = {}
    else:
        try:
            parsed = json.loads(raw_text)
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(parsed, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)
        body = parsed

    raw_device_id = body.get("device_id")
    device_id: str | None = None
    if raw_device_id is not None:
        if not isinstance(raw_device_id, str) or len(raw_device_id.strip()) > 128:
            return web.json_response({"error": "Invalid device_id"}, status=400)
        device_id = raw_device_id.strip() or None

    sent_count = await push_service.send_test(device_id)
    return web.json_response(
        {
            "status": "dispatched",
            "sent_count": sent_count,
            "message": f"Web-Push Payload versendet ({sent_count} Empfänger)",
        }
    )
