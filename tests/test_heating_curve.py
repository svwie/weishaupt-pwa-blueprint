"""In-memory tests for multi-preset heating curve controls (Komfort, Normal, Absenk)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

from aiohttp.test_utils import make_mocked_request
import pytest

from pwa_heizung.app import COLLECTOR_KEY, create_app
from pwa_heizung.capi import DecodedFrame, WriteVerificationResult
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB


class FakeCollector:
    def __init__(self, sample_row):
        self.sample_row = sample_row
        self.last_raw_snapshot = {
            "wtc_kesseltemperatur": {"decoded": 40.0, "raw_hex": "0190", "cm": 2, "vs": 2},
            "hk1_vorlaufsoll_normal": {"decoded": 60.0, "raw_hex": "0258", "cm": 2, "vs": 2},
            "hk1_raumsoll_normal": {"decoded": 21.0, "raw_hex": "00d2", "cm": 2, "vs": 2},
            "hk1_vorlaufsoll_komfort": {"decoded": 70.0, "raw_hex": "02bc", "cm": 2, "vs": 2},
            "hk1_raumsoll_komfort": {"decoded": 22.5, "raw_hex": "00e1", "cm": 2, "vs": 2},
            "hk1_vorlaufsoll_absenk": {"decoded": 45.0, "raw_hex": "01c2", "cm": 2, "vs": 2},
            "hk1_raumsoll_absenk": {"decoded": 18.5, "raw_hex": "00b9", "cm": 2, "vs": 2},
        }
        self.last_poll_ts = int(time.time())
        self.last_poll_duration_ms = 110
        self.last_fault_info = {"title": "Nominal", "description": "Keine Fehler", "raw_hex": ""}

    async def poll_once(self):
        return self.sample_row


class FakeCanApiClient:
    def __init__(self):
        self.written_params = []

    async def write_parameter(self, param, target_value: float):
        self.written_params.append((param.key, target_value))
        return WriteVerificationResult(
            param_key=param.key,
            requested_value=target_value,
            sent_raw_hex=f"{int(target_value * 10):04x}",
            verified_raw_hex=f"{int(target_value * 10):04x}",
            verified_decoded=float(target_value),
            latency_ms=45,
        )

    async def read_parameters(self, params):
        return {
            p.key: DecodedFrame(
                cm=2,
                mi=p.mi,
                mx=p.mx,
                ox=p.ox,
                os=p.os,
                vs=p.vs,
                raw_hex="0000",
                raw_int=0,
                decoded=60.0 if "vorlauf" in p.key else 21.0,
            )
            for p in params
        }


@pytest.fixture
def test_setup(tmp_path: Path):
    db_path = tmp_path / "telemetry_test.db"
    db = TelemetryDB(db_path)
    db.init_schema()
    now_ts = int(time.time())
    sample_row = {
        "timestamp": now_ts,
        "vorlauf_temp": 40.0,
        "ruecklauf_temp": 32.0,
        "hk1_vorlauf_temp": 38.0,
        "wasserdruck_bar": 1.70,
        "wtc_kesseltemperatur": 40.0,
        "wtc_brennerphase": 3,
        "fehlercode": 0,
        "hk1_raumsoll_normal": 21.0,
        "hk1_vorlaufsoll_normal": 60.0,
        "hk1_raumsoll_komfort": 22.5,
        "hk1_vorlaufsoll_komfort": 70.0,
        "hk1_raumsoll_absenk": 18.5,
        "hk1_vorlaufsoll_absenk": 45.0,
        "heizkurve_steilheit": 0.91,
        "heizkurve_verschiebung": 0.0,
    }
    db.insert_telemetry(sample_row)

    # Pre-populate baselines
    for key, val in [
        ("hk1_raumsoll_normal", 21.0),
        ("hk1_vorlaufsoll_normal", 60.0),
        ("hk1_raumsoll_komfort", 22.5),
        ("hk1_vorlaufsoll_komfort", 70.0),
        ("hk1_raumsoll_absenk", 18.5),
        ("hk1_vorlaufsoll_absenk", 45.0),
    ]:
        db.upsert_baseline(key, 2, 0, 0, 0, 2, f"{int(val*10):04x}", val)

    collector = FakeCollector(sample_row)
    capi = FakeCanApiClient()
    cfg = AppConfig(
        admin_pin="1234",
        allowed_emails=["owner@example.com"],
        require_cf_access=False,
    )
    app = create_app(cfg, db=db, capi_client=capi)
    app[COLLECTOR_KEY] = collector
    return app, capi, db


@pytest.mark.asyncio
async def test_live_payload_includes_all_preset_curves(test_setup):
    """Verify GET /api/live surfaces steilheit and verschiebung for all 3 presets."""
    app, capi, db = test_setup
    req = make_mocked_request("GET", "/api/live", app=app)
    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/live":
            resp = await route.handler(req)
            assert resp.status == 200
            data = json.loads(resp.text)
            hk1 = data["hk1"]
            assert "steilheit_normal" in hk1
            assert "verschiebung_normal" in hk1
            assert "steilheit_komfort" in hk1
            assert "verschiebung_komfort" in hk1
            assert "steilheit_absenk" in hk1
            assert "verschiebung_absenk" in hk1
            assert hk1["steilheit_normal"] == 0.91
            assert hk1["steilheit_komfort"] == 1.07
            assert hk1["steilheit_absenk"] == 0.65
            break
    else:
        pytest.fail("Route /api/live not found")


@pytest.mark.asyncio
async def test_control_heating_curve_preset_komfort(test_setup):
    """Verify POST /api/control with preset=komfort targets hk1_vorlaufsoll_komfort."""
    app, capi, db = test_setup
    body = {
        "action": "heating_curve",
        "preset": "komfort",
        "value": {"steilheit": 1.15, "verschiebung": 1.5},
    }
    payload_bytes = json.dumps(body).encode("utf-8")
    req = make_mocked_request(
        "POST",
        "/api/control",
        headers={
            "Content-Type": "application/json",
            "X-Admin-Pin": "1234",
        },
        payload=payload_bytes,
        app=app,
    )
    # inject json reader
    async def get_json():
        return body
    req.json = get_json

    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/control":
            resp = await route.handler(req)
            assert resp.status == 200
            res_data = json.loads(resp.text)
            assert res_data["status"] == "ok"
            assert "Komfort" in res_data["message"]
            assert capi.written_params[-1][0] == "hk1_vorlaufsoll_komfort"
            # Target flow for 1.15 steepness at 22.5°C effective room target:
            # 22.5 + 1.15 * 36.5^0.8 * 2.5 = 22.5 + 1.15 * 44.37 = 73.5 °C (no double shift)
            assert capi.written_params[-1][1] == 73.5
            break
    else:
        pytest.fail("Route /api/control not found")


@pytest.mark.asyncio
async def test_control_heating_curve_preset_absenk(test_setup):
    """Verify POST /api/control with preset=absenk targets hk1_vorlaufsoll_absenk."""
    app, capi, db = test_setup
    body = {
        "action": "heating_curve",
        "preset": "absenk",
        "value": {"steilheit": 0.70, "verschiebung": -2.5},
    }
    req = make_mocked_request(
        "POST",
        "/api/control",
        headers={
            "Content-Type": "application/json",
            "X-Admin-Pin": "1234",
        },
        app=app,
    )
    async def get_absenk_json():
        return body
    req.json = get_absenk_json

    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/control":
            resp = await route.handler(req)
            assert resp.status == 200
            res_data = json.loads(resp.text)
            assert res_data["status"] == "ok"
            assert "Absenk" in res_data["message"]
            assert capi.written_params[-1][0] == "hk1_vorlaufsoll_absenk"
            break
    else:
        pytest.fail("Route /api/control not found")


@pytest.mark.asyncio
async def test_control_heating_curve_direct_flow_and_bounds(test_setup):
    """Verify direct flow temperature input and bounds enforcement [25.0, 75.0]."""
    app, capi, db = test_setup
    # Valid direct flow 68.0 °C
    body_ok = {
        "action": "heating_curve",
        "preset": "komfort",
        "value": {"vorlauf_soll": 68.0},
    }
    req_ok = make_mocked_request(
        "POST", "/api/control", headers={"Content-Type": "application/json", "X-Admin-Pin": "1234"}, app=app
    )
    async def get_ok_json():
        return body_ok
    req_ok.json = get_ok_json

    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/control":
            resp_ok = await route.handler(req_ok)
            assert resp_ok.status == 200
            assert capi.written_params[-1] == ("hk1_vorlaufsoll_komfort", 68.0)
            break

    # Invalid out-of-bounds direct flow 82.0 °C -> HTTP 400
    body_bad = {
        "action": "heating_curve",
        "preset": "komfort",
        "value": {"vorlauf_soll": 82.0},
    }
    req_bad = make_mocked_request(
        "POST", "/api/control", headers={"Content-Type": "application/json", "X-Admin-Pin": "1234"}, app=app
    )
    async def get_bad_json():
        return body_bad
    req_bad.json = get_bad_json

    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/control":
            resp_bad = await route.handler(req_bad)
            assert resp_bad.status == 400
            data_bad = json.loads(resp_bad.text)
            assert "out of bounds" in data_bad["error"]
            break


@pytest.mark.asyncio
async def test_control_heating_curve_legacy_default_normal(test_setup):
    """Verify legacy payload without preset defaults to normal and updates hk1_vorlaufsoll_normal."""
    app, capi, db = test_setup
    body = {
        "action": "heating_curve",
        "value": {"steilheit": 0.95, "verschiebung": 0.0},
    }
    req = make_mocked_request(
        "POST", "/api/control", headers={"Content-Type": "application/json", "X-Admin-Pin": "1234"}, app=app
    )
    async def get_legacy_json():
        return body
    req.json = get_legacy_json

    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/control":
            resp = await route.handler(req)
            assert resp.status == 200
            res_data = json.loads(resp.text)
            assert res_data["status"] == "ok"
            assert "Normal" in res_data["message"]
            assert capi.written_params[-1][0] == "hk1_vorlaufsoll_normal"
            break
    else:
        pytest.fail("Route /api/control not found")


def test_heating_curve_roundtrip_all_presets():
    """Verify exact roundtrip for Normal, Komfort, and Absenk presets without double offset addition."""
    from pwa_heizung.catalog import compute_curve_from_flow_setpoints, compute_flow_setpoint_from_curve

    presets = [
        # (name, vorlauf, raum, expected_st, expected_vs, expected_roundtrip_flow)
        ("normal", 60.0, 21.0, 0.91, 0.0, 60.0),
        ("komfort", 64.0, 22.5, 0.93, 1.5, 64.0),
        ("absenk", 45.0, 18.5, 0.65, -2.5, 45.0),
    ]

    for name, v_soll, r_soll, exp_st, exp_vs, exp_flow in presets:
        st, vs = compute_curve_from_flow_setpoints(v_soll, r_soll)
        assert st == exp_st, f"Steepness mismatch for {name}: expected {exp_st}, got {st}"
        assert vs == exp_vs, f"Verschiebung mismatch for {name}: expected {exp_vs}, got {vs}"

        calc_flow = compute_flow_setpoint_from_curve(
            steilheit=st,
            verschiebung=vs,
            raum_normal=r_soll,
        )
        assert calc_flow == exp_flow, f"Flow roundtrip mismatch for {name}: expected {exp_flow}, got {calc_flow}"


@pytest.mark.asyncio
async def test_maj07_heating_curve_zero_direct_flow_rejected_400(test_setup):
    """MAJ-07 regression: falsy 0 / 0.0 in direct flow keys must return HTTP 400 and never write 60°C."""
    app, capi, db = test_setup
    for key in ("vorlauf_soll", "vorlauf_normal", "flow_temp"):
        body = {
            "action": "heating_curve",
            "preset": "normal",
            "value": {key: 0},
        }
        req = make_mocked_request(
            "POST",
            "/api/control",
            headers={"Content-Type": "application/json", "X-Admin-Pin": "1234"},
            app=app,
        )

        async def get_zero_json(b=body):
            return b

        req.json = get_zero_json

        for route in app.router.routes():
            if route.resource and route.resource.canonical == "/api/control":
                resp = await route.handler(req)
                assert resp.status == 400, f"Expected 400 for {key}=0, got {resp.status}"
                break
        else:
            pytest.fail("Route /api/control not found")

    assert capi.written_params == []


