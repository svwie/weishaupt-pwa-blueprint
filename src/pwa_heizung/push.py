"""Web-Push notification service and VAPID key manager.

Provides W3C Web-Push delivery for sustained alerts and boiler recovery events
with SSRF validation, local VAPID key generation/persistence, and automatic
pruning of unsubscribed endpoints (HTTP 404/410).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from cryptography.hazmat.primitives import serialization
from pywebpush import Vapid, WebPushException, webpush_async

from .db import TelemetryDB

logger = logging.getLogger(__name__)

PUSH_SEND_TIMEOUT_S = 10.0

ALLOWED_PUSH_DOMAINS = (
    "web.push.apple.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "notify.windows.com",
)


def is_valid_push_endpoint(endpoint_url: str) -> bool:
    """Validate that push endpoint is HTTPS and targets a recognized browser push service (SSRF guard)."""
    try:
        parsed = urlparse(endpoint_url)
        if parsed.scheme != "https":
            return False
        if parsed.port not in (None, 443):
            return False
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return any(host == d or host.endswith(f".{d}") for d in ALLOWED_PUSH_DOMAINS)
    except Exception:
        return False


def get_public_key_b64(vapid: Vapid) -> str:
    """Export VAPID EC uncompressed point as URL-safe base64 string for PushManager."""
    raw_pub = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode("utf-8")


def load_or_create_vapid(
    pem_path: Path | str | None = None,
    env_private_key: str = "",
) -> tuple[Vapid, str]:
    """Load existing VAPID key or generate and persist a new one.

    Returns:
        tuple of (Vapid instance, urlsafe_b64_public_key)
    """
    if env_private_key:
        priv = env_private_key.strip()
        if "BEGIN PRIVATE KEY" in priv or "BEGIN EC PRIVATE KEY" in priv:
            v = Vapid.from_pem(priv.encode("utf-8"))
            return v, get_public_key_b64(v)
        try:
            pad = "=" * (-len(priv) % 4)
            raw = base64.urlsafe_b64decode(priv + pad)
            if len(raw) == 32:
                v = Vapid.from_raw(priv.encode("ascii"))
                return v, get_public_key_b64(v)
        except Exception:
            pass

    path = Path(pem_path) if pem_path else None
    if path and path.is_file():
        try:
            if (path.stat().st_mode & 0o077) != 0:
                os.chmod(path, 0o600)
        except OSError as exc:
            logger.warning("Could not tighten permissions on %s: %s", path, exc)
        try:
            v = Vapid.from_file(str(path))
            return v, get_public_key_b64(v)
        except Exception as exc:
            logger.warning("Failed loading VAPID key from %s: %s. Generating fresh key.", path, exc)

    # Generate new EC key pair
    v = Vapid()
    v.generate_keys()
    if path:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Pre-create with 0o600 before save_key to avoid a world-readable window
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
            os.chmod(path, 0o600)
            v.save_key(str(path))
            os.chmod(path, 0o600)
            logger.info("Saved new VAPID key to %s", path)
        except Exception as exc:
            logger.error("Could not persist VAPID key to %s: %s", path, exc)

    return v, get_public_key_b64(v)


class PushService:
    """Manages active push subscriptions and dispatches notifications via W3C Web-Push."""

    def __init__(
        self,
        db: TelemetryDB,
        vapid: Vapid,
        public_key_b64: str,
        subject: str = "mailto:owner@example.com",
    ) -> None:
        self.db = db
        self.vapid = vapid
        self.public_key_b64 = public_key_b64
        self.subject = subject
        self.vapid_claims = {"sub": subject}

    async def send_to_subscription(
        self,
        sub: dict[str, Any],
        payload: dict[str, Any],
        session: aiohttp.ClientSession | None = None,
    ) -> bool:
        """Send a single Web-Push notification. Automatically deactivates expired (404/410) endpoints."""
        endpoint = sub.get("endpoint", "")
        p256dh = sub.get("p256dh", "")
        auth = sub.get("auth", "")
        device_id = sub.get("device_id", "")

        if not endpoint or not p256dh or not auth:
            return False

        if not is_valid_push_endpoint(endpoint):
            logger.warning("Refusing to push to disallowed endpoint: %s", endpoint)
            return False

        subscription_info = {
            "endpoint": endpoint,
            "keys": {
                "p256dh": p256dh,
                "auth": auth,
            },
        }

        data_str = json.dumps(payload)

        try:
            await asyncio.wait_for(
                webpush_async(
                    subscription_info=subscription_info,
                    data=data_str,
                    vapid_private_key=self.vapid,
                    vapid_claims=dict(self.vapid_claims),
                    ttl=3600,
                    timeout=PUSH_SEND_TIMEOUT_S,
                    aiohttp_session=session,
                ),
                timeout=PUSH_SEND_TIMEOUT_S,
            )
            logger.debug("Successfully delivered Web-Push to device %s", device_id)
            return True
        except WebPushException as exc:
            status_code = getattr(exc.response, "status", None)
            if status_code is None:
                status_code = getattr(exc.response, "status_code", None)
            if status_code in (404, 410):
                logger.info("Push endpoint expired/unsubscribed (%s) for device %s. Deactivating.", status_code, device_id)
                self.db.deactivate_push_subscription(
                    device_id=device_id or None,
                    endpoint=endpoint,
                )
            else:
                logger.warning("WebPushException sending to %s (status=%s): %s", device_id, status_code, exc)
            return False
        except asyncio.TimeoutError:
            logger.warning("Timed out sending Web-Push to %s after %.1fs", device_id, PUSH_SEND_TIMEOUT_S)
            return False
        except Exception as exc:
            logger.error("Unexpected error sending Web-Push to %s: %s", device_id, exc)
            return False

    async def _send_batch(self, subs: list[dict[str, Any]], payload: dict[str, Any]) -> int:
        """Dispatch a notification payload concurrently across all target subscriptions."""
        timeout = aiohttp.ClientTimeout(total=PUSH_SEND_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            results = await asyncio.gather(
                *(self.send_to_subscription(sub, payload, session=session) for sub in subs),
                return_exceptions=True,
            )
        return sum(1 for res in results if res is True)

    async def broadcast(self, payload: dict[str, Any]) -> int:
        """Send notification payload to all active registered subscribers."""
        subs = self.db.get_active_push_subscriptions()
        if not subs:
            logger.debug("No active push subscriptions to broadcast to.")
            return 0

        sent_count = await self._send_batch(subs, payload)
        logger.info("Broadcasted Web-Push alert '%s' to %d/%d devices.", payload.get("title"), sent_count, len(subs))
        return sent_count

    async def send_test(self, device_id: str | None = None) -> int:
        """Dispatch test notification to a specific device or all active subscribers."""
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            "title": "🔔 Weishaupt WTC Telemetry Test",
            "body": "Web-Push Verbindung aktiv · Benachrichtigungen für Störungen & Druckwächter scharf",
            "tag": "wtc-test-push",
            "severity": "ok",
            "timestamp": now_iso,
            "url": "/",
        }

        subs = self.db.get_active_push_subscriptions()
        if device_id:
            subs = [s for s in subs if s.get("device_id") == device_id]

        if not subs:
            return 0

        return await self._send_batch(subs, payload)

