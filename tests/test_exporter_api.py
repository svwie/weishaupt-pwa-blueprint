"""In-memory tests for markdown export handlers using make_mocked_request."""
from __future__ import annotations

import json
from pathlib import Path
import time

from aiohttp.test_utils import make_mocked_request
import pytest

from pwa_heizung.app import create_app
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB


class FakeCollector:
    def __init__(self, sample_row):
        self.sample_row = sample_row
        self.last_raw_snapshot = {
            "wtc_kesseltemperatur": {"decoded": 40.0, "raw_hex": "0190", "cm": 2, "vs": 2}
        }
        self.last_poll_ts = int(time.time())
        self.last_poll_duration_ms = 120
        self.last_fault_info = {"title": "Keine Störung", "description": "Nominal", "raw_hex": ""}

    async def poll_once(self):
        return self.sample_row


class FakeCanApiClient:
    async def read_parameters(self, params):
        return {}


@pytest.fixture
def mock_app(tmp_path: Path):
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
    }
    db.insert_telemetry(sample_row)

    cfg = AppConfig(
        boiler_host="127.0.0.1",
        boiler_port=80,
        boiler_user="admin",
        boiler_password="pwd",
        db_path=db_path,
        admin_pin="1234",
        static_dir=tmp_path / "static",
        cf_team_domain="team",
        cf_expected_aud="aud",
        require_cf_access=False,
        enable_background_poller=False,
    )
    fake_collector = FakeCollector(sample_row)
    app = create_app(cfg, db=db, capi_client=FakeCanApiClient())
    # Override collector with FakeCollector for test control
    from pwa_heizung.app import COLLECTOR_KEY
    app[COLLECTOR_KEY] = fake_collector
    return app, fake_collector, db


@pytest.mark.asyncio
async def test_handle_export_markdown_text(mock_app):
    app, _, _ = mock_app
    req = make_mocked_request("GET", "/api/export?format=markdown", app=app)
    # Find handle_export route
    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/export":
            resp = await route.handler(req)
            assert resp.status == 200
            assert resp.content_type == "text/markdown"
            assert "Weishaupt WTC Telemetrie — Voll-Export" in resp.text
            assert "## 7. Historischer Kontext & Taktung (SQLite)" in resp.text
            break
    else:
        pytest.fail("Route /api/export not found")


@pytest.mark.asyncio
async def test_handle_export_markdown_json(mock_app):
    app, _, _ = mock_app
    req = make_mocked_request("GET", "/api/export?format=markdown&json=1", app=app)
    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/export":
            resp = await route.handler(req)
            assert resp.status == 200
            assert resp.content_type == "application/json"
            data = json.loads(resp.text)
            assert data["status"] == "ok"
            assert data["data_points_count"] >= 45
            assert "Weishaupt WTC Telemetrie" in data["markdown"]
            break
    else:
        pytest.fail("Route /api/export not found")


@pytest.mark.asyncio
async def test_handle_poll_now_includes_markdown(mock_app):
    app, _, _ = mock_app
    req = make_mocked_request(
        "POST",
        "/api/poll",
        headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
        app=app,
    )
    for route in app.router.routes():
        if route.resource and route.resource.canonical == "/api/poll":
            resp = await route.handler(req)
            assert resp.status == 200
            data = json.loads(resp.text)
            assert data["status"] == "ok"
            assert "markdown" in data
            assert data["data_points_count"] >= 45
            assert "Weishaupt WTC Telemetrie" in data["markdown"]
            break
    else:
        pytest.fail("Route /api/poll not found")


@pytest.mark.asyncio
async def test_maj08_empty_poll_returns_503_on_poll_and_fresh_export(mock_app, monkeypatch):
    """MAJ-08 regression: degraded/empty poll_once() returns 503 instead of 200 OK with empty data."""
    monkeypatch.setattr("pwa_heizung.routes_telemetry.POLL_COOLDOWN_S", 0.0)
    app, fake_collector, _ = mock_app

    async def empty_poll():
        fake_collector.gateway_state = "degraded"
        return {}

    fake_collector.poll_once = empty_poll

    req_poll = make_mocked_request(
        "POST",
        "/api/poll",
        headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
        app=app,
    )
    poll_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/poll"
    )
    resp_poll = await poll_handler(req_poll)
    assert resp_poll.status == 503
    poll_data = json.loads(resp_poll.text)
    assert poll_data["status"] == "degraded"

    req_exp = make_mocked_request("GET", "/api/export?format=markdown&fresh=1&json=1", app=app)
    exp_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/export"
    )
    resp_exp = await exp_handler(req_exp)
    assert resp_exp.status == 503


@pytest.mark.asyncio
async def test_export_and_poll_include_management_summary_and_weather_context(mock_app, monkeypatch):
    """Verify /api/export (markdown & json=1) and POST /api/poll include Management Summary and Section 7 weather rows."""
    monkeypatch.setattr("pwa_heizung.routes_telemetry.POLL_COOLDOWN_S", 0.0)
    app, _, db = mock_app

    populated_hist = {
        "current_flamme": 1,
        "flame_duration_min": 48.0,
        "starts_24h": 9,
        "hours_24h": 11.5,
        "avg_run_24h_min": 76.7,
        "avg_run_lifetime_min": 48.2,
        "pressure_24h_min": 1.02,
        "pressure_24h_max": 1.65,
        "pressure_24h_delta": 0.63,
        "pressure_clean_24h_min": 1.43,
        "pressure_clean_24h_max": 1.65,
        "pressure_clean_24h_delta": 0.22,
        "pressure_drops_24h": [
            {"timestamp": int(time.time()) - 1200, "pressure": 1.02, "is_ww_switch": True}
        ],
        "pressure_7d_min": 1.02,
        "pressure_7d_max": 1.69,
        "pressure_7d_delta": 0.67,
        "grad_kessel_15m": 0.2,
        "grad_hk1_15m": 0.1,
        "yesterday_date": "2026-11-17",
        "aussen_temp_yesterday_avg": 11.2,
        "aussen_temp_yesterday_min": 8.7,
        "aussen_temp_yesterday_max": 14.4,
        "aussen_temp_yesterday_samples": 1440,
        "aussen_temp_24h_avg": 12.3,
        "aussen_temp_24h_min": 10.2,
        "aussen_temp_24h_max": 14.1,
        "aussen_temp_7d_avg": 7.7,
        "aussen_temp_7d_min": 0.0,
        "aussen_temp_7d_max": 14.4,
        "heating_kwh_yesterday": 58.96,
        "heating_index_yesterday": 6.02,
        "heating_index_yesterday_dt": 9.8,
        "heating_index_yesterday_clamped": False,
        "heating_index_yesterday_raum_ref": 21.0,
        "heating_index_7d_avg": 5.65,
        "heating_index_7d_days": 7,
        "pressure_24h_anomaly_count": 0,
        "pressure_24h_crit_low_count": 0,
        "pressure_24h_low_count": 0,
        "pressure_24h_high_count": 0,
        "pressure_24h_anomaly_min_bar": None,
        "pressure_24h_anomaly_max_bar": None,
    }
    monkeypatch.setattr(db, "get_historical_context", lambda _ref_ts=None: dict(populated_hist))

    def _assert_export_payload(md_text: str) -> None:
        assert "## Management Summary" in md_text
        assert md_text.index("## Management Summary") < md_text.index("## 1. System- & Betriebsmodi")
        summary_block = md_text[
            md_text.index("## Management Summary") + len("## Management Summary") : md_text.index(
                "## 1. System- & Betriebsmodi"
            )
        ].strip()
        bullets = [ln for ln in summary_block.splitlines() if ln.strip()]
        assert len(bullets) == 4
        assert all(len(b) <= 220 for b in bullets)
        assert "58.96 kWh" in bullets[2]
        assert "1 WW-Schaltimpuls ausgefiltert" in bullets[3]
        assert "Außentemperatur Vortag" in md_text
        assert "Außentemperatur Trend (24h & 7 Tage)" in md_text
        assert "Heiz-Effizienz-Index Vortag" in md_text
        assert "6.02 kWh/K (7d-Schnitt: 5.65 kWh/K)" in md_text

    exp_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/export"
    )
    poll_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/poll"
    )

    resp_md = await exp_handler(make_mocked_request("GET", "/api/export?format=markdown", app=app))
    assert resp_md.status == 200
    _assert_export_payload(resp_md.text)

    resp_json = await exp_handler(make_mocked_request("GET", "/api/export?format=markdown&json=1", app=app))
    assert resp_json.status == 200
    exp_data = json.loads(resp_json.text)
    assert exp_data["data_points_count"] >= 115
    _assert_export_payload(exp_data["markdown"])

    resp_poll = await poll_handler(
        make_mocked_request(
            "POST",
            "/api/poll",
            headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
            app=app,
        )
    )
    assert resp_poll.status == 200
    poll_data = json.loads(resp_poll.text)
    _assert_export_payload(poll_data["markdown"])

    # Also verify degraded fallback cached_markdown includes Summary + Section 7 weather rows
    _, fake_collector, _ = mock_app

    async def empty_poll():
        fake_collector.gateway_state = "degraded"
        return {}

    fake_collector.poll_once = empty_poll
    resp_degraded = await exp_handler(
        make_mocked_request("GET", "/api/export?format=markdown&fresh=1&json=1", app=app)
    )
    assert resp_degraded.status == 503
    degraded_data = json.loads(resp_degraded.text)
    _assert_export_payload(degraded_data["cached_markdown"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("aussen_val", "raw_hex", "sec2_val", "sec6_val"),
    [
        (-0.1, "ffff", "-0.1 °C", "-0.1"),
        (0.0, "0000", "0.0 °C", "0.0"),
    ],
)
async def test_api_live_history_and_export_preserve_zero_and_minus_point_one(
    mock_app,
    aussen_val: float,
    raw_hex: str,
    sec2_val: str,
    sec6_val: str,
):
    """Regression: /api/live, /api/history, and /api/export preserve 0.0 °C and -0.1 °C."""
    app, fake_collector, db = mock_app
    ts_now = int(time.time()) + 5
    row = {
        "timestamp": ts_now,
        "vorlauf_temp": 42.0,
        "ruecklauf_temp": 34.0,
        "hk1_vorlauf_temp": 41.5,
        "hk1_vorlauf_soll": 45.3,
        "aussen_temp": aussen_val,
        "wasserdruck_bar": 1.65,
        "wtc_brennerphase": 3,
        "fehlercode": 0,
    }
    db.insert_telemetry(row)
    fake_collector.sample_row = row
    fake_collector.last_raw_snapshot = {
        "sg_aussentemperatur": {"decoded": aussen_val, "raw_hex": raw_hex, "cm": 2, "vs": 2},
    }

    live_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/live"
    )
    resp_live = await live_handler(make_mocked_request("GET", "/api/live", app=app))
    assert resp_live.status == 200
    live_data = json.loads(resp_live.text)
    assert live_data["telemetry"]["aussen_temp"] == aussen_val

    hist_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/history"
    )
    resp_hist = await hist_handler(make_mocked_request("GET", "/api/history?range=24h", app=app))
    assert resp_hist.status == 200
    hist_data = json.loads(resp_hist.text)
    assert hist_data["aussen"][-1] == aussen_val

    exp_handler = next(
        r.handler for r in app.router.routes() if r.resource and r.resource.canonical == "/api/export"
    )
    resp_exp = await exp_handler(
        make_mocked_request("GET", "/api/export?format=markdown&json=1", app=app)
    )
    assert resp_exp.status == 200
    exp_data = json.loads(resp_exp.text)
    md = exp_data["markdown"]
    assert f"| Außentemperatur | Witterungsfühler Nordfassade | {sec2_val} | °C |" in md
    assert (
        f"| `sg_aussentemperatur` | `01/00/26b1/02` | Außentemperatur | `{raw_hex}` | {sec6_val} | °C |"
        in md
    )



