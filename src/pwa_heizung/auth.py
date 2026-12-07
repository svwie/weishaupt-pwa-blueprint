"""Security middlewares, Cloudflare Access JWT/JWKS verification, and rate limiters."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import math
import time
from typing import Any
from urllib.parse import urlparse
import urllib.request
import weakref

from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .alert_manager import AlertManager
from .collector import TelemetryCollector
from .config import AppConfig
from .db import TelemetryDB
from .push import PushService

logger = logging.getLogger(__name__)

PIN_MAX_FAILURES = 5
PIN_LOCKOUT_WINDOW_S = 900.0
CONTROL_RATE_LIMIT_MAX = 20
CONTROL_RATE_LIMIT_WINDOW_S = 60.0
PUSH_TEST_RATE_LIMIT_MAX = 10
PUSH_SUBSCRIBE_RATE_LIMIT_MAX = 20
JWKS_NEGATIVE_CACHE_COOLDOWN_S = 60.0


class SecurityRateLimiter:
    """Bounded in-memory sliding-window trackers for LAN PIN failures, control writes, push actions, and manual polls."""

    def __init__(self) -> None:
        self.pin_failures: dict[str, list[float]] = {}
        self.control_rate_window: dict[str, list[float]] = {}
        self.push_test_rate_window: dict[str, list[float]] = {}
        self.push_subscribe_rate_window: dict[str, list[float]] = {}
        self.last_manual_poll_ts: float = 0.0

    @staticmethod
    def _prune_and_bound_window_map(
        store: dict[str, list[float]],
        key: str,
        now_m: float,
        window_s: float,
        *,
        max_keys: int = 256,
        protect_threshold: int | None = None,
    ) -> list[float]:
        """Prune expired timestamps for `key` and bound `store` without wiping active entries."""
        if key not in store and len(store) >= max_keys:
            for existing_key in list(store.keys()):
                fresh = [ts for ts in store[existing_key] if (now_m - ts) < window_s]
                if fresh:
                    store[existing_key] = fresh
                else:
                    store.pop(existing_key, None)
            while len(store) >= max_keys:
                victim_key = min(
                    store.items(),
                    key=lambda item: (
                        bool(protect_threshold is not None and len(item[1]) >= protect_threshold),
                        max(item[1]) if item[1] else 0.0,
                    ),
                )[0]
                store.pop(victim_key, None)

        recent = [ts for ts in store.get(key, []) if (now_m - ts) < window_s]
        if recent:
            store[key] = recent
        else:
            store.pop(key, None)
        return recent

    def _check_sliding_rate_limit(
        self,
        store: dict[str, list[float]],
        actor_key: str,
        *,
        max_calls: int,
        window_s: float = CONTROL_RATE_LIMIT_WINDOW_S,
    ) -> int | None:
        now_m = time.monotonic()
        recent = self._prune_and_bound_window_map(
            store,
            actor_key,
            now_m,
            window_s,
            protect_threshold=max_calls,
        )
        if len(recent) >= max_calls:
            store[actor_key] = recent
            oldest = min(recent)
            return max(1, int(math.ceil(window_s - (now_m - oldest))))
        recent.append(now_m)
        store[actor_key] = recent
        return None

    def check_and_verify_lan_pin(
        self,
        request: web.Request,
        config: AppConfig,
        database: TelemetryDB,
        candidate_pin: str,
    ) -> tuple[bool, int | None]:
        """Verify a 4-digit LAN Admin PIN with a 5-failure / 15-minute lockout window.

        Returns `(is_valid, retry_after_s)`. When `retry_after_s` is not `None`,
        the caller is locked out and must return `HTTP 429 Too Many Requests`.
        """
        if not is_lan_pin_allowed(request, config):
            return False, None

        now_m = time.monotonic()
        client_key = _client_rate_key(request)
        recent = self._prune_and_bound_window_map(
            self.pin_failures,
            client_key,
            now_m,
            PIN_LOCKOUT_WINDOW_S,
            protect_threshold=PIN_MAX_FAILURES,
        )

        if len(recent) >= PIN_MAX_FAILURES:
            oldest = min(recent)
            retry_after = max(1, int(math.ceil(PIN_LOCKOUT_WINDOW_S - (now_m - oldest))))
            return False, retry_after

        candidate = candidate_pin.strip()
        if candidate and hmac.compare_digest(
            candidate.encode("utf-8"),
            config.admin_pin.encode("utf-8"),
        ):
            self.pin_failures.pop(client_key, None)
            return True, None

        recent.append(now_m)
        self.pin_failures[client_key] = recent
        database.log_control_audit(
            actor=f"lan:{client_key}",
            action="admin_pin_verify",
            param_key="admin_pin",
            old_value=None,
            requested_value="****",
            verified_value=None,
            status="locked_out" if len(recent) >= PIN_MAX_FAILURES else "rejected_pin",
        )
        return False, None

    def check_control_rate_limit(self, actor_key: str) -> int | None:
        """Enforce max 20 control writes per 60 seconds per actor. Returns retry_after_s if exceeded."""
        return self._check_sliding_rate_limit(
            self.control_rate_window,
            actor_key,
            max_calls=CONTROL_RATE_LIMIT_MAX,
        )

    def check_push_test_rate_limit(self, actor_key: str) -> int | None:
        """Enforce max 10 test push sends per 60 seconds per actor."""
        return self._check_sliding_rate_limit(
            self.push_test_rate_window,
            actor_key,
            max_calls=PUSH_TEST_RATE_LIMIT_MAX,
        )

    def check_push_subscribe_rate_limit(self, actor_key: str) -> int | None:
        """Enforce max 20 push subscription registrations per 60 seconds per actor."""
        return self._check_sliding_rate_limit(
            self.push_subscribe_rate_window,
            actor_key,
            max_calls=PUSH_SUBSCRIBE_RATE_LIMIT_MAX,
        )


CONFIG_KEY = web.AppKey("config", AppConfig)
DB_KEY = web.AppKey("db", TelemetryDB)
CAPI_KEY = web.AppKey("capi", Any)
COLLECTOR_KEY = web.AppKey("collector", TelemetryCollector)
ALERT_MANAGER_KEY = web.AppKey("alert_manager", AlertManager)
PUSH_SERVICE_KEY = web.AppKey("push_service", PushService)
RATE_LIMITER_KEY = web.AppKey("rate_limiter", SecurityRateLimiter)
SCHEDULE_CACHE_KEY = web.AppKey("schedule_cache", dict)
AUTH_EMAIL_KEY: Any = (
    web.RequestKey("cf_authenticated_email", str)
    if hasattr(web, "RequestKey")
    else "cf_authenticated_email"
)

# certs_url -> (fetched_at, last_attempt_at, keys)
_JWKS_CACHE: dict[str, tuple[float, float, dict[str, tuple[int, int]]]] = {}
_JWKS_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _verify_rs256_pkcs1_v15(signing_input: bytes, signature: bytes, n: int, e: int) -> bool:
    """Verify RSASSA-PKCS1-v1_5 SHA-256 signature using cryptography (constant-time OpenSSL)."""
    if n <= 0 or e <= 1 or n.bit_length() < 1024:
        return False
    try:
        public_key = rsa.RSAPublicNumbers(e=e, n=n).public_key()
        public_key.verify(
            signature,
            signing_input,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except (InvalidSignature, ValueError):
        return False


def _fetch_cf_jwks_sync(certs_url: str) -> dict[str, tuple[int, int]]:
    req = urllib.request.Request(certs_url, headers={"User-Agent": "pwa-heizung/1.0"})
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    keys: dict[str, tuple[int, int]] = {}
    for jwk in payload.get("keys", []):
        if jwk.get("kty") == "RSA" and "kid" in jwk and "n" in jwk and "e" in jwk:
            n_int = int.from_bytes(_b64url_decode(jwk["n"]), byteorder="big")
            e_int = int.from_bytes(_b64url_decode(jwk["e"]), byteorder="big")
            keys[str(jwk["kid"])] = (n_int, e_int)
    return keys


async def get_cf_jwks(
    team_domain: str,
    force_refresh: bool = False,
) -> dict[str, tuple[int, int]]:
    clean = team_domain.replace("https://", "").replace("http://", "").rstrip("/")
    if "." not in clean:
        clean = f"{clean}.cloudflareaccess.com"
    certs_url = f"https://{clean}/cdn-cgi/access/certs"

    loop = asyncio.get_running_loop()
    lock = _JWKS_LOCKS.setdefault(loop, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _JWKS_CACHE.get(certs_url)
        if cached:
            fetched_at, last_forced_at, cached_keys = cached
            if fetched_at > 0.0 and not force_refresh and (now - fetched_at) < 3600:
                return cached_keys
            if (
                (force_refresh or fetched_at == 0.0)
                and last_forced_at > 0.0
                and (now - last_forced_at) < JWKS_NEGATIVE_CACHE_COOLDOWN_S
            ):
                return cached_keys

        fetched_at_prev = cached[0] if cached else 0.0
        last_forced_prev = cached[1] if cached else 0.0
        try:
            keys = await asyncio.to_thread(_fetch_cf_jwks_sync, certs_url)
        except Exception:
            _JWKS_CACHE[certs_url] = (
                fetched_at_prev,
                now,
                cached[2] if cached else {},
            )
            raise

        if keys:
            _JWKS_CACHE[certs_url] = (
                now,
                now if force_refresh else last_forced_prev,
                keys,
            )
            return keys

        _JWKS_CACHE[certs_url] = (
            fetched_at_prev,
            now,
            cached[2] if cached else {},
        )
        return cached[2] if cached else {}


async def verify_cf_access_jwt(
    token: str,
    team_domain: str,
    expected_aud: str,
    allowed_emails: tuple[str, ...],
) -> str | None:
    """Verify Cloudflare Access JWT signature, issuer, audience, expiry, and allowed email."""
    if not token or not team_domain or not expected_aud:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        signature = _b64url_decode(parts[2])
    except Exception:
        return None

    if header.get("alg") != "RS256":
        return None
    kid = str(header.get("kid", ""))

    clean_domain = team_domain.replace("https://", "").replace("http://", "").rstrip("/")
    if "." not in clean_domain:
        clean_domain = f"{clean_domain}.cloudflareaccess.com"
    expected_iss = f"https://{clean_domain}"

    if claims.get("iss") != expected_iss:
        return None

    aud_claim = claims.get("aud")
    aud_list = [aud_claim] if isinstance(aud_claim, str) else (aud_claim if isinstance(aud_claim, list) else [])
    if expected_aud not in aud_list:
        return None

    now_ts = int(time.time())
    raw_exp = claims.get("exp")
    raw_nbf = claims.get("nbf")
    if isinstance(raw_exp, bool) or (
        raw_exp is not None and not isinstance(raw_exp, (int, float))
    ):
        return None
    if isinstance(raw_nbf, bool) or (
        raw_nbf is not None and not isinstance(raw_nbf, (int, float))
    ):
        return None
    try:
        exp = int(raw_exp) if raw_exp is not None else 0
        nbf = int(raw_nbf) if raw_nbf is not None else 0
    except (TypeError, ValueError, OverflowError):
        return None
    if exp <= (now_ts - 60) or (nbf and nbf > (now_ts + 60)):
        return None

    email = str(claims.get("email") or "").strip().lower()
    if not email or (allowed_emails and email not in allowed_emails):
        return None

    try:
        keys = await get_cf_jwks(clean_domain)
        key_pair = keys.get(kid)
        if not key_pair:
            keys = await get_cf_jwks(clean_domain, force_refresh=True)
            key_pair = keys.get(kid)
    except Exception as exc:
        logger.warning("Failed to fetch Cloudflare Access JWKS: %s", exc)
        return None

    if not key_pair:
        return None

    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    if not _verify_rs256_pkcs1_v15(signing_input, signature, key_pair[0], key_pair[1]):
        return None

    return email


def _apply_security_headers(request: web.Request, headers: Any) -> None:
    """Attach baseline CSP, hardening, and /api/ cache-control headers."""
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    headers["Vary"] = "Sec-Fetch-Dest, Sec-Fetch-Mode, Sec-Fetch-Site"
    headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self';"
    )
    if request.path.startswith("/api/"):
        headers["Cache-Control"] = "no-store"


@web.middleware
async def security_headers_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        _apply_security_headers(request, exc.headers)
        raise
    _apply_security_headers(request, response.headers)
    return response


@web.middleware
async def csrf_and_content_type_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    """Enforce Fetch Metadata / Same-Origin CSRF checks and Content-Type: application/json on POST API routes."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.path.startswith("/api/"):
        sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return web.json_response(
                {"error": "Cross-site requests are forbidden (Sec-Fetch-Site mismatch)"},
                status=403,
            )

        origin = request.headers.get("Origin", "").strip()
        if origin:
            if origin.lower() == "null":
                return web.json_response(
                    {"error": "Opaque null Origin is forbidden"},
                    status=403,
                )
            parsed_origin = urlparse(origin)
            origin_host = (parsed_origin.netloc or "").strip().lower()
            from_cloudflare = bool(
                request.headers.get("Cf-Connecting-Ip") or request.headers.get("Cf-Ray")
            )
            forwarded_host = (
                request.headers.get("X-Forwarded-Host", "") if from_cloudflare else ""
            )
            expected_host = (
                (forwarded_host or request.host or "").split(",")[0].strip().lower()
            )
            if not origin_host or origin_host != expected_host:
                return web.json_response(
                    {"error": "Cross-origin POST request rejected"},
                    status=403,
                )

        if request.content_type.lower() != "application/json":
            return web.json_response(
                {"error": "Content-Type must be application/json"},
                status=415,
            )

    return await handler(request)


@web.middleware
async def cf_access_auth_middleware(
    request: web.Request,
    handler: Any,
) -> web.StreamResponse:
    """Enforce fail-closed Cloudflare Access authentication when require_cf_access is enabled."""
    cfg: AppConfig = request.app[CONFIG_KEY]
    from_cloudflare = bool(
        request.headers.get("Cf-Connecting-Ip") or request.headers.get("Cf-Ray")
    )

    if request.path == "/api/health" and not from_cloudflare:
        return await handler(request)

    if not cfg.require_cf_access and not from_cloudflare:
        cf_jwt_lan = (
            request.headers.get("Cf-Access-Jwt-Assertion", "").strip()
            or request.cookies.get("CF_Authorization", "").strip()
        )
        if cf_jwt_lan and cfg.cf_expected_aud and cfg.cf_team_domain:
            verified_lan_email = await verify_cf_access_jwt(
                token=cf_jwt_lan,
                team_domain=cfg.cf_team_domain,
                expected_aud=cfg.cf_expected_aud,
                allowed_emails=cfg.allowed_emails,
            )
            if verified_lan_email:
                request[AUTH_EMAIL_KEY] = verified_lan_email
        return await handler(request)

    cf_email = request.headers.get("Cf-Access-Authenticated-User-Email", "").strip().lower()
    cf_jwt = (
        request.headers.get("Cf-Access-Jwt-Assertion", "").strip()
        or request.cookies.get("CF_Authorization", "").strip()
    )

    if not cf_email and not cf_jwt:
        return web.json_response(
            {"error": "Cloudflare Access authentication required (no anonymous access)"},
            status=401,
        )

    if cfg.cf_expected_aud and cfg.cf_team_domain:
        if not cf_jwt:
            return web.json_response(
                {"error": "Missing Cf-Access-Jwt-Assertion token"},
                status=401,
            )
        verified_email = await verify_cf_access_jwt(
            token=cf_jwt,
            team_domain=cfg.cf_team_domain,
            expected_aud=cfg.cf_expected_aud,
            allowed_emails=cfg.allowed_emails,
        )
        if not verified_email:
            return web.json_response(
                {"error": "Invalid or unauthorized Cloudflare Access JWT assertion"},
                status=403,
            )
        if cf_email and cf_email != verified_email:
            return web.json_response(
                {"error": "Cloudflare Access email header mismatch"},
                status=403,
            )
        request[AUTH_EMAIL_KEY] = verified_email
        return await handler(request)

    return web.json_response(
        {"error": "Cloudflare Access JWT verification is not configured (fail-closed)"},
        status=403,
    )


def is_lan_pin_allowed(request: web.Request, cfg: AppConfig) -> bool:
    """Admin PIN is allowed ONLY on local LAN requests (never over Cloudflare Tunnel or when require_cf_access=True)."""
    from_cloudflare = bool(
        request.headers.get("Cf-Connecting-Ip") or request.headers.get("Cf-Ray")
    )
    return bool(cfg.admin_pin and not cfg.require_cf_access and not from_cloudflare)


def _client_rate_key(request: web.Request) -> str:
    return (request.remote or "local").strip()


def resolve_actor_and_admin(
    request: web.Request,
    cfg: AppConfig,
    *,
    allow_pin: bool = False,
) -> tuple[str, bool]:
    """Evaluate Two-Tier Household vs. Admin authorization using only verified identity or LAN PIN."""
    verified_email = str(request.get(AUTH_EMAIL_KEY, "")).strip().lower()
    cf_admin = bool(cfg.admin_email and verified_email and verified_email == cfg.admin_email.lower())

    pin_valid = False
    if allow_pin and is_lan_pin_allowed(request, cfg):
        pin_header = request.headers.get("X-Admin-Pin", "").strip()
        if pin_header:
            pin_valid = hmac.compare_digest(
                pin_header.encode("utf-8"),
                cfg.admin_pin.encode("utf-8"),
            )

    is_admin = cf_admin or pin_valid

    if verified_email:
        actor = verified_email
    elif pin_valid:
        actor = "admin-pin"
    else:
        actor = "household-lan"
    return actor, is_admin
