"""Tests for HTTP Micro-API, /api/health contract, Two-Tier security, and bounds validation."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import time
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
import pytest

from pwa_heizung.app import _JWKS_CACHE, create_app
from pwa_heizung.capi import (
    CapiError,
    CapiReadbackMismatchError,
    DecodedFrame,
    WriteVerificationResult,
)
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB


class FakeCanApiClient:
    def __init__(self):
        self.writes: list[tuple[str, float, str | None]] = []
        self.group_reads: list[list[str]] = []
        self.fail_mode: str | None = None
        self.mock_registers: dict[str, float] = {
            "hk1_raumsoll_komfort": 23.0,
            "hk1_raumsoll_normal": 21.0,
            "hk1_raumsoll_absenk": 18.0,
            "hk1_vorlaufsoll_normal": 60.0,
            "hk1_vorlaufist": 34.2,
            "ww_soll_normal": 55.0,
            "ww_soll_aktuell": 55.0,
            "ww_status": 72.0,
        }

    async def read_parameters(self, params):
        keys = [p.key for p in params]
        self.group_reads.append(keys)
        result = {}
        for p in params:
            val = self.mock_registers.get(p.key)
            if val is not None:
                result[p.key] = DecodedFrame(
                    cm=2,
                    mi=p.mi,
                    mx=p.mx,
                    ox=p.ox,
                    os=p.os,
                    vs=p.vs,
                    raw_hex="0000",
                    raw_int=int(round(val / p.scale)),
                    decoded=val,
                )
        return result

    async def write_parameter(self, param, value: float, raw_hex_override: str | None = None):
        if self.fail_mode == "capi_error":
            raise CapiError("Simulated CMD_ERROR (0x05)")
        if self.fail_mode == "mismatch":
            raise CapiReadbackMismatchError("Simulated mismatch", actual_value=20.0)
        self.writes.append((param.key, value, raw_hex_override))
        self.mock_registers[param.key] = value
        raw_hex = raw_hex_override or "00d7"
        return WriteVerificationResult(
            param_key=param.key,
            requested_value=value,
            sent_raw_hex=raw_hex,
            verified_raw_hex=raw_hex,
            verified_decoded=value,
            latency_ms=42,
        )


@pytest.fixture
def setup_test_env(tmp_path: Path):
    db = TelemetryDB(tmp_path / "test_api.db")
    db.init_schema()
    now_ts = int(time.time())
    db.insert_telemetry(
        {
            "timestamp": now_ts - 20,
            "vorlauf_temp": 44.0,
            "ruecklauf_temp": 34.5,
            "hk1_vorlauf_temp": 33.6,
            "hk1_vorlauf_soll": 33.6,
            "hk1_raum_soll": 21.0,
            "hk1_raum_ist": None,
            "warmwasser_temp": 54.9,
            "warmwasser_soll": 55.0,
            "aussen_temp": 12.6,
            "abgas_temp": 28.6,
            "modulation": 0.0,
            "flamme": 0,
            "pumpe_leistung": 25.0,
            "volumenstrom_lh": 253.0,
            "geblaese_rpm": 0,
            "ionisation_ua": None,
            "wasserdruck_bar": 1.64,
            "starts": 22648,
            "betriebsstunden": 18081.0,
            "betriebsstunden_ww": None,
            "waermemenge_kwh": 46.23,
            "waermemenge_heizen_kwh": 35.79,
            "waermemenge_ww_kwh": 10.44,
            "waermeleistung_kw": 0.3,
            "betriebsmodus": 2,
            "ww_push_aktiv": 0,
            "heizkurve_steilheit": 1.11,
            "heizkurve_verschiebung": 0.0,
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
        db_path=tmp_path / "test_api.db",
        admin_email="owner@example.com",
        admin_pin="9876",
        cf_team_domain="example-team.cloudflareaccess.com",
        cf_expected_aud="test-aud-api",
        enable_background_poller=False,
    )
    fake_capi = FakeCanApiClient()
    return cfg, db, fake_capi


_TEST_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TEST_RSA_PUB = _TEST_RSA_KEY.public_key().public_numbers()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_cf_jwt(email: str, *, team_domain: str, aud: str, kid: str = "test-kid-1") -> str:
    now = int(time.time())
    header = {"alg": "RS256", "kid": kid, "typ": "JWT"}
    payload = {
        "email": email,
        "aud": [aud],
        "iss": f"https://{team_domain}",
        "iat": now - 10,
        "exp": now + 300,
    }
    signing_input = (
        f"{_b64url_encode(json.dumps(header).encode())}"
        f".{_b64url_encode(json.dumps(payload).encode())}"
    ).encode("ascii")
    sig = _TEST_RSA_KEY.sign(signing_input, asym_padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode('ascii')}.{_b64url_encode(sig)}"


async def test_health_endpoint_ok_and_degraded(setup_test_env):
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/health")
        assert resp.status == 200
        data = await resp.json()
        assert data["status"] == "ok"
        assert data["boiler_online"] is True
        assert data["fault_code"] == 0
        assert data["water_pressure_bar"] == 1.64
        assert data["db_ok"] is True

        # Insert a faulted telemetry snapshot -> HTTP 503
        db.insert_telemetry(
            {
                "timestamp": int(time.time()),
                "vorlauf_temp": 44.0,
                "ruecklauf_temp": 34.5,
                "wasserdruck_bar": 0.85,
                "fehlercode": 21,
            }
        )
        resp2 = await client.get("/api/health")
        assert resp2.status == 503
        data2 = await resp2.json()
        assert data2["status"] == "error"
        assert data2["fault_code"] == 21


async def test_two_tier_security_and_bounds_validation(
    setup_test_env, monkeypatch: pytest.MonkeyPatch
):
    cfg, db, fake_capi = setup_test_env
    _JWKS_CACHE.clear()
    monkeypatch.setattr(
        "pwa_heizung.auth._fetch_cf_jwks_sync",
        lambda _url: {"test-kid-1": (_TEST_RSA_PUB.n, _TEST_RSA_PUB.e)},
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. Raw hex injection attempt -> 400 Bad Request
        r_raw = await client.post("/api/control", json={"action": "raw_vg", "vg": "030200253a02000200ff"})
        assert r_raw.status == 400

        # 2. Out-of-bounds room temperature (29.0 °C > 25.0 °C max) -> 400 Bad Request
        r_oob = await client.post("/api/control", json={"action": "room_temp", "value": 29.0})
        assert r_oob.status == 400

        # 3. Non-0.5 °C increment (21.3 °C) -> 400 Bad Request
        r_step = await client.post("/api/control", json={"action": "room_temp", "value": 21.3})
        assert r_step.status == 400

        # 4. Standard household action (room_temp = 21.5 °C) succeeds without admin PIN
        r_ok = await client.post("/api/control", json={"action": "room_temp", "value": 21.5})
        assert r_ok.status == 200
        body_ok = await r_ok.json()
        assert body_ok["status"] == "ok"
        assert body_ok["verified_value"] == 21.5

        # 5. Standard household action (dhw_push) succeeds
        r_dhw = await client.post("/api/control", json={"action": "dhw_push", "value": True})
        assert r_dhw.status == 200

        # 6. Admin-restricted action (heating_curve) WITHOUT Admin PIN or CF header -> 403 Forbidden
        r_forbid = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.05, "verschiebung": 0.0}},
        )
        assert r_forbid.status == 403

        # 7. Admin-restricted action WITH wrong PIN -> 403 Forbidden
        r_badpin = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.05, "verschiebung": 0.0}},
            headers={"X-Admin-Pin": "0000"},
        )
        assert r_badpin.status == 403

        # 8. Admin-restricted action WITH valid X-Admin-Pin -> 200 OK
        r_admin_pin = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.05, "verschiebung": 0.0}},
            headers={"X-Admin-Pin": "9876"},
        )
        assert r_admin_pin.status == 200

        # 9. SEC-05: Unverified Cf-Access-Authenticated-User-Email in LAN mode is ignored -> 403 Forbidden
        r_admin_cf_lan = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.10, "verschiebung": 0.5}},
            headers={"Cf-Access-Authenticated-User-Email": "owner@example.com"},
        )
        assert r_admin_cf_lan.status == 403

        # 9b. Spoofed Cf-Connecting-Ip + email header WITHOUT JWT fails closed -> 401
        r_spoof_cf = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.10, "verschiebung": 0.5}},
            headers={
                "Cf-Connecting-Ip": "198.51.100.1",
                "Cf-Access-Authenticated-User-Email": "owner@example.com",
            },
        )
        assert r_spoof_cf.status == 401

        # 9c. When traversing Cloudflare Access with verified JWT, authorized owner email -> 200 OK
        owner_jwt = _sign_cf_jwt(
            "owner@example.com",
            team_domain=cfg.cf_team_domain,
            aud=cfg.cf_expected_aud,
        )
        r_admin_cf = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.10, "verschiebung": 0.5}},
            headers={
                "Cf-Connecting-Ip": "198.51.100.1",
                "Cf-Access-Jwt-Assertion": owner_jwt,
                "Cf-Access-Authenticated-User-Email": "owner@example.com",
            },
        )
        assert r_admin_cf.status == 200

        # 10. Rollback without admin -> 403, with admin -> 200 OK
        r_rb_deny = await client.post("/api/rollback", json={"param_key": "hk1_raumsoll_normal"})
        assert r_rb_deny.status == 403

        r_rb_ok = await client.post(
            "/api/rollback",
            json={"param_key": "hk1_raumsoll_normal"},
            headers={"X-Admin-Pin": "9876"},
        )
        assert r_rb_ok.status == 200
        rb_body = await r_rb_ok.json()
        assert rb_body["status"] == "ok"
        assert "hk1_raumsoll_normal" in rb_body["restored"]

        # 11. Test CAPI Error (HTTP 422) and Read-back Mismatch (HTTP 409)
        fake_capi.fail_mode = "capi_error"
        r_err = await client.post("/api/control", json={"action": "room_temp", "value": 21.0})
        assert r_err.status == 422

        fake_capi.fail_mode = "mismatch"
        r_mis = await client.post("/api/control", json={"action": "room_temp", "value": 21.0})
        assert r_mis.status == 409
        mis_body = await r_mis.json()
        assert mis_body["actual_value"] == 20.0
        fake_capi.fail_mode = None

        # 12. Test /api/live, /api/history, /api/energy, /api/diagnostics, /api/export
        r_live = await client.get("/api/live")
        assert r_live.status == 200
        live_json = await r_live.json()
        assert live_json["kpis"]["condensing_active"] is True
        assert live_json["kpis"]["spread_k"] == 9.5

        r_hist = await client.get("/api/history?range=24h")
        assert r_hist.status == 200
        hist_json = await r_hist.json()
        assert len(hist_json["timestamps"]) == 1

        r_hist_bad = await client.get("/api/history?range=bogus")
        assert r_hist_bad.status == 400

        r_energy = await client.get("/api/energy")
        assert r_energy.status == 200

        r_diag = await client.get("/api/diagnostics")
        assert r_diag.status == 200
        diag_json = await r_diag.json()
        assert len(diag_json["audit_logs"]) >= 5
        plant = diag_json["plant_info"]
        assert plant["model"] == "Weishaupt WTC-GW 15-B (Ausführung W)"
        assert plant["serial_number"] == "00000000"
        assert plant["manufacture_year"] == "2022"
        assert plant["last_maintenance"]["kit_article"] == "48301100422"
        assert plant["maintenance_protocol"]["water_quality"]["after"] == "10 µS/cm"
        assert plant["maintenance_protocol"]["gas_pressure"]["value"] == "25.0 mbar"
        assert plant["maintenance_protocol"]["anode_test"]["value"] == "> 0.3 mA"

        r_csv = await client.get("/api/export?format=csv")
        assert r_csv.status == 200
        assert "vorlauf_temp" in await r_csv.text()


_EXPECTED_JS_MODULES: tuple[str, ...] = (
    "/assets/js/analytics.js",
    "/assets/js/curve.js",
    "/assets/js/dialogs.js",
    "/assets/js/help.js",
    "/assets/js/hydraulics.js",
    "/assets/js/live.js",
    "/assets/js/push.js",
    "/assets/js/schedule.js",
    "/assets/js/state.js",
    "/assets/js/theme.js",
)


async def test_pwa_static_assets_and_offline_self_containment(setup_test_env):
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_index = await client.get("/")
        assert r_index.status == 200
        assert "Content-Security-Policy" in r_index.headers
        html = await r_index.text()

        # AC-5: Zero external CDN references
        assert "cdn.tailwindcss.com" not in html
        assert "fonts.googleapis.com" not in html
        assert "lh3.googleusercontent.com" not in html

        # AC-5: Simplified to HK1 only (no HK2!)
        assert "Heizkreis 1" in html
        assert "HK2" not in html
        assert "uplot-scrub-bar" in html
        assert "wem-scrub-bar" in html

        r_js = await client.get("/assets/js/analytics.js")
        js_text = await r_js.text()
        assert "bindUplotTouchScrubber" in js_text
        assert "setPointerCapture" in js_text

        repo_js_dir = Path(__file__).resolve().parent.parent / "client" / "assets" / "js"
        assert (
            tuple(f"/assets/js/{p.name}" for p in sorted(repo_js_dir.glob("*.js")))
            == _EXPECTED_JS_MODULES
        )
        assert len(_EXPECTED_JS_MODULES) == 10
        assert "/assets/js/hydraulics.js" in _EXPECTED_JS_MODULES

        # Check manifest, service worker, local CSS, local JS modules, local uPlot
        for path in (
            "/manifest.json",
            "/service-worker.js",
            "/assets/app.css",
            "/assets/app.js",
            "/assets/theme-init.js",
            *_EXPECTED_JS_MODULES,
            "/assets/vendor/uPlot.iife.min.js",
            "/assets/vendor/uPlot.min.css",
            "/assets/icons/weishaupt-flame.svg",
            "/assets/icons/apple-touch-icon.png",
            "/assets/icons/icon-192.png",
            "/assets/icons/icon-512.png",
            "/assets/icons/favicon-32x32.png",
        ):
            r = await client.get(path)
            assert r.status == 200, f"Failed to load static asset {path}"


def test_container_hardening_and_compose_spec():
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")

    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "cap_drop:" in compose and "ALL" in compose
    assert "no-new-privileges:true" in compose
    assert "read_only: true" in compose
    assert "pids_limit: 100" in compose
    assert "127.0.0.1:3000:3000" in compose
    assert "docker.sock" not in compose
    for env_key in (
        "VAPID_PRIVATE_KEY",
        "VAPID_SUBJECT",
        "ALERT_DEBOUNCE_SECONDS",
        "SCHEDULE_TZ",
        "NOMINAL_POWER_KW",
        "MIN_POWER_KW",
        "ENABLE_BACKGROUND_POLLER",
    ):
        assert f"{env_key}:" in compose


async def test_cf_access_blocks_anonymous_and_unlisted_users(
    setup_test_env, monkeypatch: pytest.MonkeyPatch
):
    cfg, db, fake_capi = setup_test_env
    _JWKS_CACHE.clear()
    monkeypatch.setattr(
        "pwa_heizung.auth._fetch_cf_jwks_sync",
        lambda _url: {"test-kid-1": (_TEST_RSA_PUB.n, _TEST_RSA_PUB.e)},
    )
    strict_cfg = AppConfig(
        db_path=cfg.db_path,
        static_dir=cfg.static_dir,
        admin_email="owner@example.com",
        allowed_emails=("owner@example.com", "member@example.com"),
        admin_pin="11",
        cf_team_domain="example-team.cloudflareaccess.com",
        cf_expected_aud="test-aud-strict",
        require_cf_access=True,
        enable_background_poller=False,
    )
    app = create_app(strict_cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. Anonymous request to / and /api/live -> 401 Unauthorized
        r_anon_root = await client.get("/")
        assert r_anon_root.status == 401

        r_anon_live = await client.get("/api/live")
        assert r_anon_live.status == 401

        # 2. Internal Docker / proxy_net health check (no Cf-Connecting-Ip) -> allowed (200/503)
        r_internal_health = await client.get("/api/health")
        assert r_internal_health.status in (200, 503)

        # 3. External Cloudflare request to /api/health without auth -> 401 Unauthorized
        r_ext_health = await client.get(
            "/api/health",
            headers={"Cf-Connecting-Ip": "203.0.113.10"},
        )
        assert r_ext_health.status == 401

        # 3b. Header-only request without JWT -> 401 Unauthorized (never trust unverified headers)
        r_hdr_only = await client.get(
            "/api/live",
            headers={"Cf-Access-Authenticated-User-Email": "owner@example.com"},
        )
        assert r_hdr_only.status == 401

        # 4. Non-allowlisted email JWT -> 403 Forbidden
        stranger_jwt = _sign_cf_jwt(
            "stranger@example.com",
            team_domain=strict_cfg.cf_team_domain,
            aud=strict_cfg.cf_expected_aud,
        )
        r_stranger = await client.get(
            "/api/live",
            headers={"Cf-Access-Jwt-Assertion": stranger_jwt},
        )
        assert r_stranger.status == 403

        # 5. Allowlisted household member JWT -> 200 OK (non-admin)
        member_jwt = _sign_cf_jwt(
            "member@example.com",
            team_domain=strict_cfg.cf_team_domain,
            aud=strict_cfg.cf_expected_aud,
        )
        r_household = await client.get(
            "/api/live",
            headers={"Cf-Access-Jwt-Assertion": member_jwt},
        )
        assert r_household.status == 200
        hh_data = await r_household.json()
        assert hh_data["auth"]["actor"] == "member@example.com"
        assert hh_data["auth"]["is_admin"] is False

        # 6. Allowlisted owner JWT -> 200 OK (admin)
        owner_jwt = _sign_cf_jwt(
            "owner@example.com",
            team_domain=strict_cfg.cf_team_domain,
            aud=strict_cfg.cf_expected_aud,
        )
        r_owner = await client.get(
            "/api/live",
            headers={"Cf-Access-Jwt-Assertion": owner_jwt},
        )
        assert r_owner.status == 200
        owner_data = await r_owner.json()
        assert owner_data["auth"]["actor"] == "owner@example.com"
        assert owner_data["auth"]["is_admin"] is True


async def test_control_write_executes_group_read_and_updates_live_state_immediately(setup_test_env):
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # Initial state is mode 2 ("auto"), room target 21.0 °C
        r_init = await client.get("/api/live")
        init_live = await r_init.json()
        assert init_live["hk1"]["mode_slug"] == "auto"
        assert init_live["hk1"]["raumsoll_aktuell"] == 21.0

        # 1. Switch HK1 operating mode to "komfort" (code 6)
        r_mode = await client.post("/api/control", json={"action": "mode", "value": "komfort"})
        assert r_mode.status == 200
        mode_resp = await r_mode.json()
        assert mode_resp["message"] == "Heizkreis 1 auf „Komfort“ umgestellt"
        assert "ACK" not in mode_resp["message"]
        # Functional group read was executed for HK1 mode parameters
        assert any("hk1_betriebsart_vorgabe" in g and "hk1_raumsoll_komfort" in g for g in fake_capi.group_reads)
        # Response already carries updated live snapshot
        assert mode_resp["live"]["hk1"]["mode_slug"] == "komfort"
        assert mode_resp["live"]["hk1"]["status_label"] == "Komfort"
        assert mode_resp["live"]["hk1"]["raumsoll_aktuell"] == 23.0

        # Immediate subsequent GET /api/live without waiting for 60s poll reflects the new mode!
        r_live_after = await client.get("/api/live")
        live_after = await r_live_after.json()
        assert live_after["hk1"]["mode_slug"] == "komfort"
        assert live_after["hk1"]["status_label"] == "Komfort"
        assert live_after["hk1"]["raumsoll_aktuell"] == 23.0

        # 2. Change room target temperature for Komfort mode to 22.5 °C
        r_temp = await client.post(
            "/api/control",
            json={"action": "room_temp", "mode": "komfort", "value": 22.5},
        )
        assert r_temp.status == 200
        temp_resp = await r_temp.json()
        assert temp_resp["message"] == "Raum-Solltemperatur (Komfort) auf 22,5 °C eingestellt"
        assert temp_resp["live"]["hk1"]["raumsoll_komfort"] == 22.5
        assert temp_resp["live"]["hk1"]["raumsoll_aktuell"] == 22.5

        # 3. Trigger DHW Push (1x Warmwasser)
        r_ww = await client.post("/api/control", json={"action": "dhw_push", "value": True})
        assert r_ww.status == 200
        ww_resp = await r_ww.json()
        assert ww_resp["message"] == "Warmwasser-Einmalladung wurde gestartet"
        assert ww_resp["live"]["ww"]["push_active"] == 1
        assert ww_resp["live"]["telemetry"]["ww_push_aktiv"] == 1


async def test_kpis_include_weichen_effizienz_metrics(setup_test_env):
    cfg, db, fake_capi = setup_test_env
    # Seed telemetry row with active burner (wtc_brennerphase=3), kessel=36.7, hk1=35.3 -> delta_weiche = 1.4 K (optimal)
    now_ts = int(time.time())
    db.insert_telemetry(
        {
            "timestamp": now_ts - 5,
            "vorlauf_temp": 36.7,
            "ruecklauf_temp": 30.9,
            "hk1_vorlauf_temp": 35.3,
            "wtc_kesseltemperatur": 36.7,
            "wtc_brennerphase": 3,
            "wasserdruck_bar": 1.6,
            "fehlercode": 0,
        }
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/live")
        assert r.status == 200
        live = await r.json()
        kpis = live["kpis"]
        assert "delta_weiche_k" in kpis
        assert "weiche_status" in kpis
        assert "weiche_label" in kpis
        assert kpis["delta_weiche_k"] == 1.4
        assert kpis["weiche_status"] == "optimal"
        assert "Gleichgewicht" in kpis["weiche_label"] or "Optimal" in kpis["weiche_label"]


async def test_frontend_hydration_and_lifecycle_enhancements(setup_test_env):
    """Verify that frontend scripts include pressure marker/hydraulics inspector hydration, uPlot lifecycle management, and offline/visibility handling."""
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        js_chunks = []
        for js_path in (
            "/assets/app.js",
            "/assets/js/state.js",
            "/assets/js/live.js",
            "/assets/js/hydraulics.js",
            "/assets/js/analytics.js",
        ):
            r_js = await client.get(js_path)
            assert r_js.status == 200
            js_chunks.append(await r_js.text())
        js = "\n".join(js_chunks)

        # Hydration fixes
        assert "dash-pressure-marker" in js
        assert "dash-pressure-status" in js
        assert "hyd-inspector" in js
        assert "FlameDot" not in js
        assert "FlamePing" not in js
        assert "dash-condensing-badge" in js

        # uPlot lifecycle & ResizeObserver
        assert "setupUplotResizeObserver" in js
        assert "uplotResizeObs" in js
        assert "state.uplotInstance.destroy()" in js

        # Offline & visibility handling
        assert "setHeaderOffline" in js
        assert "visibilitychange" in js
        assert "window.addEventListener(\"online\"" in js
        assert "window.addEventListener(\"offline\"" in js

        # Auto mode preset resolution
        assert "activeStatusLabel" in js
        assert "status.includes(\"komfort\")" in js

        # Service worker cache bump
        r_sw = await client.get("/service-worker.js")
        assert r_sw.status == 200
        sw = await r_sw.text()
        assert "pwa-heizung-v" in sw

        # HTML accessibility & HIG touch targets
        r_html = await client.get("/")
        assert r_html.status == 200
        html = await r_html.text()
        assert "dash-pressure-bar" in html
        assert "dash-pressure-marker" in html
        assert "hyd-inspector" in html
        assert 'data-range="24h"' in html
        assert re.search(
            r'<button\b(?=[^>]*\bdata-range="24h")(?=[^>]*\bclass="[^"]*\bhorizon-pill\b)(?=[^>]*\bclass="[^"]*\bseg-btn\b)[^>]*>',
            html,
        )
        assert 'data-energy-granularity="month"' in html
        assert re.search(
            r'<button\b(?=[^>]*\bdata-energy-granularity="month")(?=[^>]*\bclass="[^"]*\benergy-gran-pill\b)(?=[^>]*\bclass="[^"]*\bseg-btn\b)[^>]*>',
            html,
        )


async def test_contextual_help_triggers_and_pressure_calibration(setup_test_env):
    """Verify AC-1..AC-5: 12 contextual ? help buttons, 0 on Außentemperatur, help dialog, and 1.50-1.85 bar pressure calibration."""
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    expected_topics = {
        "modulation",
        "hk1_control",
        "warmwasser",
        "hydraulik_spreizung",
        "anlagendruck",
        "umwaelzpumpe",
        "heizkennlinie",
        "hk1_baseline",
        "uplot_verlauf",
        "taktung_kpis",
        "heiz_effizienz_index",
        "waermemengen_archiv",
        "diagnose_system",
    }

    async with TestClient(TestServer(app)) as client:
        # 1. Verify HTML has all 13 help buttons and 1.50–1.85 bar label
        r_html = await client.get("/")
        assert r_html.status == 200
        html = await r_html.text()

        found_topics = re.findall(r'data-help-topic="([a-z0-9_]+)"', html)
        assert len(found_topics) == len(expected_topics), (
            f"Expected {len(expected_topics)} help buttons, got {len(found_topics)}: {found_topics}"
        )
        assert set(found_topics) == expected_topics

        # AC-2: Verify Außentemperatur block (#widget-outdoor) has no help button
        outdoor_start = html.index('id="widget-outdoor"')
        outdoor_end = html.index("</article>", outdoor_start)
        outdoor_card_slice = html[outdoor_start:outdoor_end]
        assert "Außentemperatur (Witterungsfühler)" in outdoor_card_slice
        assert "data-help-topic" not in outdoor_card_slice

        # AC-3: Verify reusable <dialog id="help-topic-dialog" closedby="any"> exists and no inline onclick is used
        assert 'id="help-topic-dialog"' in html
        assert 'closedby="any"' in html
        assert "onclick=" not in html.lower()
        assert "1,50–1,85 bar" in html

        # 2. Verify JS contains HELP_TOPICS catalog for all active topics and updated 1.50-1.85 bar logic
        r_help_js = await client.get("/assets/js/help.js")
        r_live_js = await client.get("/assets/js/live.js")
        assert r_help_js.status == 200 and r_live_js.status == 200
        js = (await r_help_js.text()) + "\n" + (await r_live_js.text())
        assert "HELP_TOPICS" in js
        for topic_id in expected_topics:
            assert f"{topic_id}:" in js or f'"{topic_id}":' in js
        assert ("1.50" in js or "1,50" in js) and ("1.85" in js or "1,85" in js)
        assert "pressure_guard" in js and "water_pressure_status" in js

        # 3. AC-4: Verify backend pressure classification across calibrated 4-level thresholds & /api/health contract
        boundary_cases = [
            (0.80, "critical_low", 503),
            (1.60, "optimal", 200),
            (0.95, "low", 200),
            (1.15, "low", 200),
            (1.18, "critical_low", 503),
            (1.20, "low", 200),
            (1.25, "low", 200),
            (1.35, "low", 200),
            (1.40, "low", 200),
            (1.49, "low", 200),
            (1.50, "optimal", 200),
            (1.63, "optimal", 200),
            (1.85, "optimal", 200),
            (1.86, "tolerance", 200),
            (2.10, "tolerance", 200),
            (2.15, "elevated", 200),
            (2.35, "elevated", 200),
            (2.40, "critical_high", 503),
        ]
        con = db.connect()
        con.execute("DELETE FROM telemetry;")
        con.commit()
        base_ts = int(time.time()) - len(boundary_cases) - 5
        for idx, (bar_val, expected_status, expected_health_code) in enumerate(boundary_cases):
            db.insert_telemetry(
                {
                    "timestamp": base_ts + idx + 1,
                    "vorlauf_temp": 40.0,
                    "ruecklauf_temp": 32.0,
                    "wasserdruck_bar": bar_val,
                    "fehlercode": 0,
                }
            )
            r_live = await client.get("/api/live")
            assert r_live.status == 200
            live = await r_live.json()
            assert live["kpis"]["water_pressure_status"] == expected_status, (
                f"Pressure {bar_val} bar expected {expected_status}, got {live['kpis'].get('water_pressure_status')}"
            )
            assert live["kpis"]["water_pressure_optimal_range"] == "1.50–1.85 bar"

            r_health = await client.get("/api/health")
            assert r_health.status == expected_health_code, (
                f"Health check at {bar_val} bar expected HTTP {expected_health_code}, got {r_health.status}"
            )

        # 4. Verify system_status and alert acknowledgement / mute flow
        now_ts = int(time.time())
        db.insert_telemetry(
            {
                "timestamp": now_ts,
                "vorlauf_temp": 38.0,
                "ruecklauf_temp": 32.0,
                "wasserdruck_bar": 1.64,
                "sg_fehlerblock_hex": "ffff010300010700",  # W1 active
                "fehlercode": 0,
            }
        )
        r_live_w1 = await client.get("/api/live")
        assert r_live_w1.status == 200
        live_w1 = await r_live_w1.json()
        assert live_w1["system_status"]["severity"] == "warning"
        assert live_w1["system_status"]["code"] == "W1"
        assert live_w1["system_status"]["is_muted"] is False
        assert live_w1["system_status"]["can_mute"] is True

        # Acknowledge / mute W1
        r_ack = await client.post(
            "/api/alerts/ack",
            json={"code": "W1", "action": "ack"},
            headers={"Content-Type": "application/json"},
        )
        assert r_ack.status == 200
        ack_data = await r_ack.json()
        assert ack_data["ok"] is True
        assert "W1" in ack_data["acknowledged_alerts"]

        # Live payload now marks W1 as is_muted = True
        r_live_muted = await client.get("/api/live")
        live_muted = await r_live_muted.json()
        assert live_muted["system_status"]["is_muted"] is True
        assert "quittiert" in live_muted["system_status"]["title"]


async def test_analytics_mobile_touch_and_scroll_optimization(setup_test_env):
    """Verify iOS touch optimization: no chart-scrub-surface on bars, no nested max-h scrollbars,
    pan-y touch action, toggle button for >12 items, and asset v37 cache buster."""
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_html = await client.get("/")
        assert r_html.status == 200
        html = await r_html.text()

        # 1. Natural touch scrolling: no chart-scrub-surface on wem-yearly-bars
        assert 'id="wem-yearly-bars"' in html
        assert 'class="chart-scrub-surface flex flex-col gap-2' not in html
        assert "Balken oder Zeile antippen für Details" in html

        # 2. Nested scrollbars removed: no max-h-[260px] or max-h-[280px]
        assert "max-h-[260px]" not in html
        assert "max-h-[280px]" not in html

        # 3. Archive toggle button and hint present
        assert 'id="btn-toggle-energy-archive"' in html
        assert 'id="wem-archive-toggle-wrap"' in html
        assert 'id="wem-archive-hint"' in html

        # 4. Cache-buster in HTML
        assert "/assets/app.css?v=37" in html
        assert "/assets/theme-init.js?v=37" in html
        assert "/assets/app.js?v=37" in html

        # 5. CSS pan-y on uPlot surface
        r_css = await client.get("/assets/app.css")
        assert r_css.status == 200
        css = await r_css.text()
        assert re.search(
            r"(?:\.uplot-surface|#uplot-container)\s+\.u-over[^{]*\{[^}]*(?<![-\w])touch-action:\s*pan-y\b",
            css,
        )

        # 6. JS touchmove vertical scroll & click handling
        r_js = await client.get("/assets/app.js")
        r_ana = await client.get("/assets/js/analytics.js")
        assert r_js.status == 200 and r_ana.status == 200
        js = (await r_js.text()) + "\n" + (await r_ana.text())
        assert "Math.abs(dy) > Math.abs(dx)" in js
        assert "btn-toggle-energy-archive" in js
        assert "energyArchiveExpanded" in js
        assert "wrap.onclick" in js
        assert "highlightEnergyIdx" in js
        assert "wem-archive-hint" in js

        # 7. Service worker cache v37
        r_sw = await client.get("/service-worker.js")
        assert r_sw.status == 200
        sw = await r_sw.text()
        assert '"pwa-heizung-v37"' in sw
        for asset_path in (
            "/assets/app.css?v=37",
            "/assets/app.js?v=37",
            "/assets/theme-init.js?v=37",
            *(f"{module_path}?v=37" for module_path in _EXPECTED_JS_MODULES),
        ):
            assert asset_path in sw, f"Missing {asset_path} in service-worker.js"


async def test_maj06_sentinel_readback_returns_409_not_500(setup_test_env):
    """MAJ-06 regression: CapiReadbackMismatchError with actual_value=None returns HTTP 409 (not 500)."""
    cfg, db, fake_capi = setup_test_env

    async def sentinel_write(param, value: float, raw_hex_override: str | None = None):
        raise CapiReadbackMismatchError("Read-back sentinel (0x8000)", actual_value=None)

    fake_capi.write_parameter = sentinel_write
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/control", json={"action": "room_temp", "value": 21.5})
        assert resp.status == 409
        body = await resp.json()
        assert body["actual_value"] is None


async def test_maj07_mode_switch_maps_vorgabe_to_aktuell_without_enum_collision(setup_test_env):
    """MAJ-07 regression: mode fallback for hk1_betriebsart_aktuell must map Vorgabe->Aktuell enums."""
    cfg, db, fake_capi = setup_test_env
    # Simulate boiler returning 0.0 for hk1_betriebsart_aktuell right after switching mode
    fake_capi.mock_registers["hk1_betriebsart_aktuell"] = 0.0
    app = create_app(cfg, db=db, capi_client=fake_capi)

    expected_map = [
        ("komfort", 12, "Komfort"),
        ("normal", 11, "Normal"),
        ("absenk", 10, "Absenk"),
        ("standby", 13, "Standby"),
        ("sommer", 9, "Sommer"),
        ("auto", 6, "Zeitprogramm 1"),
    ]
    async with TestClient(TestServer(app)) as client:
        for mode_slug, exp_akt_code, exp_akt_label in expected_map:
            resp = await client.post("/api/control", json={"action": "mode", "value": mode_slug})
            assert resp.status == 200
            data = await resp.json()
            assert data["live"]["hk1"]["active_mode_label"] == exp_akt_label, (
                f"Mode {mode_slug} mapped to wrong active_mode_label: {data['live']['hk1']['active_mode_label']}"
            )
            latest = db.get_latest_telemetry()
            assert latest is not None
            assert latest["hk1_betriebsart_aktuell"] == exp_akt_code


async def test_min03_boiler_online_consistency_and_none_maint_not_overdue(setup_test_env):
    """MIN-03 regression: /api/health, /api/live, /api/diagnostics agree on boiler_online; None maint != W1."""
    cfg, db, fake_capi = setup_test_env
    # Insert fresh telemetry with wtc_zeit_bis_wartung explicitly None
    db.insert_telemetry(
        {
            "timestamp": int(time.time()),
            "vorlauf_temp": 41.0,
            "ruecklauf_temp": 33.0,
            "wasserdruck_bar": 1.64,
            "fehlercode": 0,
            "wtc_zeit_bis_wartung": None,
        }
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. With None maintenance hours (and no W1 fault block), live & diagnostics must report OK (not W1)
        r_live = await client.get("/api/live")
        assert r_live.status == 200
        live_ok = await r_live.json()
        assert live_ok["boiler_online"] is True
        assert live_ok["system_status"]["code"] == "OK"

        r_diag = await client.get("/api/diagnostics")
        assert r_diag.status == 200
        diag_ok = await r_diag.json()
        assert diag_ok["system_status"]["code"] == "OK"

        # 2. Simulate 3 consecutive CAPI failures -> health (503), live, and diagnostics ALL report boiler_online=False
        fake_capi.consecutive_failures = 3
        r_h = await client.get("/api/health")
        assert r_h.status == 503
        r_l = await client.get("/api/live")
        r_d = await client.get("/api/diagnostics")
        assert (await r_h.json())["boiler_online"] is False
        assert (await r_l.json())["boiler_online"] is False
        assert (await r_d.json())["system_status"]["code"] == "OFFLINE"

        # 3. Reset CAPI failures, simulate degraded gateway -> all 3 agree boiler_online=False
        fake_capi.consecutive_failures = 0
        from pwa_heizung.app import COLLECTOR_KEY
        app[COLLECTOR_KEY].gateway_state = "degraded"
        r_h2 = await client.get("/api/health")
        assert r_h2.status == 503
        assert (await r_h2.json())["boiler_online"] is False
        assert (await (await client.get("/api/live")).json())["boiler_online"] is False
        assert (await (await client.get("/api/diagnostics")).json())["system_status"]["code"] == "GATEWAY_DEGRADED"


async def test_min04_room_temp_uses_active_setpoint_when_editing_inactive_preset(setup_test_env):
    """MIN-04 regression: editing absenk while boiler active setpoint is 21.0 keeps hk1_raum_soll at 21.0."""
    cfg, db, fake_capi = setup_test_env
    fake_capi.mock_registers["hk1_raumsoll_aktuell"] = 21.0
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/control",
            json={"action": "room_temp", "preset": "absenk", "value": 17.5},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["verified_value"] == 17.5
        latest = db.get_latest_telemetry()
        assert latest is not None
        assert latest["hk1_raumsoll_absenk"] == 17.5
        assert latest["hk1_raum_soll"] == 21.0


async def test_maj12_rollback_validation_rate_limit_and_partial_capi_error_recovery(setup_test_env):
    """MAJ-12 regression: /api/rollback validates param_key, handles CAPI errors cleanly, and enforces rate limits."""
    cfg, db, fake_capi = setup_test_env
    from pwa_heizung.catalog import get_param

    for pkey, init_val, init_hex in (
        ("hk1_raumsoll_normal", 21.0, "00d2"),
        ("ww_soll_normal", 55.0, "0226"),
    ):
        p = get_param(pkey)
        db.upsert_baseline(
            param_key=p.key,
            capi_mi=p.mi_hex,
            capi_mx=p.mx_hex,
            capi_ox=p.ox_hex,
            capi_os=p.os_hex,
            capi_vs=p.vs_hex,
            raw_hex=init_hex,
            decoded=init_val,
        )

    app = create_app(cfg, db=db, capi_client=fake_capi)
    headers = {"X-Admin-Pin": "9876"}

    async with TestClient(TestServer(app)) as client:
        # 1. Invalid param_key types/empty strings must return 400 (not 500 or full rollback)
        for bad_body in (
            {"param_key": []},
            {"param_key": ""},
            {"param_key": "   "},
            {"param_key": 123},
            ["not-a-dict"],
        ):
            r_bad = await client.post("/api/rollback", json=bad_body, headers=headers)
            assert r_bad.status == 400, f"Expected 400 for body {bad_body!r}, got {r_bad.status}"

        # 2. CAPI failure on second baseline item persists the already-restored first item & logs audit
        orig_write = fake_capi.write_parameter
        calls = 0

        async def fail_on_second(param, value, raw_hex_override=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise CapiError("Simulated mid-rollback failure")
            return await orig_write(param, value, raw_hex_override=raw_hex_override)

        fake_capi.write_parameter = fail_on_second
        r_partial = await client.post("/api/rollback", json={}, headers=headers)
        assert r_partial.status == 422
        partial_body = await r_partial.json()
        assert partial_body["restored"] == {"hk1_raumsoll_normal": 21.0}
        audits = db.get_recent_audit_logs(limit=5)
        assert any(a["action"] == "rollback" and a["status"] == "capi_error" for a in audits)

        # 3. Rate limit applies to /api/rollback as well (429 + Retry-After)
        fake_capi.write_parameter = orig_write
        statuses = []
        for _ in range(21):
            r = await client.post(
                "/api/rollback",
                json={"param_key": "hk1_raumsoll_normal"},
                headers=headers,
            )
            statuses.append(r.status)
            if r.status == 429:
                assert "Retry-After" in r.headers
                break
        assert 429 in statuses


async def test_wave3_nit02_ww_temp_removed_and_nit03_allow_pin_flag(
    setup_test_env, monkeypatch: pytest.MonkeyPatch
):
    """NIT-02 removes unused ww_temp control action; NIT-03 exposes auth.allow_pin."""
    cfg, db, fake_capi = setup_test_env
    _JWKS_CACHE.clear()
    monkeypatch.setattr(
        "pwa_heizung.auth._fetch_cf_jwks_sync",
        lambda _url: {"test-kid-1": (_TEST_RSA_PUB.n, _TEST_RSA_PUB.e)},
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)
    cf_headers = {
        "Cf-Connecting-Ip": "198.51.100.10",
        "Cf-Access-Jwt-Assertion": _sign_cf_jwt(
            "member@example.com",
            team_domain=cfg.cf_team_domain,
            aud=cfg.cf_expected_aud,
        ),
    }

    async with TestClient(TestServer(app)) as client:
        # NIT-02: ww_temp is removed cleanly from /api/control
        r_ww = await client.post("/api/control", json={"action": "ww_temp", "value": 52.0})
        assert r_ww.status == 400
        ww_body = await r_ww.json()
        assert "Unsupported action" in ww_body["error"]

        # NIT-03: direct LAN request allows PIN, whereas proxied Cloudflare IP disables PIN dialog
        r_lan = await client.get("/api/live")
        assert r_lan.status == 200
        lan_body = await r_lan.json()
        assert lan_body["auth"]["allow_pin"] is True

        r_cf = await client.get("/api/live", headers=cf_headers)
        assert r_cf.status == 200
        cf_body = await r_cf.json()
        assert cf_body["auth"]["allow_pin"] is False

        r_diag_cf = await client.get("/api/diagnostics", headers=cf_headers)
        assert r_diag_cf.status == 200
        diag_body = await r_diag_cf.json()
        assert diag_body["auth"]["allow_pin"] is False


async def test_dhw_priority_bypass_and_pressure_glitch_context(setup_test_env):
    """Verify DHW priority bypass context and 1.30-1.85 bar WW optimal pressure with 24h P_CRIT_LOW context."""
    cfg, db, fake_capi = setup_test_env
    now_ts = int(time.time())
    # Insert a confirmed 3-sample P_CRIT_LOW drop earlier in the 24h window
    for offset, bar_val in ((3720, 1.05), (3660, 1.08), (3600, 1.10)):
        db.insert_telemetry(
            {
                "timestamp": now_ts - offset,
                "vorlauf_temp": 42.0,
                "ruecklauf_temp": 34.0,
                "hk1_vorlauf_temp": 35.0,
                "wasserdruck_bar": bar_val,
                "fehlercode": 0,
            }
        )
    # Current live sample: DHW charging active (ww_status=3, ww_pumpe=1), kessel=66.5, hk1=33.4, pressure=1.43 bar
    db.insert_telemetry(
        {
            "timestamp": now_ts - 5,
            "vorlauf_temp": 66.5,
            "ruecklauf_temp": 57.1,
            "hk1_vorlauf_temp": 33.4,
            "wtc_kesseltemperatur": 66.5,
            "wtc_brennerphase": 3,
            "ww_status": 3,
            "ww_pumpe": 1,
            "hk1_status": 51,
            "wasserdruck_bar": 1.43,
            "fehlercode": 0,
        }
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_live = await client.get("/api/live")
        assert r_live.status == 200
        live = await r_live.json()
        kpis = live["kpis"]
        assert kpis["dhw_charging_active"] is True
        assert kpis["weiche_status"] == "dhw_bypass"
        assert kpis["weiche_label"] == "WW-Ladebetrieb (Weiche im Bypass)"
        assert kpis["condensing_context"] == "dhw_bypass"
        assert kpis["water_pressure_status"] == "optimal"
        assert live["pressure_guard"]["label"] == "Optimal (WW-Betrieb)"
        assert kpis["water_pressure_optimal_range"] == "1.30–1.85 bar (WW)"
        assert kpis["p_crit_low_24h"] is True
        assert kpis["p_crit_low_count_24h"] >= 1


async def test_api_switching_impulse_health_200_and_severe_drop_503(setup_test_env):
    """Verify /api/health returns 200 ok on 3-Wege-Ventil switching_impulse (>=0.85) and 503 on <0.85."""
    cfg, db, fake_capi = setup_test_env
    now_ts = int(time.time())
    # Previous sample was active DHW charging (WW cooldown active), switch-over sample at 0.97 bar
    db.insert_telemetry(
        {
            "timestamp": now_ts - 65,
            "vorlauf_temp": 67.0,
            "ruecklauf_temp": 58.0,
            "hk1_vorlauf_temp": 31.0,
            "hk1_status": 51,
            "ww_status": 3,
            "ww_pumpe": 1,
            "wasserdruck_bar": 1.43,
            "fehlercode": 0,
        }
    )
    db.insert_telemetry(
        {
            "timestamp": now_ts - 5,
            "vorlauf_temp": 66.8,
            "ruecklauf_temp": 55.0,
            "hk1_vorlauf_temp": 31.1,
            "hk1_status": 80,
            "ww_status": 1,
            "ww_pumpe": 0,
            "wasserdruck_bar": 0.97,
            "fehlercode": 0,
        }
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_live = await client.get("/api/live")
        assert r_live.status == 200
        live = await r_live.json()
        assert live["kpis"]["water_pressure_status"] == "switching_impulse"
        assert live["pressure_guard"]["label"] == "3-Wege-Ventil Schalt-Impuls"
        assert live["system_status"]["code"] == "OK"

        r_health = await client.get("/api/health")
        assert r_health.status == 200
        health = await r_health.json()
        assert health["status"] == "ok"

        # Severe drop < 0.85 bar triggers immediate critical_low and HTTP 503 error
        db.insert_telemetry(
            {
                "timestamp": now_ts,
                "vorlauf_temp": 66.5,
                "ruecklauf_temp": 54.0,
                "hk1_vorlauf_temp": 31.1,
                "hk1_status": 80,
                "ww_status": 1,
                "ww_pumpe": 0,
                "wasserdruck_bar": 0.80,
                "fehlercode": 0,
            }
        )
        r_health_err = await client.get("/api/health")
        assert r_health_err.status == 503
        health_err = await r_health_err.json()
        assert health_err["status"] == "error"


async def test_daily_heat_integral_and_condensing_quote_in_live_kpis(setup_test_env):
    """Verify live KPIs expose daily heat integral (total, hz, ww), WEM divergence, and 24h condensing quotes."""
    cfg, db, fake_capi = setup_test_env
    con = db.connect()
    con.execute("DELETE FROM telemetry;")
    con.commit()

    now_ts = int(time.time())
    # Insert 10 samples (60s apart) of space heating at 6.0 kW with ruecklauf=38.0 °C (<50 °C & <55 °C)
    for i in range(10):
        db.insert_telemetry(
            {
                "timestamp": now_ts - (15 - i) * 60,
                "vorlauf_temp": 44.0,
                "ruecklauf_temp": 38.0,
                "hk1_vorlauf_temp": 43.0,
                "wtc_kesseltemperatur": 44.0,
                "wtc_brennerphase": 3,
                "flamme": 1,
                "modulation": 35.0,
                "waermeleistung_kw": 6.0,
                "ww_status": 1,
                "ww_pumpe": 0,
                "wasserdruck_bar": 1.65,
                "waermemenge_kwh": 100.0,
                "waermemenge_heizen_kwh": 80.0,
                "waermemenge_ww_kwh": 20.0,
                "fehlercode": 0,
            }
        )
    # Insert 5 samples (60s apart) of DHW charging at 12.0 kW with ruecklauf=57.0 °C (excluded from HZ condensing quote)
    for j in range(5):
        db.insert_telemetry(
            {
                "timestamp": now_ts - (5 - j) * 60,
                "vorlauf_temp": 65.0,
                "ruecklauf_temp": 57.0,
                "hk1_vorlauf_temp": 33.0,
                "wtc_kesseltemperatur": 65.0,
                "wtc_brennerphase": 3,
                "flamme": 1,
                "modulation": 75.0,
                "waermeleistung_kw": 12.0,
                "ww_status": 3,
                "ww_pumpe": 1,
                "wasserdruck_bar": 1.65,
                "waermemenge_kwh": 100.1,
                "waermemenge_heizen_kwh": 80.0,
                "waermemenge_ww_kwh": 20.1,
                "fehlercode": 0,
            }
        )

    app = create_app(cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(app)) as client:
        r_live = await client.get("/api/live")
        assert r_live.status == 200
        live = await r_live.json()
        kpis = live["kpis"]
        assert kpis["integral_total_kwh"] is not None and kpis["integral_total_kwh"] > 1.0
        assert kpis["integral_hz_kwh"] is not None and kpis["integral_hz_kwh"] > 0.5
        assert kpis["integral_ww_kwh"] is not None and kpis["integral_ww_kwh"] > 0.5
        assert isinstance(kpis["wem_divergence"], bool)
        assert kpis["condensing_50_pct"] == 100.0
        assert kpis["condensing_55_pct"] == 100.0
        assert kpis["avg_hz_ruecklauf_temp"] == 38.0


async def test_system_events_api_and_diagnostics_snapshot(setup_test_env):
    """Verify POST/GET /api/events and /api/diagnostics system_events with automatic telemetry snapshot."""
    cfg, db, fake_capi = setup_test_env
    now_ts = int(time.time())
    db.insert_telemetry(
        {
            "timestamp": now_ts - 5,
            "vorlauf_temp": 42.0,
            "ruecklauf_temp": 34.0,
            "wasserdruck_bar": 1.72,
            "geblaese_rpm": 1950.0,
            "betriebsstunden": 18120.5,
            "starts": 22700,
            "fehlercode": 0,
        }
    )
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        # 1. Validation errors -> 400
        r_empty = await client.post("/api/events", json={"event_type": "refill", "note": "   "})
        assert r_empty.status == 400
        r_bad_type = await client.post("/api/events", json={"event_type": "invalid_type", "note": "Test"})
        assert r_bad_type.status == 400
        r_long_water = await client.post(
            "/api/events",
            json={"event_type": "refill", "note": "Nachgefüllt", "water_meta": "x" * 85},
        )
        assert r_long_water.status == 400

        # 2. Valid POST /api/events -> 201 Created with automatic telemetry snapshot
        r_post = await client.post(
            "/api/events",
            json={
                "event_type": "refill",
                "note": "Auf 1,72 bar nachgefüllt (VE-Patrone)",
                "water_meta": "0,3 °dH · 18 µS/cm",
            },
        )
        assert r_post.status == 201
        post_data = await r_post.json()
        assert post_data["status"] == "ok"
        ev = post_data["event"]
        assert ev["event_type"] == "refill"
        assert ev["note"] == "Auf 1,72 bar nachgefüllt (VE-Patrone)"
        assert ev["water_meta"] == "0,3 °dH · 18 µS/cm"
        assert ev["pressure_bar"] == 1.72
        assert ev["fan_rpm"] == 1950.0
        assert ev["operating_hours"] == 18120.5
        assert ev["starts"] == 22700

        # 3. GET /api/events returns the recorded event
        r_get = await client.get("/api/events")
        assert r_get.status == 200
        get_data = await r_get.json()
        assert len(get_data["system_events"]) >= 1
        assert get_data["system_events"][0]["id"] == ev["id"]

        # 4. GET /api/diagnostics includes system_events
        r_diag = await client.get("/api/diagnostics")
        assert r_diag.status == 200
        diag_data = await r_diag.json()
        assert "system_events" in diag_data
        assert any(item["id"] == ev["id"] for item in diag_data["system_events"])


async def test_history_includes_volumenstrom_and_spreizung(setup_test_env):
    """Verify GET /api/history?range=24h includes volumenstrom and spreizung arrays."""
    cfg, db, fake_capi = setup_test_env
    app = create_app(cfg, db=db, capi_client=fake_capi)

    async with TestClient(TestServer(app)) as client:
        r_hist = await client.get("/api/history?range=24h")
        assert r_hist.status == 200
        hist = await r_hist.json()
        assert "volumenstrom" in hist
        assert "spreizung" in hist
        assert isinstance(hist["volumenstrom"], list)
        assert isinstance(hist["spreizung"], list)
        assert len(hist["volumenstrom"]) == len(hist["timestamps"])
        assert len(hist["spreizung"]) == len(hist["timestamps"])
        assert hist["volumenstrom"][0] == 253.0
        assert hist["spreizung"][0] == 9.5


async def test_efficiency_endpoint_contract_empty_markers_and_cf_auth(
    setup_test_env, monkeypatch: pytest.MonkeyPatch
):
    """ADR 0006 AC-1: Verify GET /api/efficiency payload contract, Cache-Control: no-store, markers, empty fallback, and CF 401."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    cfg, db, fake_capi = setup_test_env
    conn = db.connect()
    conn.execute("DELETE FROM waermemenge_tag;")
    conn.execute("DELETE FROM telemetry;")
    conn.commit()

    app = create_app(cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(app)) as client:
        # 1. Empty DB fallback -> HTTP 200 with insufficient_baseline and W1 maintenance marker
        r_empty = await client.get("/api/efficiency")
        assert r_empty.status == 200
        assert r_empty.headers.get("Cache-Control") == "no-store"
        empty_data = await r_empty.json()
        assert empty_data["summary"]["status"] == "insufficient_baseline"
        assert empty_data["summary"]["status_label"] == "Aufbau"
        assert empty_data["summary"]["avg_7d_kwh_k"] is None
        assert empty_data["summary"]["avg_30d_kwh_k"] is None
        assert empty_data["summary"]["deviation_pct"] is None
        assert empty_data["daily"] == []
        assert empty_data["months"] == []
        assert any(
            m["datum"] == "2026-01-01" and m["short_label"] == "W1"
            for m in empty_data["markers"]
        )

        # 2. Seed completed heating days and verify full payload contract
        for idx, (d_str, kwh_val, out_t) in enumerate(
            [
                ("2026-10-30", 65.0, 8.0),
                ("2026-10-31", 50.0, 11.0),
                ("2026-11-01", 55.0, 10.0),
                ("2026-11-02", 52.0, 10.6),
                ("2026-11-03", 58.0, 9.4),
                ("2026-11-04", 60.0, 9.0),
                ("2026-11-05", 50.0, 11.0),
                ("2026-11-06", 54.0, 10.2),
            ],
            start=1,
        ):
            conn.execute(
                "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, ?);",
                (d_str, kwh_val, 1000 + idx),
            )
            dt_obj = datetime.strptime(d_str, "%Y-%m-%d")
            ts_noon = int(datetime(dt_obj.year, dt_obj.month, dt_obj.day, 12, 0, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, ?, 21.0);",
                (ts_noon, out_t),
            )
        conn.commit()

        r_eff = await client.get("/api/efficiency")
        assert r_eff.status == 200
        assert r_eff.headers.get("Cache-Control") == "no-store"
        eff = await r_eff.json()
        assert isinstance(eff["generated_at"], int)
        assert isinstance(eff["today_berlin"], str)
        assert isinstance(eff["season_label"], str)
        assert isinstance(eff["season_start"], str)
        assert len(eff["daily"]) == 8
        assert len(eff["months"]) == 2
        assert eff["months"][0]["monat"] == "2026-11"
        assert eff["months"][1]["monat"] == "2026-10"
        assert eff["months"][0]["trend_pct"] is not None
        assert eff["months"][1]["trend_pct"] is None

    # 3. Cloudflare Access strict mode -> HTTP 401 without JWT, HTTP 200 with valid JWT
    _JWKS_CACHE.clear()
    monkeypatch.setattr(
        "pwa_heizung.auth._fetch_cf_jwks_sync",
        lambda _url: {"test-kid-1": (_TEST_RSA_PUB.n, _TEST_RSA_PUB.e)},
    )
    strict_cfg = AppConfig(
        db_path=cfg.db_path,
        static_dir=cfg.static_dir,
        admin_email="owner@example.com",
        allowed_emails=("owner@example.com",),
        admin_pin="9876",
        cf_team_domain="example-team.cloudflareaccess.com",
        cf_expected_aud="test-aud-eff",
        require_cf_access=True,
        enable_background_poller=False,
    )
    strict_app = create_app(strict_cfg, db=db, capi_client=fake_capi)
    async with TestClient(TestServer(strict_app)) as strict_client:
        r_unauth = await strict_client.get("/api/efficiency")
        assert r_unauth.status == 401

        owner_jwt = _sign_cf_jwt(
            "owner@example.com",
            team_domain=strict_cfg.cf_team_domain,
            aud=strict_cfg.cf_expected_aud,
        )
        r_auth = await strict_client.get(
            "/api/efficiency",
            headers={"Cf-Access-Jwt-Assertion": owner_jwt},
        )
        assert r_auth.status == 200


async def test_handle_control_offloads_sqlite_calls_off_event_loop_thread(setup_test_env):
    """Wave 3.1: All synchronous TelemetryDB calls in handle_control() must run via asyncio.to_thread."""
    import threading

    cfg, db, fake_capi = setup_test_env
    loop_thread_id = threading.get_ident()
    db_call_threads: list[tuple[str, int]] = []

    for method_name in (
        "get_baselines",
        "upsert_baseline",
        "get_latest_telemetry",
        "update_latest_telemetry",
        "log_control_audit",
    ):
        original = getattr(db, method_name)

        def _make_wrapper(name: str, fn):
            def _wrapped(*args, **kwargs):
                db_call_threads.append((name, threading.get_ident()))
                return fn(*args, **kwargs)

            return _wrapped

        setattr(db, method_name, _make_wrapper(method_name, original))

    app = create_app(cfg, db=db, capi_client=fake_capi)
    # Only record DB calls executed inside async request handling (exclude sync startup hydration)
    db_call_threads.clear()
    async with TestClient(TestServer(app)) as client:
        # 1. Success path
        r_ok = await client.post("/api/control", json={"action": "room_temp", "value": 21.5})
        assert r_ok.status == 200

        # 2. Forbidden path (heating_curve without admin -> audit log)
        r_forb = await client.post(
            "/api/control",
            json={"action": "heating_curve", "value": {"steilheit": 1.2, "verschiebung": 0.0}},
        )
        assert r_forb.status == 403

        # 3. Readback mismatch error path
        fake_capi.fail_mode = "mismatch"
        r_mis = await client.post("/api/control", json={"action": "room_temp", "value": 22.0})
        assert r_mis.status == 409

        # 4. CAPI error path
        fake_capi.fail_mode = "capi_error"
        r_err = await client.post("/api/control", json={"action": "room_temp", "value": 22.0})
        assert r_err.status == 422

    called_methods = {name for name, _ in db_call_threads}
    assert {
        "get_baselines",
        "upsert_baseline",
        "get_latest_telemetry",
        "update_latest_telemetry",
        "log_control_audit",
    }.issubset(called_methods)
    on_loop_thread = [(name, tid) for name, tid in db_call_threads if tid == loop_thread_id]
    assert on_loop_thread == [], f"Synchronous DB calls ran on event-loop thread: {on_loop_thread}"









