"""Unit tests for Web Push notifications, SSRF protection, and VAPID key operations."""
from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest
from aiohttp.test_utils import TestClient, TestServer

from pwa_heizung.app import create_app
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB
from pwa_heizung.push import (
    PushService,
    is_valid_push_endpoint,
    load_or_create_vapid,
)


def test_ssrf_push_endpoint_validation():
    """Verify that only authorized browser push service domains are allowed."""
    assert is_valid_push_endpoint("https://web.push.apple.com/QI23-xyz") is True
    assert is_valid_push_endpoint("https://fcm.googleapis.com/fcm/send/abc") is True
    assert is_valid_push_endpoint("https://updates.push.services.mozilla.com/wpush/v2/xyz") is True
    assert is_valid_push_endpoint("https://notify.windows.com/?token=abc") is True

    # Invalid schemes or malicious internal IP endpoints
    assert is_valid_push_endpoint("http://web.push.apple.com/test") is False
    assert is_valid_push_endpoint("https://127.0.0.1:3000/api/control") is False
    assert is_valid_push_endpoint("https://192.168.2.51/admin") is False
    assert is_valid_push_endpoint("https://attacker.com/leak") is False
    assert is_valid_push_endpoint("not-a-url") is False
    assert is_valid_push_endpoint("https://user:pass@fcm.googleapis.com/") is False
    assert is_valid_push_endpoint("https://web.push.apple.com:8443/custom") is False


def test_vapid_key_generation_and_loading():
    """Verify VAPID key generation, file persistence, and public key export."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        pem_path = Path(tmp_dir) / "vapid_key.pem"
        assert not pem_path.exists()

        # Generate new key
        v1, pub1 = load_or_create_vapid(pem_path)
        assert pem_path.exists()
        assert len(pub1) >= 80

        # Reload from file
        v2, pub2 = load_or_create_vapid(pem_path)
        assert pub1 == pub2
        assert (pem_path.stat().st_mode & 0o777) == 0o600

        # Existing overly permissive key file is tightened on load
        pem_path.chmod(0o644)
        _, pub3 = load_or_create_vapid(pem_path)
        assert pub3 == pub1
        assert (pem_path.stat().st_mode & 0o777) == 0o600


def test_push_subscriptions_db_lifecycle():
    """Verify saving, querying, and deactivating push subscriptions in SQLite."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db = TelemetryDB(Path(tmp_dir) / "test_push.db")
        db.init_schema()

        # 1. Save subscription
        sub = db.save_push_subscription(
            device_id="iphone-16-pro",
            endpoint="https://web.push.apple.com/QI23-xyz",
            p256dh="BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QT9AcDnVuIxqZhp0cUhKNI8BXDnFET18U5wBCkh1pdEk0mbw",
            auth="tBHItJI5svbpez7KI4CCXg",
            user_agent="Mozilla/5.0 iPhone",
        )
        assert sub["device_id"] == "iphone-16-pro"

        active = db.get_active_push_subscriptions()
        assert len(active) == 1
        assert active[0]["device_id"] == "iphone-16-pro"
        assert active[0]["endpoint"] == "https://web.push.apple.com/QI23-xyz"

        # 2. Update existing device
        db.save_push_subscription(
            device_id="iphone-16-pro",
            endpoint="https://web.push.apple.com/QI23-new-token",
            p256dh="BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QT9AcDnVuIxqZhp0cUhKNI8BXDnFET18U5wBCkh1pdEk0mbw",
            auth="tBHItJI5svbpez7KI4CCXg",
            user_agent="Mozilla/5.0 iPhone",
        )
        active = db.get_active_push_subscriptions()
        assert len(active) == 1
        assert active[0]["endpoint"] == "https://web.push.apple.com/QI23-new-token"

        # 3. Deactivate by device_id
        count = db.deactivate_push_subscription(device_id="iphone-16-pro")
        assert count == 1
        assert len(db.get_active_push_subscriptions()) == 0


@pytest.mark.asyncio
async def test_push_service_broadcast_and_test():
    """Verify that PushService dispatches notifications and handles 404/410 pruning."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db = TelemetryDB(Path(tmp_dir) / "test_service.db")
        db.init_schema()
        v, pub = load_or_create_vapid()
        service = PushService(db, v, pub)

        db.save_push_subscription(
            device_id="dev-1",
            endpoint="https://web.push.apple.com/token-1",
            p256dh="key1",
            auth="auth1",
        )

        with patch("pwa_heizung.push.webpush_async", new_callable=AsyncMock) as mock_wp:
            mock_wp.return_value = None

            sent = await service.broadcast({"title": "Test Title", "body": "Test Body"})
            assert sent == 1
            assert mock_wp.await_count == 1

            test_sent = await service.send_test("dev-1")
            assert test_sent == 1


@pytest.mark.asyncio
async def test_push_service_does_not_mutate_shared_vapid_claims():
    """BLK-01 regression: webpush_async mutates vapid_claims in-place; each call must receive a fresh copy."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db = TelemetryDB(Path(tmp_dir) / "test_claims.db")
        db.init_schema()
        v, pub = load_or_create_vapid()
        service = PushService(db, v, pub, subject="mailto:owner@example.com")

        db.save_push_subscription(
            device_id="apple-dev",
            endpoint="https://web.push.apple.com/token-apple",
            p256dh="key1",
            auth="auth1",
        )
        db.save_push_subscription(
            device_id="fcm-dev",
            endpoint="https://fcm.googleapis.com/fcm/send/token-fcm",
            p256dh="key2",
            auth="auth2",
        )

        seen_auds: list[tuple[str, str]] = []

        async def fake_webpush_async(*, subscription_info, vapid_claims, **kwargs):
            # Simulate pywebpush==2.5.0 in-place mutation of vapid_claims
            if not vapid_claims.get("aud"):
                from urllib.parse import urlparse

                u = urlparse(subscription_info["endpoint"])
                vapid_claims["aud"] = f"{u.scheme}://{u.netloc}"
            vapid_claims["exp"] = 9999999999
            seen_auds.append((subscription_info["endpoint"], vapid_claims["aud"]))

        with patch("pwa_heizung.push.webpush_async", side_effect=fake_webpush_async):
            sent = await service.broadcast({"title": "Alert", "body": "Check"})
            assert sent == 2

        assert service.vapid_claims == {"sub": "mailto:owner@example.com"}
        assert dict(seen_auds) == {
            "https://web.push.apple.com/token-apple": "https://web.push.apple.com",
            "https://fcm.googleapis.com/fcm/send/token-fcm": "https://fcm.googleapis.com",
        }


@pytest.mark.asyncio
async def test_push_service_deactivates_expired_aiohttp_response_status():
    """MAJ-04 regression: aiohttp.ClientResponse exposes .status (not .status_code) on 404/410."""
    from pywebpush import WebPushException

    class FakeAiohttpResponse:
        def __init__(self, status: int) -> None:
            self.status = status

    with tempfile.TemporaryDirectory() as tmp_dir:
        db = TelemetryDB(Path(tmp_dir) / "test_prune.db")
        db.init_schema()
        v, pub = load_or_create_vapid()
        service = PushService(db, v, pub, subject="mailto:owner@example.com")

        db.save_push_subscription(
            device_id="gone-410",
            endpoint="https://web.push.apple.com/gone",
            p256dh="k1",
            auth="a1",
        )
        db.save_push_subscription(
            device_id="missing-404",
            endpoint="https://fcm.googleapis.com/fcm/send/missing",
            p256dh="k2",
            auth="a2",
        )

        async def fake_webpush_fail(*, subscription_info, **kwargs):
            status = 410 if "gone" in subscription_info["endpoint"] else 404
            raise WebPushException("Expired", response=FakeAiohttpResponse(status))

        with patch("pwa_heizung.push.webpush_async", side_effect=fake_webpush_fail):
            sent = await service.broadcast({"title": "Test", "body": "Body"})
            assert sent == 0

        assert db.get_active_push_subscriptions() == []


@pytest.mark.asyncio
async def test_push_service_parallel_broadcast_and_timeout(monkeypatch: pytest.MonkeyPatch):
    """MIN-07 regression: broadcast dispatches in parallel and bounds hanging endpoints via timeout."""
    import asyncio
    import time

    import pwa_heizung.push as push_mod

    monkeypatch.setattr(push_mod, "PUSH_SEND_TIMEOUT_S", 0.08)

    with tempfile.TemporaryDirectory() as tmp_dir:
        db = TelemetryDB(Path(tmp_dir) / "test_parallel.db")
        db.init_schema()
        v, pub = load_or_create_vapid()
        service = PushService(db, v, pub, subject="mailto:owner@example.com")

        db.save_push_subscription(
            device_id="slow-dev",
            endpoint="https://web.push.apple.com/slow",
            p256dh="k1",
            auth="a1",
        )
        db.save_push_subscription(
            device_id="fast-dev",
            endpoint="https://fcm.googleapis.com/fcm/send/fast",
            p256dh="k2",
            auth="a2",
        )

        async def fake_webpush(*, subscription_info, **kwargs):
            if "slow" in subscription_info["endpoint"]:
                await asyncio.sleep(1.0)
            return None

        t0 = time.monotonic()
        with patch("pwa_heizung.push.webpush_async", side_effect=fake_webpush):
            sent = await service.broadcast({"title": "Test", "body": "Body"})
        elapsed = time.monotonic() - t0

        assert sent == 1
        assert elapsed < 0.4


@pytest.mark.asyncio
async def test_push_http_api_endpoints():
    """Verify /api/push/vapid-public-key, /api/push/subscribe, and MIN-18 removal of /api/alerts/status."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_api.db"
        cfg = AppConfig(db_path=db_path)
        app = create_app(cfg=cfg)
        client = TestClient(TestServer(app))
        await client.start_server()

        try:
            # 1. GET VAPID key
            res = await client.get("/api/push/vapid-public-key")
            assert res.status == 200
            data = await res.json()
            assert "publicKey" in data
            assert len(data["publicKey"]) >= 80

            # 2. POST Push Subscription (valid)
            sub_payload = {
                "device_id": "test-device-uuid",
                "subscription": {
                    "endpoint": "https://web.push.apple.com/device-token-1234",
                    "keys": {
                        "p256dh": "dummy-p256dh",
                        "auth": "dummy-auth",
                    },
                },
            }
            res = await client.post(
                "/api/push/subscribe",
                json=sub_payload,
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"},
            )
            assert res.status == 200
            data = await res.json()
            assert data["status"] == "subscribed"
            assert data["device_id"] == "test-device-uuid"
            assert data["push_token_hash"].startswith("sha256:")

            # 3. POST Push Subscription with invalid SSRF endpoint
            bad_sub = {
                "device_id": "bad-device",
                "subscription": {
                    "endpoint": "http://127.0.0.1:8080/evil",
                    "keys": {"p256dh": "k", "auth": "a"},
                },
            }
            res = await client.post(
                "/api/push/subscribe",
                json=bad_sub,
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"},
            )
            assert res.status == 400

            # 4. MIN-18: dead /api/alerts/status route is removed (404)
            res = await client.get("/api/alerts/status")
            assert res.status == 404

            # 5. POST /api/push/test (mocked push send)
            with patch("pwa_heizung.push.webpush_async", new_callable=AsyncMock) as mock_wp:
                mock_wp.return_value = None
                res = await client.post(
                    "/api/push/test",
                    json={"device_id": "test-device-uuid"},
                    headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"},
                )
                assert res.status == 200
                data = await res.json()
                assert data["status"] == "dispatched"
                assert data["sent_count"] == 1

        finally:
            await client.close()


@pytest.mark.asyncio
async def test_min05_and_nit01_input_validation_and_push_test_rate_limit():
    """MIN-05 & NIT-01 regressions: strict dict/length/regex checks and push test rate limit."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_min05.db"
        cfg = AppConfig(db_path=db_path, enable_background_poller=False)
        app = create_app(cfg=cfg)
        hdrs = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}

        async with TestClient(TestServer(app)) as client:
            # 1. Non-dict JSON payloads must return 400 (never 500 AttributeError)
            for ep in ("/api/alerts/ack", "/api/push/subscribe", "/api/push/test"):
                r_list = await client.post(ep, json=["not-a-dict"], headers=hdrs)
                assert r_list.status == 400, f"Expected 400 for [] on {ep}, got {r_list.status}"

            # 2. Invalid ack action / NIT-01 regex violation -> 400
            r_bad_act = await client.post(
                "/api/alerts/ack",
                json={"code": "ERR_W1", "action": "unknown_action"},
                headers=hdrs,
            )
            assert r_bad_act.status == 400

            for bad_code in ("bad code!", "../etc", "LOWER$SIGN"):
                r_bad_code = await client.post(
                    "/api/alerts/ack",
                    json={"code": bad_code, "action": "ack"},
                    headers=hdrs,
                )
                assert r_bad_code.status == 400

            # 3. Overlong subscription fields -> 400
            r_long = await client.post(
                "/api/push/subscribe",
                json={
                    "device_id": "d" * 129,
                    "subscription": {
                        "endpoint": "https://fcm.googleapis.com/fcm/send/ok",
                        "keys": {"p256dh": "k", "auth": "a"},
                    },
                },
                headers=hdrs,
            )
            assert r_long.status == 400

            # 4. /api/push/test rate-limiting enforces 429 + Retry-After
            with patch("pwa_heizung.push.webpush_async", new_callable=AsyncMock) as mock_wp:
                mock_wp.return_value = None
                statuses = []
                for _ in range(25):
                    r_pt = await client.post("/api/push/test", json={}, headers=hdrs)
                    statuses.append(r_pt.status)
                    if r_pt.status == 429:
                        assert "Retry-After" in r_pt.headers
                        break
                assert 429 in statuses


@pytest.mark.asyncio
async def test_sec003_push_subscribe_rate_limit_and_active_cap():
    """SEC-003 regressions: bound active push subscriptions (max 32) and rate-limit /api/push/subscribe."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_sec003.db"
        db = TelemetryDB(db_path)
        db.init_schema()

        # 1. Active subscription cap deactivates oldest entries while keeping newest active
        for idx in range(36):
            db.save_push_subscription(
                device_id=f"dev-{idx:02d}",
                endpoint=f"https://fcm.googleapis.com/fcm/send/tok-{idx:02d}",
                p256dh="k",
                auth="a",
            )
        active = db.get_active_push_subscriptions()
        assert len(active) == TelemetryDB.MAX_ACTIVE_PUSH_SUBSCRIPTIONS
        active_ids = {row["device_id"] for row in active}
        assert "dev-35" in active_ids
        assert "dev-00" not in active_ids

        # 2. HTTP /api/push/subscribe rate-limiting enforces 429 + Retry-After
        cfg = AppConfig(db_path=db_path, enable_background_poller=False)
        app = create_app(cfg=cfg, db=db)
        hdrs = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}
        payload = {
            "device_id": "rate-test-dev",
            "subscription": {
                "endpoint": "https://fcm.googleapis.com/fcm/send/rate-test",
                "keys": {"p256dh": "k", "auth": "a"},
            },
        }
        async with TestClient(TestServer(app)) as client:
            statuses = []
            for _ in range(25):
                resp = await client.post("/api/push/subscribe", json=payload, headers=hdrs)
                statuses.append(resp.status)
                if resp.status == 429:
                    assert "Retry-After" in resp.headers
                    break
            assert 429 in statuses
            assert statuses.count(200) == 20



