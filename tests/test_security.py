"""Regression tests for security findings SEC-01 through SEC-11."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import time
from aiohttp.test_utils import TestClient, TestServer
import pytest

from pwa_heizung.app import (
    _JWKS_CACHE,
    create_app,
    verify_cf_access_jwt,
)
from pwa_heizung.capi import CanApiClient, CapiError
from pwa_heizung.catalog import get_param
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB
from test_api import FakeCanApiClient


@pytest.fixture
def sec_env(tmp_path: Path):
    db = TelemetryDB(tmp_path / "sec_test.db")
    db.init_schema()
    now_ts = int(time.time())
    db.insert_telemetry(
        {
            "timestamp": now_ts - 10,
            "vorlauf_temp": 42.0,
            "ruecklauf_temp": 33.0,
            "wasserdruck_bar": 1.55,
            "fehlercode": 0,
        }
    )
    db.upsert_baseline(
        param_key="hk1_raumsoll_normal",
        capi_mi="02",
        capi_mx="00",
        capi_ox="253a",
        capi_os="02",
        capi_vs="0002",
        raw_hex="00d2",
        decoded=21.0,
        now_ts=now_ts - 60,
    )
    db.upsert_baseline(
        param_key="hk1_vorlaufsoll_normal",
        capi_mi="02",
        capi_mx="00",
        capi_ox="256a",
        capi_os="02",
        capi_vs="0002",
        raw_hex="0258",
        decoded=60.0,
        now_ts=now_ts - 60,
    )
    cfg = AppConfig(
        boiler_host="127.0.0.1",
        boiler_port=80,
        boiler_user="admin",
        boiler_password="secret",
        db_path=tmp_path / "sec_test.db",
        admin_email="owner@example.com",
        allowed_emails=("owner@example.com", "member@example.com"),
        admin_pin="4829",
        require_cf_access=False,
        enable_background_poller=False,
    )
    fake_capi = FakeCanApiClient()
    return cfg, db, fake_capi


async def test_sec03_admin_pin_4digit_enforcement_lockout_and_oracle_removal(
    sec_env, monkeypatch: pytest.MonkeyPatch
):
    cfg, db, fake_capi = sec_env

    # 1. Default AppConfig must not default to "11"
    default_cfg = AppConfig(enable_background_poller=False)
    assert default_cfg.admin_pin == ""

    # 2. 2-digit or non-numeric ADMIN_PIN in env fails closed to ""
    monkeypatch.setenv("ADMIN_PIN", "11")
    cfg_short = AppConfig.from_env()
    assert cfg_short.admin_pin == ""

    monkeypatch.setenv("ADMIN_PIN", "abcd")
    cfg_alpha = AppConfig.from_env()
    assert cfg_alpha.admin_pin == ""

    monkeypatch.setenv("ADMIN_PIN", "4829")
    cfg_valid = AppConfig.from_env()
    assert cfg_valid.admin_pin == "4829"

    app = create_app(cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(app)) as client:
        # 3. Passive GET endpoints (/api/live, /api/diagnostics) must NOT act as an X-Admin-Pin oracle
        r_live = await client.get("/api/live", headers={"X-Admin-Pin": "4829"})
        assert r_live.status == 200
        live_data = await r_live.json()
        assert live_data["auth"]["is_admin"] is False

        r_diag = await client.get("/api/diagnostics", headers={"X-Admin-Pin": "4829"})
        assert r_diag.status == 200
        diag_data = await r_diag.json()
        assert diag_data["auth"]["is_admin"] is False

        # 4. Dedicated POST /api/admin/verify works on LAN with valid 4-digit PIN
        r_ver_ok = await client.post("/api/admin/verify", json={"pin": "4829"})
        assert r_ver_ok.status == 200
        ver_body = await r_ver_ok.json()
        assert ver_body["is_admin"] is True

        # 5. PIN is rejected when request traverses Cloudflare (Cf-Connecting-Ip header present)
        r_cf_pin = await client.post(
            "/api/admin/verify",
            json={"pin": "4829"},
            headers={"Cf-Connecting-Ip": "198.51.100.7"},
        )
        assert r_cf_pin.status in (401, 403)

        # 6. Brute-force lockout after 5 failed attempts -> 6th attempt (even with right PIN) returns 429
        for _ in range(5):
            r_bad = await client.post("/api/admin/verify", json={"pin": "0000"})
            assert r_bad.status == 403

        r_locked = await client.post("/api/admin/verify", json={"pin": "4829"})
        assert r_locked.status == 429
        assert "Retry-After" in r_locked.headers

        # Control write with PIN is also locked out during the 15-min window
        r_ctrl_locked = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.1, "verschiebung": 0.0}},
            headers={"X-Admin-Pin": "4829"},
        )
        assert r_ctrl_locked.status == 429


async def test_sec05_lan_mode_forged_cf_email_header_ignored(sec_env):
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # Forged Cf-Access-Authenticated-User-Email in LAN mode without verified JWT must NOT grant admin
        r_live = await client.get(
            "/api/live",
            headers={"Cf-Access-Authenticated-User-Email": "owner@example.com"},
        )
        assert r_live.status == 200
        live_body = await r_live.json()
        assert live_body["auth"]["is_admin"] is False
        assert live_body["auth"]["actor"] == "household-lan"

        r_curve = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.2, "verschiebung": 0.0}},
            headers={"Cf-Access-Authenticated-User-Email": "owner@example.com"},
        )
        assert r_curve.status == 403


async def test_sec01_csrf_content_type_and_origin_enforcement(sec_env):
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. text/plain POST must be rejected with 415 Unsupported Media Type
        r_text = await client.post(
            "/api/control",
            data='{"action": "dhw_push", "value": true}',
            headers={"Content-Type": "text/plain"},
        )
        assert r_text.status == 415

        # 2. Cross-origin Origin header must be rejected with 403 Forbidden
        r_origin = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={"Origin": "https://attacker.example"},
        )
        assert r_origin.status == 403

        # 3. Sec-Fetch-Site: cross-site must be rejected with 403 Forbidden
        r_sfs = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sfs.status == 403

        # 4. Same-origin Origin matching Host succeeds
        host_hdr = f"http://{client.host}:{client.port}"
        r_ok = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={"Origin": host_hdr, "Sec-Fetch-Site": "same-origin"},
        )
        assert r_ok.status == 200


async def test_sec04_stored_html_injection_neutralized_in_audit_and_frontend(sec_env):
    cfg, db, fake_capi = sec_env

    # Insert a poisoned legacy row directly via SQL and verify init_schema scrubs it
    conn = db.connect()
    conn.execute(
        """
        INSERT INTO control_audit (
            timestamp, actor, action, param_key, old_value, requested_value, verified_value, status, latency_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            int(time.time()),
            "<script>alert(1)</script>",
            "heating_curve",
            "hk1_vorlaufsoll_normal",
            "60.0",
            '<img src=x onerror="alert(document.cookie)">',
            None,
            "rejected_forbidden",
            0,
        ),
    )
    conn.commit()
    db.init_schema()

    logs_after_init = db.get_recent_audit_logs(limit=5)
    assert all("<" not in str(row["requested_value"]) and ">" not in str(row["requested_value"]) for row in logs_after_init)
    assert all("<" not in str(row["actor"]) and ">" not in str(row["actor"]) for row in logs_after_init)

    app = create_app(cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(app)) as client:
        r_xss = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": "<svg onload=alert(1)>"},
        )
        assert r_xss.status == 403
        r_diag = await client.get("/api/diagnostics")
        diag = await r_diag.json()
        latest_audit = diag["audit_logs"][0]
        assert "<" not in latest_audit["requested_value"]
        assert ">" not in latest_audit["requested_value"]


async def test_sec06_nan_inf_and_catalog_bounds_enforced(sec_env):
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        for bad_payload in (
            {"steilheit": float("nan"), "verschiebung": 0.0},
            {"steilheit": "not-a-float", "verschiebung": 0.0},
            {"vorlauf_normal": "NaN"},
            {"vorlauf_normal": "Infinity"},
            {"steilheit": True, "verschiebung": 0.0},
        ):
            # Use raw data for NaN JSON if needed
            resp = await client.post(
                "/api/control",
                json={"action": "heating_curve", "value": bad_payload},
                headers={"X-Admin-Pin": "4829"},
            )
            assert resp.status == 400

    # Direct CanApiClient.write_parameter catalog guard
    real_capi = CanApiClient(host="127.0.0.1", port=65530)
    ro_param = get_param("sg_aussentemperatur")
    with pytest.raises((CapiError, ValueError)):
        await real_capi.write_parameter(ro_param, 20.0)

    rw_param = get_param("hk1_raumsoll_normal")
    with pytest.raises((CapiError, ValueError)):
        await real_capi.write_parameter(rw_param, 99.0)


async def test_sec07_poll_cooldown_and_control_rate_limit(sec_env):
    from pwa_heizung.catalog import PARAMETERS

    cfg, db, fake_capi = sec_env
    for p in PARAMETERS:
        fake_capi.mock_registers.setdefault(p.key, 1.64 if p.key == "wtc_anlagendruck" else 20.0)
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r1 = await client.post("/api/poll", json={})
        assert r1.status == 200

        r2 = await client.post("/api/poll", json={})
        assert r2.status == 429
        assert "Retry-After" in r2.headers


async def test_sec08_jwks_unknown_kid_refetch_and_negative_cache(monkeypatch: pytest.MonkeyPatch):
    _JWKS_CACHE.clear()
    fetch_calls = 0

    def fake_fetch(certs_url: str):
        nonlocal fetch_calls
        fetch_calls += 1
        return {"known-kid": (123456789, 65537)}

    monkeypatch.setattr("pwa_heizung.auth._fetch_cf_jwks_sync", fake_fetch)

    # Prime cache
    from pwa_heizung.app import get_cf_jwks

    keys1 = await get_cf_jwks("team.cloudflareaccess.com")
    assert "known-kid" in keys1
    assert fetch_calls == 1

    # Request with force_refresh=True when unknown kid arrives: should refetch once, then respect negative cache cooldown
    keys2 = await get_cf_jwks("team.cloudflareaccess.com", force_refresh=True)
    assert fetch_calls == 2

    keys3 = await get_cf_jwks("team.cloudflareaccess.com", force_refresh=True)
    assert fetch_calls == 2  # Cooldown prevents DoS refetch storm


async def test_sec09_sec10_sec11_container_csp_and_git_hygiene(sec_env):
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r = await client.get("/")
        csp = r.headers.get("Content-Security-Policy", "")
        assert "form-action 'self'" in csp
        assert "object-src 'none'" in csp
        assert "Strict-Transport-Security" in r.headers

    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    assert "@sha256:" in dockerfile
    assert "requirements.txt" in dockerfile
    assert (repo_root / "requirements.txt").is_file()

    compose_bytes = (repo_root / "docker-compose.yml").read_bytes()
    assert b"\r" not in compose_bytes
    compose_text = compose_bytes.decode("utf-8")
    assert "@gmail.com" not in compose_text

    config_text = (repo_root / "src" / "pwa_heizung" / "config.py").read_text(encoding="utf-8")
    assert "@gmail.com" not in config_text

    gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
    assert "*.db" in gitignore_text
    assert "data/*" in gitignore_text

    tracked = subprocess.run(
        ["git", "ls-files", "data/telemetry.db"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert tracked == ""


async def test_maj02_pin_lockout_and_control_rate_limit_preserve_active_locks_across_257_keys(
    sec_env, monkeypatch: pytest.MonkeyPatch
):
    """MAJ-02 regression: >256 distinct client keys must not .clear() active PIN lockouts or control rate limits."""
    cfg, db, fake_capi = sec_env
    monkeypatch.setattr(
        "pwa_heizung.auth._client_rate_key",
        lambda req: req.headers.get("X-Test-Client", "127.0.0.1"),
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. Lock out attacker IP 10.0.0.1 with 5 failed PIN attempts
        for _ in range(5):
            r_fail = await client.post(
                "/api/admin/verify",
                json={"pin": "0000"},
                headers={"X-Test-Client": "10.0.0.1"},
            )
            assert r_fail.status == 403

        r_locked = await client.post(
            "/api/admin/verify",
            json={"pin": "4829"},
            headers={"X-Test-Client": "10.0.0.1"},
        )
        assert r_locked.status == 429

        # 2. Flood with 270 distinct client keys (previously triggered pin_failures.clear())
        for idx in range(270):
            r_flood = await client.post(
                "/api/admin/verify",
                json={"pin": "0000"},
                headers={"X-Test-Client": f"10.1.{idx // 256}.{idx % 256}"},
            )
            assert r_flood.status == 403

        # 3. Attacker IP 10.0.0.1 must STILL be locked out
        r_still_locked = await client.post(
            "/api/admin/verify",
            json={"pin": "4829"},
            headers={"X-Test-Client": "10.0.0.1"},
        )
        assert r_still_locked.status == 429

        # 4. Also verify control_rate_window is not globally cleared at >256 actors
        for _ in range(20):
            r_ok = await client.post(
                "/api/control",
                json={"action": "dhw_push", "value": True},
                headers={"X-Test-Client": "10.0.0.9"},
            )
            assert r_ok.status == 200

        r_ctrl_limited = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={"X-Test-Client": "10.0.0.9"},
        )
        assert r_ctrl_limited.status == 429

        for idx in range(270):
            r_other = await client.post(
                "/api/control",
                json={"action": "dhw_push", "value": True},
                headers={"X-Test-Client": f"10.2.{idx // 256}.{idx % 256}"},
            )
            assert r_other.status == 200

        r_still_ctrl_limited = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={"X-Test-Client": "10.0.0.9"},
        )
        assert r_still_ctrl_limited.status == 429


def test_maj03_and_min19_pii_ip_scrubbed_and_cf_config_fail_closed():
    """MAJ-03 & MIN-19: no PII/legacy IP/tenant metadata in code & config; require_cf_access fails closed."""
    with pytest.raises(ValueError, match="cf_team_domain"):
        AppConfig(require_cf_access=True, enable_background_poller=False)

    with pytest.raises(ValueError, match="cf_expected_aud"):
        AppConfig(
            require_cf_access=True,
            cf_team_domain="team.cloudflareaccess.com",
            cf_expected_aud="",
            enable_background_poller=False,
        )

    default_cfg = AppConfig(enable_background_poller=False)
    assert default_cfg.boiler_host == "192.168.51.2"

    repo_root = Path(__file__).resolve().parent.parent
    forbidden_patterns = (
        re.compile(
            r"[a-z0-9._%+-]+@(gmail\.com|googlemail\.com|gmx\.[a-z]+|web\.de|icloud\.com|yahoo\.[a-z]+|outlook\.[a-z]+)",
            re.IGNORECASE,
        ),
        re.compile(r"CF_EXPECTED_AUD=[0-9a-f]{64}\b", re.IGNORECASE),
        re.compile(r"\b192\.168\.2\.51\b"),
    )
    files_to_scan = [
        *(repo_root / "src").rglob("*.py"),
        *(repo_root / "scripts").rglob("*.py"),
        repo_root / ".env.example",
        repo_root / "docker-compose.yml",
        repo_root / "README.md",
        repo_root / "client" / "index.html",
        repo_root / "client" / "assets" / "app.js",
        *sorted((repo_root / "client" / "assets" / "js").glob("*.js")),
    ]
    for path in files_to_scan:
        text = path.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            match = pat.search(text)
            assert match is None, f"Forbidden pattern {pat.pattern!r} matched {match.group(0)!r} in {path}"

    env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
    assert "owner@example.com" in env_example
    assert "your-team.cloudflareaccess.com" in env_example
    assert "replace-with-cloudflare-access-aud-tag" in env_example


async def test_min01_security_headers_applied_on_http_exceptions(sec_env):
    """MIN-01 regression: 404/405 HTTPException responses carry CSP, nosniff, and Cache-Control."""
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_404 = await client.get("/api/does-not-exist")
        assert r_404.status == 404
        assert r_404.headers.get("X-Content-Type-Options") == "nosniff"
        assert r_404.headers.get("X-Frame-Options") == "DENY"
        assert "default-src 'self'" in r_404.headers.get("Content-Security-Policy", "")
        assert r_404.headers.get("Cache-Control") == "no-store"

        r_404_static = await client.get("/nonexistent-page.html")
        assert r_404_static.status == 404
        assert r_404_static.headers.get("X-Content-Type-Options") == "nosniff"
        assert "default-src 'self'" in r_404_static.headers.get("Content-Security-Policy", "")
        assert "Cache-Control" not in r_404_static.headers

        r_405 = await client.delete(
            "/api/live",
            headers={"Content-Type": "application/json"},
        )
        assert r_405.status == 405
        assert r_405.headers.get("X-Content-Type-Options") == "nosniff"
        assert "default-src 'self'" in r_405.headers.get("Content-Security-Policy", "")
        assert r_405.headers.get("Cache-Control") == "no-store"


async def test_min02_jwks_stampede_cold_negative_cache_jwt_claims_and_xff_host(
    sec_env, monkeypatch: pytest.MonkeyPatch
):
    """MIN-02 regression: JWKS lock + cold negative cache, strict exp/nbf ints, X-Forwarded-Host trust."""
    import asyncio
    import base64
    import json

    from pwa_heizung.app import get_cf_jwks

    cfg, db, fake_capi = sec_env

    # 1. Concurrent get_cf_jwks stampede triggers only 1 upstream fetch
    _JWKS_CACHE.clear()
    fetch_calls = 0

    def slow_fetch(_url: str):
        nonlocal fetch_calls
        fetch_calls += 1
        time.sleep(0.05)
        return {"kid-1": (123456789, 65537)}

    monkeypatch.setattr("pwa_heizung.auth._fetch_cf_jwks_sync", slow_fetch)
    res_list = await asyncio.gather(
        get_cf_jwks("stampede.cloudflareaccess.com"),
        get_cf_jwks("stampede.cloudflareaccess.com"),
        get_cf_jwks("stampede.cloudflareaccess.com"),
    )
    assert fetch_calls == 1
    assert all("kid-1" in r for r in res_list)

    # 2. Cold-start fetch failure sets negative cache so repeated bursts do not hammer upstream
    _JWKS_CACHE.clear()
    fail_calls = 0

    def failing_fetch(_url: str):
        nonlocal fail_calls
        fail_calls += 1
        raise OSError("network unreachable")

    monkeypatch.setattr("pwa_heizung.auth._fetch_cf_jwks_sync", failing_fetch)
    assert await verify_cf_access_jwt(
        "a.b.c", "coldfail.cloudflareaccess.com", "aud-1", ("owner@example.com",)
    ) is None
    # Directly call get_cf_jwks with bad signature payload to trigger fetch path twice
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "kid": "k1"}).encode()).decode().rstrip("=")
    pld = base64.urlsafe_b64encode(
        json.dumps(
            {
                "iss": "https://coldfail.cloudflareaccess.com",
                "aud": "aud-1",
                "exp": int(time.time()) + 300,
                "email": "owner@example.com",
            }
        ).encode()
    ).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(b"sig").decode().rstrip("=")
    tok = f"{hdr}.{pld}.{sig}"
    assert await verify_cf_access_jwt(tok, "coldfail.cloudflareaccess.com", "aud-1", ("owner@example.com",)) is None
    assert await verify_cf_access_jwt(tok, "coldfail.cloudflareaccess.com", "aud-1", ("owner@example.com",)) is None
    assert fail_calls == 1

    # 3. Malformed non-integer / boolean exp or nbf returns None cleanly (not TypeError/ValueError)
    for bad_exp in ("not-an-int", True, ["x"], {"v": 1}):
        bad_pld = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "iss": "https://coldfail.cloudflareaccess.com",
                    "aud": "aud-1",
                    "exp": bad_exp,
                    "email": "owner@example.com",
                }
            ).encode()
        ).decode().rstrip("=")
        assert (
            await verify_cf_access_jwt(
                f"{hdr}.{bad_pld}.{sig}",
                "coldfail.cloudflareaccess.com",
                "aud-1",
                ("owner@example.com",),
            )
            is None
        )

    # 4. Spoofed X-Forwarded-Host without proxy context must not bypass Origin check
    app = create_app(cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(app)) as client:
        r_spoof = await client.post(
            "/api/control",
            json={"action": "dhw_push", "value": True},
            headers={
                "Origin": "https://evil.example",
                "X-Forwarded-Host": "evil.example",
            },
        )
        assert r_spoof.status == 403


async def test_nit04_wrong_pin_on_heating_curve_logs_single_audit_entry(sec_env):
    """NIT-04 regression: failed PIN on heating_curve logs rejected_pin once (no duplicate rejected_forbidden)."""
    cfg, db, fake_capi = sec_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.1, "verschiebung": 0.0}},
            headers={"X-Admin-Pin": "0000"},
        )
        assert resp.status == 403

    logs = db.get_recent_audit_logs(limit=10)
    assert len(logs) == 1
    assert logs[0]["status"] == "rejected_pin"


def test_maj18_rs256_cryptography_verification_and_weak_key_rejection():
    """MAJ-18 regression: cryptography RSA verifier accepts valid 2048-bit signatures and rejects weak keys."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from pwa_heizung.auth import _verify_rs256_pkcs1_v15

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    msg = b"header.payload"
    sig = priv.sign(msg, padding.PKCS1v15(), hashes.SHA256())

    assert _verify_rs256_pkcs1_v15(msg, sig, pub_nums.n, pub_nums.e) is True
    assert _verify_rs256_pkcs1_v15(msg + b"tampered", sig, pub_nums.n, pub_nums.e) is False
    # Weak RSA modulus (<1024 bits) and trivial exponent must fail closed
    assert _verify_rs256_pkcs1_v15(msg, sig, (1 << 512) - 1, 65537) is False
    assert _verify_rs256_pkcs1_v15(msg, sig, pub_nums.n, 1) is False



