"""End-to-End Playwright test suite for Weishaupt WEM Smart Heating PWA.
Covers all 4 views, interactions, contextual help dialogs, Admin PIN flow,
energy analytics, diagnostics, responsive design, and security edge cases.
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
import pytest
from playwright.sync_api import Page, expect

BASE_URL = "http://127.0.0.1:3099"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) == 0


@pytest.fixture(scope="session", autouse=True)
def ensure_e2e_server(tmp_path_factory: pytest.TempPathFactory):
    """Start an isolated local E2E server on :3099 if none is already running."""
    if _port_open("127.0.0.1", 3099):
        yield
        return

    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    from aiohttp import web
    from e2e_server import E2ECanApiClient
    from pwa_heizung.app import create_app
    from pwa_heizung.config import AppConfig
    from pwa_heizung.db import TelemetryDB

    db_dir = tmp_path_factory.mktemp("e2e_db")
    db_path = db_dir / "test_e2e.db"
    db = TelemetryDB(db_path)
    db.init_schema()
    (db_dir / "waermemengen_monate.csv").write_text(
        (REPO_ROOT / "data" / "example_waermemengen_monate.csv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    db.import_wem_csv_exports(db_dir)

    from datetime import datetime, timedelta
    import sqlite3
    from zoneinfo import ZoneInfo

    berlin_tz = ZoneInfo("Europe/Berlin")
    today_berlin = datetime.now(berlin_tz).date()
    yesterday_berlin = today_berlin - timedelta(days=1)
    oct_dates = [datetime(2026, 10, d, 12, 0, tzinfo=berlin_tz).date() for d in range(25, 32)]
    w1_maint_date = datetime(2026, 1, 1, 12, 0, tzinfo=berlin_tz).date()
    recent_dates = [yesterday_berlin - timedelta(days=offset) for offset in range(9, -1, -1)]
    seed_dates = sorted({d for d in (oct_dates + [w1_maint_date] + recent_dates) if d < today_berlin})

    with sqlite3.connect(db_path) as conn:
        for idx, d_obj in enumerate(seed_dates):
            d_str = d_obj.isoformat()
            noon_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 12, 0, tzinfo=berlin_tz).timestamp())
            hz_kwh = round(48.0 + (idx % 5) * 4.2, 2)
            ww_kwh = 9.5
            ges_kwh = round(hz_kwh + ww_kwh, 2)
            conn.execute(
                "INSERT OR REPLACE INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, ?)",
                (d_str, hz_kwh, noon_ts),
            )
            conn.execute(
                "INSERT OR REPLACE INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Warmwasser', ?, ?)",
                (d_str, ww_kwh, noon_ts),
            )
            conn.execute(
                "INSERT OR REPLACE INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Gesamt', ?, ?)",
                (d_str, ges_kwh, noon_ts),
            )
        conn.commit()

    for idx, d_obj in enumerate(seed_dates):
        noon_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 12, 0, tzinfo=berlin_tz).timestamp())
        outdoor_c = round(7.5 + (idx % 4) * 1.2, 1)
        db.insert_telemetry(
            {
                "timestamp": noon_ts,
                "aussen_temp": outdoor_c,
                "hk1_raumsoll_normal": 21.0,
                "vorlauf_temp": 38.0,
                "ruecklauf_temp": 32.5,
                "warmwasser_temp": 53.0,
            }
        )

    now_ts = int(time.time())
    db.insert_telemetry(
        {
            "timestamp": now_ts,
            "vorlauf_temp": 37.8,
            "ruecklauf_temp": 32.1,
            "hk1_vorlauf_temp": 33.6,
            "hk1_vorlauf_soll": 33.4,
            "hk1_raum_soll": 21.0,
            "warmwasser_temp": 54.2,
            "warmwasser_soll": 55.0,
            "aussen_temp": 12.8,
            "abgas_temp": 28.6,
            "modulation": 0.0,
            "flamme": 0,
            "pumpe_leistung": 25.0,
            "volumenstrom_lh": 244.0,
            "geblaese_rpm": 0,
            "wasserdruck_bar": 1.64,
            "starts": 22648,
            "betriebsstunden": 18081.0,
            "waermemenge_kwh": 46.2,
            "waermemenge_heizen_kwh": 35.8,
            "waermemenge_ww_kwh": 10.4,
            "waermeleistung_kw": 0.2,
            "betriebsmodus": 2,
            "ww_push_aktiv": 0,
            "heizkurve_steilheit": 0.91,
            "heizkurve_verschiebung": 0.0,
            "fehlercode": 0,
            "sg_systembetriebsart": 3,
            "sg_fehlerblock_hex": "ffff010300010700",
            "hk1_betriebsart_aktuell": 6,
            "hk1_status": 81,
            "hk1_sowi_umschaltung": 0,
            "hk1_raumsoll_komfort": 22.5,
            "hk1_raumsoll_normal": 21.0,
            "hk1_raumsoll_absenk": 18.5,
            "hk1_vorlaufsoll_komfort": 70.0,
            "hk1_vorlaufsoll_normal": 60.0,
            "hk1_vorlaufsoll_absenk": 45.0,
            "ww_status": 1,
            "ww_soll_normal": 55.0,
            "ww_soll_absenk": 40.0,
            "ww_pumpe": 0,
            "wtc_brennerphase": 0,
            "wtc_vorlaufsoll": 33.4,
            "wtc_betriebsphase": 0,
            "wtc_zeit_bis_wartung": 0.0,
            "wtc_wartungsintervall": 3500.0,
        }
    )
    db.close()

    cfg = AppConfig(
        host="127.0.0.1",
        port=3099,
        boiler_host="127.0.0.1",
        boiler_port=80,
        boiler_user="admin",
        boiler_password="password",
        db_path=db_path,
        static_dir=REPO_ROOT / "client",
        require_cf_access=False,
        admin_email="owner@example.com",
        allowed_emails=("owner@example.com", "member@example.com"),
        admin_pin="1234",
        poll_interval_s=60,
        stale_threshold_s=180,
        enable_background_poller=False,
    )

    ready = threading.Event()
    stop_holder: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    def _run_server() -> None:
        srv_db = TelemetryDB(db_path)
        srv_capi = E2ECanApiClient(srv_db)
        app = create_app(cfg, srv_db, srv_capi)

        async def _serve() -> None:
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 3099)
            await site.start()
            stop_evt = asyncio.Event()
            stop_holder["ctrl"] = (asyncio.get_running_loop(), stop_evt)
            ready.set()
            await stop_evt.wait()
            await runner.cleanup()

        try:
            asyncio.run(_serve())
        finally:
            srv_db.close()

    thread = threading.Thread(target=_run_server, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0), "E2E test server failed to start on 127.0.0.1:3099"
    try:
        yield
    finally:
        ctrl = stop_holder.get("ctrl")
        if ctrl is not None:
            srv_loop, stop_evt = ctrl
            srv_loop.call_soon_threadsafe(stop_evt.set)
        thread.join(timeout=5.0)


@pytest.fixture(autouse=True)
def goto_home(page: Page):
    page.goto(BASE_URL, wait_until="networkidle")


def click_tab(page: Page, tab: str) -> None:
    """Click the currently visible navigation button (desktop sidebar or mobile tab bar)."""
    page.locator(f'button[data-tab="{tab}"]:visible').click()


def test_01_page_header_and_meta(page: Page):
    """Verify Apple HIG glass header, desktop sidebar, title, online status, and default role."""
    expect(page).to_have_title("Weishaupt WEM • Smart Heating")
    expect(page.locator("#hdr-title")).to_contain_text("Übersicht")
    expect(page.locator("#hdr-online-pill")).to_contain_text("Online")
    expect(page.locator("#hdr-subtitle")).to_contain_text("WTC-GW • 15 kW")
    expect(page.locator("#hdr-role-label")).to_contain_text("Haushalt")
    expect(page.locator("#sb-status-text")).to_contain_text("Online")
    expect(page.locator("#sb-status-text")).to_contain_text("15 kW")
    expect(page.locator("#sb-role-label")).to_contain_text("Haushalt")


def test_02_dashboard_live_telemetry_and_pressure_calibration(page: Page):
    """Verify Dashboard live telemetry cards, burner phase, and 1.50-1.85 bar pressure calibration."""
    # Burner phase, condensing & maintenance overdue indicator
    expect(page.locator("#dash-burner-phase")).to_contain_text("Aus · Normalbetrieb")
    expect(page.locator("#dash-condensing-badge")).to_contain_text("Brennwert aktiv")
    expect(page.locator("#dash-maint-pill")).to_be_visible()
    expect(page.locator("#dash-maint-pill")).to_contain_text("Wartung fällig")
    expect(page.locator("#dash-modulation-val")).to_contain_text("0%")
    expect(page.locator("#dash-flue-temp")).to_contain_text("28,6 °C")

    # Hydraulic temperatures & delta
    expect(page.locator("#dash-vorlauf")).to_contain_text("37,8")
    expect(page.locator("#dash-ruecklauf")).to_contain_text("32,1")
    expect(page.locator("#dash-spread-badge")).to_contain_text("ΔT: 5,7 K")
    expect(page.locator("#dash-weiche-badge")).to_contain_text("+4,2 K")

    # Anlagendruck Calibration (1.50-1.85 bar -> Optimal)
    expect(page.locator("#dash-pressure")).to_contain_text("1,64")
    expect(page.locator("#dash-pressure-status")).to_contain_text("Optimal")
    expect(page.locator("#dash-pressure-range")).to_contain_text("1,50–1,85 bar")
    expect(page.locator("#dash-pressure-marker")).to_be_visible()

    # Pump & Flow
    expect(page.locator("#dash-pump-pct")).to_contain_text("25")
    expect(page.locator("#dash-flow-lh")).to_contain_text("244 l/h")

    # Outside Temperature - MUST NOT have a ? help button (ADR 0003 explicit exclusion)
    outside_tile = page.locator("#widget-outdoor")
    expect(outside_tile).to_be_visible()
    expect(outside_tile.locator("#dash-outdoor-temp")).to_contain_text("12,8")
    expect(outside_tile.locator(".help-trigger-btn")).to_have_count(0)
    expect(outside_tile.locator("button[data-help-topic]")).to_have_count(0)


def test_03_dashboard_room_temperature_stepper(page: Page):
    """Test rotary stepper + / - buttons and apply button trigger."""
    initial_temp = page.locator("#targetTempVal").text_content()
    assert initial_temp == "21,0"
    apply_btn = page.locator("#btn-apply-room-temp")
    expect(apply_btn).to_be_hidden()

    # Step up by 0.5°C
    page.click("#tempPlus")
    expect(page.locator("#targetTempVal")).to_contain_text("21,5")
    expect(apply_btn).to_be_visible()
    expect(apply_btn).to_contain_text("21,5 °C übernehmen")

    # Apply the setpoint
    apply_btn.click()
    expect(page.locator("#app-toast")).to_be_visible()
    expect(apply_btn).to_be_hidden()


def test_04_dashboard_mode_switch(page: Page):
    """Mode switches require confirmation; tapping the active mode is a no-op."""
    dialog = page.locator("#mode-confirm-dialog")
    auto_btn = page.locator('button[data-mode="auto"]')
    komfort_btn = page.locator('button[data-mode="komfort"]')
    expect(auto_btn).to_have_attribute("aria-pressed", "true")
    expect(komfort_btn).to_have_attribute("aria-pressed", "false")

    control_posts: list[str] = []
    page.on(
        "request",
        lambda r: control_posts.append(r.post_data or "")
        if r.url.endswith("/api/control") and r.method == "POST"
        else None,
    )

    # Tapping the already active mode sends nothing and opens no dialog
    auto_btn.click()
    expect(dialog).not_to_be_visible()

    # Auto -> Komfort: warning about disabling Zeitprogramm; cancel keeps Auto
    komfort_btn.click()
    expect(dialog).to_be_visible()
    expect(page.locator("#modeConfirmText")).to_contain_text("dauerhaft deaktiviert")
    page.locator("#btn-mode-confirm-cancel").click()
    expect(dialog).not_to_be_visible()
    expect(auto_btn).to_have_attribute("aria-pressed", "true")

    # Light-dismiss via Escape also does not write
    komfort_btn.click()
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    page.wait_for_timeout(200)
    assert control_posts == []

    # Confirm -> write happens
    komfort_btn.click()
    page.locator("#btn-mode-confirm-ok").click()
    expect(komfort_btn).to_have_attribute("aria-pressed", "true")
    expect(auto_btn).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#app-toast")).to_be_visible()
    assert len(control_posts) == 1 and '"komfort"' in control_posts[0]

    # Back to Auto: short re-activation confirmation
    auto_btn.click()
    expect(dialog).to_be_visible()
    expect(page.locator("#modeConfirmText")).to_contain_text("wieder aktiviert")
    page.locator("#btn-mode-confirm-ok").click()
    expect(auto_btn).to_have_attribute("aria-pressed", "true")
    expect(komfort_btn).to_have_attribute("aria-pressed", "false")
    assert len(control_posts) == 2


def test_05_dashboard_dhw_push(page: Page):
    """Test confirmation-guarded 1x WW-Push start, cancel/Escape no-op, and destructive stop flow."""
    boost_btn = page.locator("#dhwBoostBtn")
    boost_label = page.locator("#dhwBoostLabel")
    boost_chev = page.locator("#dhwBoostChev")
    dialog = page.locator("#mode-confirm-dialog")
    cancel_btn = page.locator("#btn-mode-confirm-cancel")
    ok_btn = page.locator("#btn-mode-confirm-ok")

    expect(boost_btn).to_be_visible()
    expect(boost_btn).to_have_attribute("aria-haspopup", "dialog")
    expect(boost_label).to_have_text("1× WW-Push")
    expect(boost_btn).not_to_have_class(re.compile(r"\bis-active\b"))

    control_posts: list[str] = []
    page.on(
        "request",
        lambda r: control_posts.append(r.post_data or "")
        if r.url.endswith("/api/control") and r.method == "POST"
        else None,
    )

    # 1. Tap opens confirmation modal with Cancel pre-focused; Cancel sends nothing
    boost_btn.click()
    expect(dialog).to_be_visible()
    expect(dialog).to_have_attribute("open", "")
    expect(page.locator("#modeConfirmTitle")).to_contain_text("Warmwasser-Einmalladung starten?")
    expect(cancel_btn).to_be_focused()
    expect(ok_btn).to_have_class(re.compile(r"\bbtn-primary\b"))
    expect(ok_btn).not_to_have_class(re.compile(r"\bbtn-destructive\b"))
    cancel_btn.click()
    expect(dialog).not_to_be_visible()
    page.wait_for_timeout(150)
    assert control_posts == []

    # 2. Re-open and press Escape -> light-dismiss sends nothing
    boost_btn.click()
    expect(dialog).to_be_visible()
    expect(cancel_btn).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    page.wait_for_timeout(150)
    assert control_posts == []
    expect(boost_label).to_have_text("1× WW-Push")

    # 3. Confirm start -> sends POST /api/control {"action": "dhw_push", "value": true}
    boost_btn.click()
    expect(dialog).to_be_visible()
    with page.expect_response(
        lambda r: r.url.endswith("/api/control") and r.request.method == "POST"
    ) as start_resp:
        ok_btn.click()
    assert start_resp.value.status == 200
    expect(dialog).not_to_be_visible()
    expect(page.locator("#app-toast")).to_be_visible()
    expect(page.locator("#app-toast")).to_contain_text("gestartet")
    expect(boost_label).to_have_text("WW-Push aktiv")
    expect(boost_chev).to_have_text("×")
    expect(boost_btn).to_have_class(re.compile(r"\bis-active\b"))
    assert len(control_posts) == 1
    start_payload = json.loads(control_posts[0])
    assert start_payload["action"] == "dhw_push" and start_payload["value"] is True

    # 4. Re-clicking opens destructive stop dialog -> confirming sends value=false and restores state
    boost_btn.click()
    expect(dialog).to_be_visible()
    expect(cancel_btn).to_be_focused()
    expect(page.locator("#modeConfirmTitle")).to_contain_text("Warmwasser-Einmalladung beenden?")
    expect(ok_btn).to_have_text("Einmalladung beenden")
    expect(ok_btn).to_have_class(re.compile(r"\bbtn-destructive\b"))
    expect(ok_btn).not_to_have_class(re.compile(r"\bbtn-primary\b"))
    with page.expect_response(
        lambda r: r.url.endswith("/api/control") and r.request.method == "POST"
    ) as stop_resp:
        ok_btn.click()
    assert stop_resp.value.status == 200
    expect(dialog).not_to_be_visible()
    expect(page.locator("#app-toast")).to_be_visible()
    expect(page.locator("#app-toast")).to_contain_text("beendet")
    expect(boost_label).to_have_text("1× WW-Push")
    expect(boost_chev).to_have_text("›")
    expect(boost_btn).not_to_have_class(re.compile(r"\bis-active\b"))
    assert len(control_posts) == 2
    stop_payload = json.loads(control_posts[1])
    assert stop_payload["action"] == "dhw_push" and stop_payload["value"] is False


def test_06_contextual_help_dialog_all_12_topics(page: Page):
    """Verify all contextual ? help buttons open and populate #help-topic-dialog correctly."""
    topics = [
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
    ]

    dialog = page.locator("#help-topic-dialog")
    expect(dialog).not_to_have_attribute("open", "")

    # Switch across tabs to access all topics
    for topic in topics:
        if topic in ("heizkennlinie", "hk1_baseline"):
            click_tab(page, "circuits")
        elif topic in ("uplot_verlauf", "taktung_kpis", "heiz_effizienz_index", "waermemengen_archiv"):
            click_tab(page, "analytics")
        elif topic == "diagnose_system":
            click_tab(page, "diagnostics")
        else:
            click_tab(page, "dashboard")

        btn = page.locator(f'button[data-help-topic="{topic}"]')
        expect(btn).to_be_visible()
        btn.click()

        # Dialog should now be open
        expect(dialog).to_have_attribute("open", "")
        title = page.locator("#helpDialogTitle").text_content()
        assert title and len(title.strip()) > 3, f"Topic {topic} title is empty"

        summary = page.locator("#helpDialogSummary").text_content()
        assert summary and len(summary.strip()) > 10, f"Topic {topic} summary is empty"

        ranges = page.locator("#helpDialogRanges").text_content()
        assert ranges and len(ranges.strip()) > 5, f"Topic {topic} ranges empty"

        tip = page.locator("#helpDialogTip").text_content()
        assert tip and len(tip.strip()) > 5, f"Topic {topic} tip empty"

        # Close dialog via close button
        page.click("#btn-close-help-dialog")
        expect(dialog).not_to_have_attribute("open", "")


def test_07_circuits_heizkennlinie_and_admin_pin_flow(page: Page):
    """Test Tab 2 (Heizkurve), SVG curve rendering, Steilheit steppers, and Admin PIN elevation."""
    click_tab(page, "circuits")
    expect(page.locator("#view-circuits")).to_be_visible()
    expect(page.locator("#view-dashboard")).to_be_hidden()

    # Verify SVG curve element exists and has path
    curve_path = page.locator("#path-main-curve")
    expect(curve_path).to_be_visible()
    assert curve_path.get_attribute("d"), "SVG curve path 'd' is empty"

    # Steilheit Stepper (steps by 0.05)
    initial_steep_txt = page.locator("#val-steepness").text_content()
    assert initial_steep_txt is not None and "," in initial_steep_txt
    initial_steep = float(initial_steep_txt.replace(",", "."))
    page.click("#btn-steep-plus")
    stepped_up = float((page.locator("#val-steepness").text_content() or "").replace(",", "."))
    assert abs(stepped_up - (initial_steep + 0.05)) < 0.001
    page.click("#btn-steep-minus")
    stepped_back = float((page.locator("#val-steepness").text_content() or "").replace(",", "."))
    assert abs(stepped_back - initial_steep) < 0.001

    # Attempt to save curve without Admin elevation -> triggers Admin PIN dialog
    save_btn = page.locator("#btn-save-curve")
    save_btn.click()

    pin_dialog = page.locator("#admin-pin-dialog")
    expect(pin_dialog).to_have_attribute("open", "")

    # Enter incorrect PIN first
    page.fill("#input-admin-pin", "0000")
    page.click("#btn-submit-pin")
    expect(page.locator("#app-toast")).to_contain_text("Ungültige")

    # Enter correct Admin PIN (1234)
    page.fill("#input-admin-pin", "1234")
    page.click("#btn-submit-pin")

    # Dialog should close and header/sidebar role badges should elevate to Admin
    expect(pin_dialog).not_to_have_attribute("open", "")
    expect(page.locator("#hdr-role-label")).to_contain_text("Admin")
    expect(page.locator("#sb-role-label")).to_contain_text("Admin")
    expect(page.locator("#btn-admin-badge")).to_have_class(re.compile(r"\bis-admin\b"))
    expect(page.locator("#sb-admin-btn")).to_have_class(re.compile(r"\bis-admin\b"))

    # Now saving curve succeeds directly without PIN prompt
    save_btn.click()
    expect(page.locator("#app-toast")).to_be_visible()


def test_08_analytics_uplot_and_energy_archive(page: Page):
    """Test Tab 3 (Analytics), uPlot container, touch/keyboard scrubber, KPIs, and WEM Archive filters."""
    click_tab(page, "analytics")
    expect(page.locator("#view-analytics")).to_be_visible()

    uplot_root = page.locator("#uplot-container .uplot")
    uplot_canvas = page.locator("#uplot-container canvas")
    uplot_over = page.locator("#uplot-container .u-over")
    expect(uplot_root).to_be_visible()
    expect(uplot_canvas.first).to_be_visible()

    # Time Horizon Switchers
    for range_key in ["24h", "7d", "30d", "365d"]:
        pill = page.locator(f'.horizon-pill[data-range="{range_key}"]')
        with page.expect_response(lambda r, rk=range_key: f"/api/history?range={rk}" in r.url):
            pill.click()
        expect(pill).to_have_attribute("aria-pressed", "true")

    # Verify uPlot canvas geometry & touch/keyboard scrubber on 365d multi-point dataset
    expect(uplot_root).to_be_visible()
    expect(uplot_canvas.first).to_be_visible()
    expect(uplot_over).to_be_visible()
    canvas_box = uplot_canvas.first.bounding_box()
    assert canvas_box is not None
    assert canvas_box["width"] >= 280.0 and canvas_box["height"] >= 120.0
    expect(uplot_over).to_have_attribute("tabindex", "0")
    expect(uplot_over).to_have_css("touch-action", "pan-y")

    scrub_time = page.locator("#uplot-scrub-time")
    scrub_hint = page.locator("#uplot-scrub-hint")
    expect(scrub_hint).to_have_text("Tippen & halten zum Scrubben")
    latest_scrub_time = scrub_time.inner_text()

    # Keyboard scrubbing (ArrowLeft, Home, End)
    uplot_over.focus()
    page.keyboard.press("ArrowLeft")
    expect(scrub_hint).to_contain_text("Punkt ")
    expect(scrub_hint).to_have_class(re.compile(r"\bis-scrubbing\b"))
    assert scrub_time.inner_text() != latest_scrub_time

    page.keyboard.press("Home")
    expect(scrub_hint).to_contain_text("Punkt 1 / ")
    assert scrub_time.inner_text() != latest_scrub_time

    page.keyboard.press("End")
    expect(scrub_time).to_have_text(latest_scrub_time)

    # Pointer drag scrubbing
    over_box = uplot_over.bounding_box()
    assert over_box is not None and over_box["width"] > 100
    page.mouse.move(over_box["x"] + over_box["width"] * 0.25, over_box["y"] + over_box["height"] * 0.5)
    page.mouse.down()
    expect(uplot_over).to_have_class(re.compile(r"\bdragging\b"))
    expect(scrub_hint).to_contain_text("Punkt ")
    page.mouse.move(over_box["x"] + over_box["width"] * 0.65, over_box["y"] + over_box["height"] * 0.5)
    page.mouse.up()
    expect(uplot_over).not_to_have_class(re.compile(r"\bdragging\b"))
    expect(scrub_hint).to_have_text("Tippen & halten zum Scrubben")

    # Touch scrubbing: Gesture 1 (horizontal scrub -> touchend), Gesture 2 (vertical scroll guard)
    touch_result = page.evaluate(
        """() => {
          const over = document.querySelector('#uplot-container .u-over');
          const r = over.getBoundingClientRect();
          const mkTouch = (x, y) => new Touch({
            identifier: 1,
            target: over,
            clientX: x,
            clientY: y,
            pageX: x + window.scrollX,
            pageY: y + window.scrollY,
          });
          const startX = r.left + r.width * 0.2;
          const startY = r.top + r.height * 0.5;

          // Gesture 1: horizontal touch scrub
          const tStart1 = mkTouch(startX, startY);
          over.dispatchEvent(new TouchEvent('touchstart', {
            bubbles: true, cancelable: true, touches: [tStart1], targetTouches: [tStart1], changedTouches: [tStart1],
          }));
          const tHoriz = mkTouch(startX + 40, startY + 2);
          const horizMove = new TouchEvent('touchmove', {
            bubbles: true, cancelable: true, touches: [tHoriz], targetTouches: [tHoriz], changedTouches: [tHoriz],
          });
          over.dispatchEvent(horizMove);
          const horizCancelled = horizMove.defaultPrevented;
          const draggingDuringHoriz = over.classList.contains('dragging');
          const hintDuringHoriz = document.getElementById('uplot-scrub-hint')?.textContent || '';
          over.dispatchEvent(new TouchEvent('touchend', {
            bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [tHoriz],
          }));
          const draggingAfterHorizEnd = over.classList.contains('dragging');
          const hintAfterHorizEnd = document.getElementById('uplot-scrub-hint')?.textContent || '';

          // Gesture 2: predominantly vertical touchmove yields to pan-y page scroll
          const tStart2 = mkTouch(startX, startY);
          over.dispatchEvent(new TouchEvent('touchstart', {
            bubbles: true, cancelable: true, touches: [tStart2], targetTouches: [tStart2], changedTouches: [tStart2],
          }));
          const tVert = mkTouch(startX + 2, startY + 50);
          const vertMove = new TouchEvent('touchmove', {
            bubbles: true, cancelable: true, touches: [tVert], targetTouches: [tVert], changedTouches: [tVert],
          });
          over.dispatchEvent(vertMove);
          const vertCancelled = vertMove.defaultPrevented;
          const draggingAfterVert = over.classList.contains('dragging');
          over.dispatchEvent(new TouchEvent('touchend', {
            bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [tVert],
          }));

          return {
            horizCancelled,
            draggingDuringHoriz,
            hintDuringHoriz,
            draggingAfterHorizEnd,
            hintAfterHorizEnd,
            vertCancelled,
            draggingAfterVert,
            draggingAfterVertEnd: over.classList.contains('dragging'),
          };
        }"""
    )
    assert touch_result["horizCancelled"] is True
    assert touch_result["draggingDuringHoriz"] is True
    assert "Punkt " in touch_result["hintDuringHoriz"]
    assert touch_result["draggingAfterHorizEnd"] is False
    assert touch_result["hintAfterHorizEnd"] == "Tippen & halten zum Scrubben"
    assert touch_result["vertCancelled"] is False
    assert touch_result["draggingAfterVert"] is False
    assert touch_result["draggingAfterVertEnd"] is False

    # uPlot Mode Switcher (Temperaturen vs. Hydraulik & Brennwert)
    expect(page.locator("#uplot-lbl-vl")).to_contain_text("Vorlauf")
    page.click('.uplot-mode-pill[data-uplot-mode="hydraulics"]')
    expect(page.locator('.uplot-mode-pill[data-uplot-mode="hydraulics"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#uplot-lbl-vl")).to_contain_text("Modulation")
    expect(uplot_root).to_be_visible()
    expect(uplot_canvas.first).to_be_visible()
    page.click('.uplot-mode-pill[data-uplot-mode="temps"]')
    expect(page.locator('.uplot-mode-pill[data-uplot-mode="temps"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#uplot-lbl-vl")).to_contain_text("Vorlauf")

    # KPIs
    expect(page.locator("#ana-daily-total")).to_contain_text("46,2")
    expect(page.locator("#ana-starts-total")).to_contain_text("22648")
    expect(page.locator("#ana-hours-total")).to_contain_text("18081")

    # WEM Wärmemengen Granularity Switcher
    page.click('.energy-gran-pill[data-energy-granularity="day"]')
    expect(page.locator('.energy-gran-pill[data-energy-granularity="day"]')).to_have_attribute("aria-pressed", "true")
    page.click('.energy-gran-pill[data-energy-granularity="month"]')
    expect(page.locator('.energy-gran-pill[data-energy-granularity="month"]')).to_have_attribute("aria-pressed", "true")
    page.click('.energy-gran-pill[data-energy-granularity="year"]')
    expect(page.locator('.energy-gran-pill[data-energy-granularity="year"]')).to_have_attribute("aria-pressed", "true")

    # Category Filter
    page.click('button[data-energy-cat="heizung"]')
    page.click('button[data-energy-cat="warmwasser"]')
    page.click('button[data-energy-cat="all"]')

    # The archive table is collapsed by default (P3-9); open it before asserting on rows
    expect(page.locator(".wem-table-details")).not_to_have_attribute("open", "")
    page.click(".wem-table-details > summary")
    # Verify table has rows rendered (year has <= 12 items, so toggle is hidden)
    table_rows = page.locator("#wem-energy-table-body tr")
    expect(table_rows.first).to_be_visible()
    expect(page.locator("#wem-archive-toggle-wrap")).to_be_hidden()
    expect(page.locator("#wem-archive-hint")).to_be_visible()

    # Switch to month to test 12-item default and dynamic toggle expansion
    energy_resp = page.request.get(f"{BASE_URL}/api/energy")
    assert energy_resp.status == 200
    expected_months = len(energy_resp.json()["monthly_pivoted"])
    assert expected_months >= 48

    page.click('.energy-gran-pill[data-energy-granularity="month"]')
    expect(table_rows).to_have_count(12)
    toggle_wrap = page.locator("#wem-archive-toggle-wrap")
    expect(toggle_wrap).to_be_visible()
    expect(page.locator("#wem-archive-hint")).to_be_hidden()
    toggle_btn = page.locator("#btn-toggle-energy-archive")
    expect(toggle_btn).to_contain_text(f"Alle {expected_months} Monate")

    # Tap on bar updates scrubber readout
    second_bar = page.locator('#wem-yearly-bars [data-energy-idx="1"]')
    if second_bar.count() > 0:
        second_bar.click()
        expect(page.locator("#wem-scrub-bar")).to_be_visible()

    # Expand to all monthly items and collapse back to 12
    toggle_btn.click()
    expect(table_rows).to_have_count(expected_months)
    expect(toggle_btn).to_contain_text("Auf 12 Monate reduzieren")
    toggle_btn.click()
    expect(table_rows).to_have_count(12)


def test_09_diagnostics_system_overview_and_audit_log(page: Page):
    """Test Tab 4 (Diagnose), CAPI/WAL badge, actuators, maintenance status, and Audit Log."""
    click_tab(page, "diagnostics")
    expect(page.locator("#view-diagnostics")).to_be_visible()

    expect(page.locator("#diag-overall-badge")).to_contain_text("Wartung fällig")
    expect(page.locator("#diag-power-kw")).to_contain_text("0,20 kW")
    expect(page.locator("#diag-flow-lh")).to_contain_text("244 l/h")
    expect(page.locator("#diag-maint-h")).to_contain_text("Fällig")
    expect(page.locator("#diag-maint-sub")).to_contain_text("0 h verbleibend")

    # Verify Anlagen-Stammdaten & Wartungsprotokoll card (#diag-plant-*)
    plant_card = page.locator("#diag-plant-card")
    expect(plant_card).to_be_visible()
    expect(page.locator("#diag-plant-protocol-date")).to_contain_text("01.01.2026")
    expect(page.locator("#diag-plant-model")).to_contain_text("Weishaupt WTC-GW 15-B (Ausführung W)")
    expect(page.locator("#diag-plant-serial")).to_contain_text("00000000")
    expect(page.locator("#diag-plant-topology")).to_contain_text("Hydraulische Weiche")
    expect(page.locator("#diag-plant-maint-date")).to_contain_text("01.01.2026")
    expect(page.locator("#diag-plant-maint-work")).to_contain_text("48301100422")
    expect(page.locator("#diag-plant-water")).to_contain_text("10 µS/cm")
    expect(page.locator("#diag-plant-gas")).to_contain_text("25.0 mbar")
    expect(page.locator("#diag-plant-anode")).to_contain_text("> 0.3 mA")

    # Verify that previous writes (room_temp, mode, dhw_push) are logged in the audit list
    audit_list = page.locator("#diag-audit-list")
    expect(audit_list).not_to_contain_text("Noch keine Schreibbefehle")
    expect(audit_list.locator("> div").first).to_be_visible()
    assert audit_list.locator("> div").count() >= 1

    # Maintenance & System Event Logger (#diag-event-form with .field-input controls)
    page.click("#btn-toggle-event-form")
    event_form = page.locator("#diag-event-form")
    expect(event_form).to_be_visible()
    expect(event_form.locator(".field-input")).to_have_count(3)
    for field_id in ("#event-type-select", "#event-note-input", "#event-water-input"):
        field_loc = event_form.locator(field_id)
        expect(field_loc).to_be_visible()
        expect(field_loc).to_have_class(re.compile(r"\bfield-input\b"))
        expect(field_loc).to_have_css("font-size", "16px")
        field_box = field_loc.bounding_box()
        assert field_box is not None and field_box["height"] >= 44.0

    page.fill(
        "#event-note-input",
        "W1 Wartung durchgeführt, MAG geprüft, nachgefüllt auf 1,65 bar",
    )
    page.click("#btn-save-event")
    expect(page.locator("#diag-events-list")).to_contain_text("1,64 bar")

    # Verify 390x844 mobile viewport renders Diagnose card titles untruncated without clipping
    page.set_viewport_size({"width": 390, "height": 844})
    expected_titles = [
        "Anlagen-Stammdaten",
        "Anlagen-Logbuch",
        "Steuerungs-Audit",
    ]
    for title_text in expected_titles:
        title_loc = page.locator("#view-diagnostics .card-title", has_text=title_text)
        expect(title_loc).to_be_visible()
        expect(title_loc).to_have_text(title_text)
        metrics = title_loc.evaluate(
            """(el) => {
              const card = el.closest('.card');
              const elRect = el.getBoundingClientRect();
              const cardRect = card ? card.getBoundingClientRect() : null;
              return {
                scrollWidth: el.scrollWidth,
                clientWidth: el.clientWidth,
                elRight: elRect.right,
                cardRight: cardRect ? cardRect.right : null,
              };
            }"""
        )
        assert metrics["scrollWidth"] <= metrics["clientWidth"], (
            f"Card title {title_text!r} truncated: scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']}"
        )
        if metrics["cardRight"] is not None:
            assert metrics["elRight"] <= metrics["cardRight"] + 0.5, (
                f"Card title {title_text!r} clipped past card edge: {metrics}"
            )
    mobile_overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert mobile_overflow <= 0, f"Expected 0px overflow on 390x844 in Diagnose, got {mobile_overflow}px"


def test_10_negative_security_and_bounds_validation(page: Page):
    """Security verification: raw hex injection, invalid origins, and bounds validation."""
    # 1. Verify raw hex CAPI injection is blocked
    res = page.request.post(
        f"{BASE_URL}/api/control",
        data=json.dumps({"vg": "030101253a02000200d2"}),
        headers={"Content-Type": "application/json"},
    )
    assert res.status == 400
    assert "Raw hex CAPI injection is strictly forbidden" in res.text()

    # 2. Verify cross-origin Sec-Fetch-Site is rejected
    res = page.request.post(
        f"{BASE_URL}/api/control",
        data=json.dumps({"action": "mode", "value": "auto"}),
        headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
    )
    assert res.status == 403
    assert "Sec-Fetch-Site mismatch" in res.text()

    # 3. Verify out-of-bounds room temperature
    res = page.request.post(
        f"{BASE_URL}/api/control",
        data=json.dumps({"action": "room_temp", "value": 35.0}),
        headers={"Content-Type": "application/json"},
    )
    assert res.status == 400
    assert "out of physical bounds" in res.text().lower()


def test_11_admin_pin_brute_force_lockout(page: Page):
    """Verify that 5 failed PIN attempts trigger HTTP 429 lockout with Retry-After header."""
    for attempt in range(5):
        res = page.request.post(
            f"{BASE_URL}/api/admin/verify",
            data=json.dumps({"pin": "9999"}),
            headers={"Content-Type": "application/json"},
        )
        assert res.status == 403

    # 6th attempt must trigger HTTP 429 Too Many Requests
    lockout_res = page.request.post(
        f"{BASE_URL}/api/admin/verify",
        data=json.dumps({"pin": "9999"}),
        headers={"Content-Type": "application/json"},
    )
    assert lockout_res.status == 429
    assert "retry-after" in lockout_res.headers
    data = lockout_res.json()
    assert "retry_after_s" in data
    assert "Fehlversuche" in data["error"]


def test_12_diagnostics_web_push_ui(page: Page):
    """Verify Web-Push honest button hierarchy and 3-minute debounce alerting card in Diagnose tab."""
    click_tab(page, "diagnostics")
    expect(page.locator("#view-diagnostics")).to_be_visible()

    push_badge = page.locator("#push-status-badge")
    sub_btn = page.locator("#btn-push-subscribe")
    test_btn = page.locator("#btn-push-test")

    expect(push_badge).to_be_visible()
    expect(push_badge).to_have_class(re.compile(r"\bpill-neutral\b"))
    expect(push_badge).not_to_have_class(re.compile(r"\bpill-(?:ok|warn)\b"))
    expect(push_badge).not_to_have_text("Wird geladen...")

    # Honest button hierarchy on insecure/unsupported HTTP context (127.0.0.1):
    # #btn-push-subscribe must be secondary and disabled (never primary CTA)
    expect(sub_btn).to_be_visible()
    expect(sub_btn).to_have_class(re.compile(r"\bbtn-secondary\b"))
    expect(sub_btn).not_to_have_class(re.compile(r"\bbtn-primary\b"))
    expect(sub_btn).to_be_disabled()
    expect(test_btn).to_be_hidden()

    expect(page.locator("#push-recent-events")).to_be_visible()
    expect(page.locator("#push-recent-events")).to_contain_text("Keine transienten Glitches protokolliert")


def test_13_dark_mode_precision_thermal_wem_dark(page: Page):
    """Verify Dark Mode (Precision Thermal WEM Dark) segmented choice, toggle cycle, OS media sync, and tokens."""
    # Verify meta color-scheme declared in <head>
    meta_scheme = page.locator('meta[name="color-scheme"]')
    expect(meta_scheme).to_have_count(1)
    expect(meta_scheme).to_have_attribute("content", "light dark")

    # Theme controls now reside in the Diagnose tab (#diag-appearance-card)
    click_tab(page, "diagnostics")
    expect(page.locator("#view-diagnostics")).to_be_visible()
    appearance_card = page.locator("#diag-appearance-card")
    expect(appearance_card).to_be_visible()
    expect(appearance_card.locator(".card-title")).to_have_text("Erscheinungsbild")
    expect(appearance_card.locator("[data-theme-choice]")).to_have_count(3)
    expect(appearance_card.locator("#btn-theme-toggle")).to_have_count(1)

    choice_system = appearance_card.locator('[data-theme-choice="system"]')
    choice_dark = appearance_card.locator('[data-theme-choice="dark"]')
    choice_light = appearance_card.locator('[data-theme-choice="light"]')
    theme_btn = appearance_card.locator("#btn-theme-toggle")
    expect(choice_system).to_have_attribute("aria-pressed", "true")
    expect(choice_system).to_have_class(re.compile(r"\bis-active\b"))
    expect(choice_dark).to_have_attribute("aria-pressed", "false")
    expect(choice_light).to_have_attribute("aria-pressed", "false")
    expect(theme_btn).to_be_visible()
    for ctrl in (choice_system, choice_dark, choice_light, theme_btn):
        ctrl_box = ctrl.bounding_box()
        assert ctrl_box is not None and ctrl_box["height"] >= 44.0

    # Part A: Test [data-theme-choice="dark|light|system"] segmented control
    choice_dark.click()
    expect(page.locator("html")).to_have_class(re.compile(r"dark"))
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(meta_scheme).to_have_attribute("content", "dark")
    expect(page.locator("#meta-theme-color")).to_have_attribute("content", "#1c1c1e")
    expect(choice_dark).to_have_attribute("aria-pressed", "true")
    expect(choice_dark).to_have_class(re.compile(r"\bis-active\b"))
    expect(choice_system).to_have_attribute("aria-pressed", "false")
    expect(choice_system).not_to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#theme-icon-dark")).to_be_visible()
    expect(page.locator("#theme-icon-auto")).to_be_hidden()
    expect(page.locator("#theme-icon-light")).to_be_hidden()
    expect(page.locator("#theme-system-hint")).to_contain_text("Dunkel (Manuell)")
    expect(page.locator("#app-toast")).to_be_visible()
    expect(page.locator("#app-toast")).to_contain_text("Precision Thermal WEM Dark")
    expect(page.locator("body")).to_have_css("background-color", "rgb(0, 0, 0)")
    expect(appearance_card).to_have_css("background-color", "rgb(28, 28, 30)")
    expect(appearance_card.locator(".card-title")).to_have_css("color", "rgb(245, 245, 247)")
    expect(page.locator("#theme-system-hint")).to_have_css("color", "rgb(161, 161, 166)")
    expect(choice_dark).to_have_css("background-color", "rgb(58, 58, 60)")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") == "dark"

    choice_light.click()
    expect(page.locator("html")).to_have_class(re.compile(r"light"))
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(meta_scheme).to_have_attribute("content", "light")
    expect(page.locator("#meta-theme-color")).to_have_attribute("content", "#f2f2f7")
    expect(choice_light).to_have_attribute("aria-pressed", "true")
    expect(choice_light).to_have_class(re.compile(r"\bis-active\b"))
    expect(choice_dark).to_have_attribute("aria-pressed", "false")
    expect(choice_dark).not_to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#theme-icon-light")).to_be_visible()
    expect(page.locator("#theme-icon-auto")).to_be_hidden()
    expect(page.locator("#theme-icon-dark")).to_be_hidden()
    expect(page.locator("#theme-system-hint")).to_contain_text("Hell (Manuell)")
    expect(page.locator("#app-toast")).to_contain_text("Hell (Apple Style)")
    expect(page.locator("body")).to_have_css("background-color", "rgb(242, 242, 247)")
    expect(appearance_card).to_have_css("background-color", "rgb(255, 255, 255)")
    expect(appearance_card.locator(".card-title")).to_have_css("color", "rgb(28, 28, 30)")
    expect(page.locator("#theme-system-hint")).to_have_css("color", "rgb(87, 87, 92)")
    expect(choice_light).to_have_css("background-color", "rgb(255, 255, 255)")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") == "light"

    choice_system.click()
    expect(meta_scheme).to_have_attribute("content", "light dark")
    expect(choice_system).to_have_attribute("aria-pressed", "true")
    expect(choice_system).to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#theme-icon-auto")).to_be_visible()
    expect(page.locator("#theme-icon-dark")).to_be_hidden()
    expect(page.locator("#theme-icon-light")).to_be_hidden()
    expect(page.locator("#app-toast")).to_contain_text("Systemvorgabe")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") is None

    # Part B: Verify OS prefers-color-scheme media emulation when in System mode
    page.emulate_media(color_scheme="dark")
    expect(page.locator("html")).to_have_class(re.compile(r"dark"))
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.locator("body")).to_have_css("background-color", "rgb(0, 0, 0)")
    expect(appearance_card).to_have_css("background-color", "rgb(28, 28, 30)")
    expect(page.locator("#theme-system-hint")).to_contain_text("System (Dunkel)")

    page.emulate_media(color_scheme="light")
    expect(page.locator("html")).to_have_class(re.compile(r"light"))
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(page.locator("body")).to_have_css("background-color", "rgb(242, 242, 247)")
    expect(appearance_card).to_have_css("background-color", "rgb(255, 255, 255)")
    expect(page.locator("#theme-system-hint")).to_contain_text("System (Hell)")

    # Part C: Verify #btn-theme-toggle cycle (system -> dark -> light -> system) + Dashboard banner styles
    theme_btn.click()
    expect(page.locator("html")).to_have_class(re.compile(r"dark"))
    expect(page.locator("#meta-theme-color")).to_have_attribute("content", "#1c1c1e")
    expect(page.locator("#theme-icon-dark")).to_be_visible()
    expect(choice_dark).to_have_attribute("aria-pressed", "true")
    expect(choice_dark).to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#app-toast")).to_contain_text("Precision Thermal WEM Dark")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") == "dark"
    click_tab(page, "dashboard")
    expect(page.locator("#dash-system-status-banner")).to_be_visible()
    expect(page.locator("#dash-system-status-banner")).to_have_class(re.compile(r"\bis-warning\b"))
    expect(page.locator("#dash-system-status-banner")).to_have_css(
        "background-color", re.compile(r"^oklab\(0\.[23]\d* ")
    )
    expect(page.locator(".hero-card")).to_have_css("background-color", "rgb(28, 28, 30)")

    click_tab(page, "diagnostics")
    theme_btn.click()
    expect(page.locator("html")).to_have_class(re.compile(r"light"))
    expect(page.locator("#meta-theme-color")).to_have_attribute("content", "#f2f2f7")
    expect(page.locator("#theme-icon-light")).to_be_visible()
    expect(choice_light).to_have_attribute("aria-pressed", "true")
    expect(choice_light).to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#app-toast")).to_contain_text("Hell (Apple Style)")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") == "light"
    click_tab(page, "dashboard")
    expect(page.locator("#dash-system-status-banner")).to_be_visible()
    # Fixture has W1 maintenance overdue, so the banner uses Light-Mode .status-strip.is-warning oklab mix
    expect(page.locator("#dash-system-status-banner")).to_have_class(re.compile(r"\bis-warning\b"))
    expect(page.locator("#dash-system-status-banner")).to_have_css(
        "background-color", re.compile(r"^oklab\(0\.9\d* ")
    )
    expect(page.locator(".hero-card")).to_have_css("background-color", "rgb(255, 255, 255)")

    click_tab(page, "diagnostics")
    theme_btn.click()
    expect(page.locator("#theme-icon-auto")).to_be_visible()
    expect(choice_system).to_have_attribute("aria-pressed", "true")
    expect(choice_system).to_have_class(re.compile(r"\bis-active\b"))
    expect(page.locator("#app-toast")).to_contain_text("Systemvorgabe")
    assert page.evaluate("() => localStorage.getItem('pwa_theme')") is None


def test_14_diagnostics_layout_and_status_strip_dark_mode(page: Page):
    """Verify diagnostics layout, status strip, and desktop 1440px sidebar vs mobile 390px header in dark mode."""
    # 1. Check meta tags for white bar remediation
    expect(page.locator('meta[name="apple-mobile-web-app-status-bar-style"]')).to_have_attribute("content", "black-translucent")
    expect(page.locator('meta[name="theme-color"][media*="dark"]')).to_have_attribute("content", "#1c1c1e")
    expect(page.locator('meta[name="theme-color"][media*="light"]')).to_have_attribute("content", "#f2f2f7")

    # 2. Check Dashboard status banner does not show raw technical variable name
    banner_hint = page.locator("#dash-status-hint").inner_text()
    assert "wtc_zeit_bis_wartung" not in banner_hint
    assert "Wartungsintervall" in banner_hint

    # 3. Navigate to Diagnostics and switch to Dark Mode via appearance control
    click_tab(page, "diagnostics")
    expect(page.locator("#view-diagnostics")).to_be_visible()
    page.locator('[data-theme-choice="dark"]').click()
    expect(page.locator("html")).to_have_class(re.compile(r"dark"))

    # 4. Check Diagnostics Tab layout in dark mode
    # The 3-column metric cards should have compact height (no awkward multi-line wrapping)
    fault_text = page.locator("#diag-fault-text")
    expect(fault_text).to_be_visible()
    box = fault_text.bounding_box()
    assert box is not None
    assert box["height"] <= 36.0, f"Expected compact height <= 36px, got {box['height']}"

    # Dedicated full-width status strip should contain clean German text
    fault_strip = page.locator("#diag-fault-strip")
    expect(fault_strip).to_be_visible()
    desc = page.locator("#diag-fault-desc").inner_text()
    assert "wtc_zeit_bis_wartung" not in desc
    assert "Wartungsintervall" in desc or "Keine aktiven Störungen" in desc

    # Push status badge contrast check in dark mode (--text-secondary #a1a1a6 on --surface-2 #2c2c2e)
    push_badge = page.locator("#push-status-badge")
    expect(push_badge).to_have_class(re.compile(r"\bpill-neutral\b"))
    expect(push_badge).to_have_css("color", "rgb(161, 161, 166)")
    expect(push_badge).to_have_css("background-color", "rgb(44, 44, 46)")

    # 5. Verify single-line compact heights for badges and metrics (no line-wrap breaks)
    badge = page.locator("#diag-overall-badge")
    expect(badge).to_be_visible()
    badge_box = badge.bounding_box()
    assert badge_box is not None
    assert badge_box["height"] <= 34.0, f"Expected badge height <= 34px (no line breaks), got {badge_box['height']}"

    db_rows = page.locator("#diag-db-rows")
    expect(db_rows).to_be_visible()
    db_box = db_rows.bounding_box()
    assert db_box is not None
    assert db_box["height"] <= 28.0, f"Expected db rows height <= 28px (no line breaks), got {db_box['height']}"

    # 6. Verify 1440x900 desktop viewport: 248px sidebar visible, mobile chrome hidden
    page.set_viewport_size({"width": 1440, "height": 900})
    sidebar = page.locator(".desktop-sidebar")
    expect(sidebar).to_be_visible()
    expect(sidebar).to_have_css("background-color", "rgba(28, 28, 30, 0.85)")
    sb_box = sidebar.bounding_box()
    assert sb_box is not None
    assert abs(sb_box["width"] - 248.0) <= 1.0, f"Expected 248px sidebar width, got {sb_box['width']}"
    expect(page.locator("#sb-status-text")).to_contain_text("Online")
    expect(page.locator("#sb-role-label")).to_contain_text("Haushalt")
    expect(page.locator("#sb-vlrl")).to_contain_text("37,8° / 32,1°")
    expect(page.locator("#sb-press")).to_contain_text("1,64 bar")
    expect(page.locator("header.mobile-header")).to_be_hidden()
    expect(page.locator(".mobile-tab-bar")).to_be_hidden()
    desktop_overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert desktop_overflow <= 0, f"Expected 0px desktop overflow on 1440x900, got {desktop_overflow}px"

    # 7. Verify 390x844 mobile viewport (iPhone portrait): mobile header visible (max 2 buttons), sidebar hidden
    page.set_viewport_size({"width": 390, "height": 844})
    expect(sidebar).to_be_hidden()
    mobile_header = page.locator("header.mobile-header")
    expect(mobile_header).to_be_visible()
    expect(mobile_header).to_have_css("background-color", "rgba(28, 28, 30, 0.85)")
    expect(mobile_header.locator("button")).to_have_count(2)
    expect(mobile_header.locator("#btn-theme-toggle")).to_have_count(0)
    expect(page.locator("#btn-poll-now")).to_be_visible()
    expect(page.locator("#btn-admin-badge")).to_be_visible()
    expect(page.locator("#hdr-online-pill")).to_be_visible()
    expect(page.locator(".mobile-tab-bar")).to_be_visible()
    # Ensure header elements stay within 390px viewport without horizontal overflow
    admin_box = page.locator("#btn-admin-badge").bounding_box()
    assert admin_box is not None
    assert admin_box["x"] + admin_box["width"] <= 390.0, "Header controls must not overflow mobile screen width"
    mobile_overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert mobile_overflow <= 0, f"Expected 0px mobile overflow on 390x844, got {mobile_overflow}px"


def test_15_schedule_card_read_only(page: Page):
    """Telemetry-derived Zeitprogramm card renders on the circuits tab and switches circuits."""
    click_tab(page, "circuits")
    card = page.locator("#schedule-card")
    expect(card).to_be_visible()
    expect(page.locator("#sched-subtitle")).to_contain_text("Aus Messdaten abgeleitet")
    expect(page.locator("#sched-week .sched-row")).to_have_count(7)
    expect(page.locator("#sched-week .sched-row").first).to_contain_text("Heute")
    expect(page.locator("#sched-legend")).to_be_visible()
    ww = page.locator('.sched-tab[data-circuit="ww"]')
    with page.expect_response(lambda r: "/api/schedule?circuit=ww" in r.url):
        ww.click()
    expect(ww).to_have_attribute("aria-selected", "true")
    expect(ww).to_have_class(re.compile(r"\bis-active\b"))


def test_16_analytics_heating_efficiency_index_light_and_dark_mode(page: Page):
    """ADR 0006: Verify Heiz-Effizienz-Index card placement, KPIs, SVG scrubber, monthly table, and Light/Dark contrast."""
    page.set_viewport_size({"width": 390, "height": 844})
    click_tab(page, "analytics")
    expect(page.locator("#view-analytics")).to_be_visible()

    cond_card = page.locator("#ana-condensing-card")
    eff_card = page.locator("#ana-efficiency-card")
    wem_title = page.locator("#wem-archive-title")
    expect(cond_card).to_be_visible()
    expect(eff_card).to_be_visible()
    expect(wem_title).to_be_visible()

    # Verify placement: after #ana-condensing-card and before WEM archive
    cond_box = cond_card.bounding_box()
    eff_box = eff_card.bounding_box()
    wem_box = wem_title.bounding_box()
    assert cond_box and eff_box and wem_box
    assert cond_box["y"] < eff_box["y"] < wem_box["y"]

    # Verify Block 1: KPI Header values (formatted with German comma, no NaN/null)
    expect(page.locator("#eff-avg-7d")).to_contain_text(",")
    expect(page.locator("#eff-avg-30d")).to_contain_text(",")
    expect(page.locator("#eff-days-7d")).to_contain_text("Heiztage")
    expect(page.locator("#eff-days-30d")).to_contain_text("Heiztage")
    expect(page.locator("#eff-deviation-pill")).to_contain_text("%")
    expect(page.locator("#eff-status-label")).not_to_have_text("")
    expect(page.locator("#eff-season-sub")).to_contain_text("Saison")
    expect(page.locator("#eff-season-sub")).to_contain_text("kWh/K")

    # Verify Block 2: 14 Tage / 30 Tage window buttons (>= 44px touch target)
    btn_14 = page.locator('button[data-eff-window="14"]')
    btn_30 = page.locator('button[data-eff-window="30"]')
    expect(btn_30).to_have_attribute("aria-pressed", "true")
    expect(btn_14).to_have_attribute("aria-pressed", "false")
    b14_box = btn_14.bounding_box()
    b30_box = btn_30.bounding_box()
    assert b14_box and b30_box
    assert b14_box["height"] >= 44.0 and b30_box["height"] >= 44.0

    # Verify SVG chart bars, baseline dashed line, and W1 maintenance marker against API contract
    eff_resp = page.request.get(f"{BASE_URL}/api/efficiency")
    assert eff_resp.status == 200
    eff_json = eff_resp.json()
    visible_30 = eff_json["daily"][-30:]
    first_30_de = ".".join(reversed(visible_30[0]["datum"].split("-")))

    bars = page.locator("#eff-svg-chart rect[data-eff-bar-idx]")
    initial_bar_count = bars.count()
    assert initial_bar_count == len(visible_30) >= 15
    expect(page.locator("#eff-svg-baseline")).to_have_count(1)
    assert page.locator("#eff-svg-baseline").get_attribute("stroke") == "var(--text-tertiary)"
    expect(page.locator('#eff-svg-chart .eff-svg-marker[data-marker-date="2026-11-16"]')).to_be_visible()

    # Toggle to 14 Tage -> bar count reduces to 14 with zero network calls
    btn_14.click()
    expect(btn_14).to_have_attribute("aria-pressed", "true")
    expect(btn_30).to_have_attribute("aria-pressed", "false")
    expect(bars).to_have_count(min(14, len(eff_json["daily"])))

    # Toggle back to 30 Tage
    btn_30.click()
    expect(btn_30).to_have_attribute("aria-pressed", "true")
    expect(bars).to_have_count(initial_bar_count)

    # Verify keyboard scrubbing (ArrowLeft, Home, End) and pointer click on bar
    scrub_date = page.locator("#eff-scrub-date")
    latest_date_txt = scrub_date.inner_text()
    chart_surface = page.locator("#eff-chart-surface")
    chart_surface.focus()
    page.keyboard.press("ArrowLeft")
    prev_date_txt = scrub_date.inner_text()
    assert prev_date_txt != latest_date_txt
    if prev_date_txt == "01.01.2026":
        expect(page.locator("#eff-scrub-marker")).to_be_visible()
        expect(page.locator("#eff-scrub-marker")).to_contain_text("W1")

    page.keyboard.press("Home")
    expect(scrub_date).to_have_text(first_30_de)
    expect(page.locator("#eff-scrub-index")).to_contain_text("kWh/K")
    expect(page.locator("#eff-scrub-outdoor")).to_contain_text("°C")
    expect(page.locator("#eff-scrub-kwh")).to_contain_text("kWh")

    page.keyboard.press("End")
    expect(scrub_date).to_have_text(latest_date_txt)

    # Click first bar via pointer
    bars.first.click()
    expect(scrub_date).to_have_text(first_30_de)

    # Verify Block 3: Monthly table rows match API evaluated months (at least 2026-11 and 2026-10)
    month_rows = page.locator("#eff-month-table-body tr")
    expect(month_rows).to_have_count(len(eff_json["months"]))
    expect(page.locator('#eff-month-table-body tr[data-eff-month="2026-11"]')).to_be_visible()
    expect(page.locator('#eff-month-table-body tr[data-eff-month="2026-10"]')).to_be_visible()

    # Check 0px page-level horizontal overflow at 390x844 in Light Mode
    overflow_px = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow_px <= 0, f"Expected 0px horizontal overflow on 390x844, got {overflow_px}px"
    expect(eff_card).to_have_css("background-color", "rgb(255, 255, 255)")
    expect(page.locator("#eff-section-title")).to_have_css("color", "rgb(28, 28, 30)")

    # Switch to Dark Mode via Diagnose appearance control, return to Analytics, and verify #ana-efficiency-card
    click_tab(page, "diagnostics")
    expect(page.locator("#view-diagnostics")).to_be_visible()
    page.locator('[data-theme-choice="dark"]').click()
    expect(page.locator("html")).to_have_class(re.compile(r"dark"))
    click_tab(page, "analytics")
    expect(page.locator("#view-analytics")).to_be_visible()
    expect(eff_card).to_be_visible()
    expect(eff_card).to_have_css("background-color", "rgb(28, 28, 30)")
    expect(page.locator("#eff-section-title")).to_have_css("color", "rgb(245, 245, 247)")
    overflow_dark_px = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow_dark_px <= 0, f"Expected 0px dark-mode horizontal overflow on 390x844, got {overflow_dark_px}px"


def _assert_hydraulics_svg_no_clipping(page: Page, context_label: str) -> None:
    """Assert every <text> inside each .hyd-node-box (and RL chip) has >= 4.0 px horizontal padding."""
    result = page.evaluate(
        """() => {
          const violations = [];
          let checkedCount = 0;
          document.querySelectorAll('.hyd-svg .hyd-node').forEach((node) => {
            const nodeId = node.getAttribute('data-hyd-node');
            const boxEl = node.querySelector('.hyd-node-box');
            if (!boxEl) {
              violations.push({ nodeId, reason: 'missing .hyd-node-box' });
              return;
            }
            const boxRect = boxEl.getBoundingClientRect();
            node.querySelectorAll('text').forEach((txt) => {
              checkedCount += 1;
              const txtRect = txt.getBoundingClientRect();
              const leftPad = txtRect.left - boxRect.left;
              const rightPad = boxRect.right - txtRect.right;
              if (leftPad < 4.0 || rightPad < 4.0) {
                violations.push({
                  nodeId,
                  id: txt.id || null,
                  text: txt.textContent,
                  leftPad: Number(leftPad.toFixed(2)),
                  rightPad: Number(rightPad.toFixed(2)),
                  boxWidth: Number(boxRect.width.toFixed(2)),
                  txtWidth: Number(txtRect.width.toFixed(2)),
                });
              }
            });
          });
          const rlChip = document.getElementById('hyd-rl-chip');
          const rlText = document.getElementById('dash-dewpoint-note');
          if (rlChip && rlText) {
            checkedCount += 1;
            const chipRect = rlChip.getBoundingClientRect();
            const txtRect = rlText.getBoundingClientRect();
            const leftPad = txtRect.left - chipRect.left;
            const rightPad = chipRect.right - txtRect.right;
            if (leftPad < 4.0 || rightPad < 4.0) {
              violations.push({
                nodeId: 'rl-chip',
                id: 'dash-dewpoint-note',
                text: rlText.textContent,
                leftPad: Number(leftPad.toFixed(2)),
                rightPad: Number(rightPad.toFixed(2)),
                boxWidth: Number(chipRect.width.toFixed(2)),
                txtWidth: Number(txtRect.width.toFixed(2)),
              });
            }
          }
          return { checkedCount, violations };
        }"""
    )
    assert result["checkedCount"] >= 14, (
        f"[{context_label}] Expected at least 14 SVG text checks, got {result['checkedCount']}"
    )
    assert result["violations"] == [], (
        f"[{context_label}] SVG text clipping violations (< 4.0 px horizontal padding): {result['violations']}"
    )


def test_17_hydraulics_interactive_svg_inspector_and_390px_extremes(page: Page):
    """Verify interactive 4-node hydraulic SVG inspector (click + keyboard), active HK1 steepness,
    DHW bypass SSOT consistency, and 0 text-clipping violations on 390x844 under extreme telemetry.
    """
    page.set_viewport_size({"width": 390, "height": 844})

    kessel_node = page.locator('[data-hyd-node="kessel"]')
    weiche_node = page.locator('[data-hyd-node="weiche"]')
    hk1_node = page.locator('[data-hyd-node="hk1"]')
    ww_node = page.locator('[data-hyd-node="ww"]')
    inspector = page.locator("#hyd-inspector")

    live_resp = page.request.get(f"{BASE_URL}/api/live")
    assert live_resp.status == 200
    base_live = live_resp.json()
    expected_norm_steep = f"{float(base_live['hk1']['steilheit_normal']):.2f}".replace(".", ",")

    # 1. Default selection is kessel
    expect(kessel_node).to_have_attribute("aria-pressed", "true")
    expect(weiche_node).to_have_attribute("aria-pressed", "false")
    expect(hk1_node).to_have_attribute("aria-pressed", "false")
    expect(ww_node).to_have_attribute("aria-pressed", "false")
    expect(inspector).to_contain_text("WTC-GW 15-B Kessel")
    expect(inspector).to_contain_text("Gebläse")
    expect(inspector).to_contain_text("Volumenstrom")
    expect(inspector).to_contain_text("5,7 K")
    expect(inspector).to_contain_text("+22,9 K")

    # 2. Click through all 4 nodes
    weiche_node.click()
    expect(weiche_node).to_have_attribute("aria-pressed", "true")
    expect(kessel_node).to_have_attribute("aria-pressed", "false")
    expect(inspector).to_contain_text("Hydraulische Weiche & Druck")
    expect(inspector).to_contain_text("25 %")
    expect(inspector).to_contain_text("1,64 bar")
    expect(inspector).to_contain_text("1,50–1,85 bar")

    hk1_node.click()
    expect(hk1_node).to_have_attribute("aria-pressed", "true")
    expect(weiche_node).to_have_attribute("aria-pressed", "false")
    expect(inspector).to_contain_text("Heizkreis 1 (Heizkörper)")
    expect(inspector).to_contain_text("Heizbetrieb aktiv")
    expect(inspector).to_contain_text(f"Steilheit {expected_norm_steep} (Normal)")

    ww_node.click()
    expect(ww_node).to_have_attribute("aria-pressed", "true")
    expect(hk1_node).to_have_attribute("aria-pressed", "false")
    expect(inspector).to_contain_text("Warmwasserspeicher")
    expect(inspector).to_contain_text("54,2° / 55,0°")
    expect(inspector).to_contain_text("Regelbetrieb")

    kessel_node.click()
    expect(kessel_node).to_have_attribute("aria-pressed", "true")
    expect(ww_node).to_have_attribute("aria-pressed", "false")
    expect(inspector).to_contain_text("WTC-GW 15-B Kessel")

    # 3. Keyboard navigation: ArrowRight cycling + Enter / Space on all 4 nodes
    kessel_node.focus()
    page.keyboard.press("ArrowRight")
    expect(weiche_node).to_have_attribute("aria-pressed", "true")
    expect(weiche_node).to_be_focused()
    expect(inspector).to_contain_text("Hydraulische Weiche & Druck")

    page.keyboard.press("ArrowRight")
    expect(hk1_node).to_have_attribute("aria-pressed", "true")
    expect(hk1_node).to_be_focused()
    expect(inspector).to_contain_text("Heizkreis 1 (Heizkörper)")

    page.keyboard.press("ArrowRight")
    expect(ww_node).to_have_attribute("aria-pressed", "true")
    expect(ww_node).to_be_focused()
    expect(inspector).to_contain_text("Warmwasserspeicher")

    page.keyboard.press("ArrowRight")
    expect(kessel_node).to_have_attribute("aria-pressed", "true")
    expect(kessel_node).to_be_focused()
    expect(inspector).to_contain_text("WTC-GW 15-B Kessel")

    weiche_node.focus()
    page.keyboard.press("Enter")
    expect(weiche_node).to_have_attribute("aria-pressed", "true")
    expect(inspector).to_contain_text("Hydraulische Weiche & Druck")

    hk1_node.focus()
    page.keyboard.press("Space")
    expect(hk1_node).to_have_attribute("aria-pressed", "true")
    expect(inspector).to_contain_text("Heizkreis 1 (Heizkörper)")

    ww_node.focus()
    page.keyboard.press("Enter")
    expect(ww_node).to_have_attribute("aria-pressed", "true")
    expect(inspector).to_contain_text("Warmwasserspeicher")

    kessel_node.focus()
    page.keyboard.press("Space")
    expect(kessel_node).to_have_attribute("aria-pressed", "true")
    expect(inspector).to_contain_text("WTC-GW 15-B Kessel")

    # 4. Route /api/live for preset steepness, DHW bypass consistency, and 390px extreme bounds
    extreme_heating = json.loads(json.dumps(base_live))
    extreme_heating["telemetry"].update(
        {
            "modulation": 100,
            "flamme": 1,
            "waermeleistung_kw": 15.0,
            "pumpe_leistung": 100,
            "vorlauf_temp": 82.5,
            "ruecklauf_temp": 58.4,
            "abgas_temp": 89.4,
            "geblaese_rpm": 4850,
            "volumenstrom_lh": 920,
            "wasserdruck_bar": 1.85,
            "hk1_vorlauf_temp": 49.4,
            "hk1_vorlauf_soll": 49.5,
            "hk1_raum_soll": 22.5,
        }
    )
    extreme_heating["kpis"].update(
        {
            "dhw_charging_active": False,
            "delta_weiche_k": 33.1,
            "weiche_status": "warning",
            "weiche_label": "Mischung (+33,1 K)",
            "spread_k": 24.1,
            "condensing_active": False,
            "dew_point_margin_k": -3.4,
        }
    )
    extreme_heating["hk1"].update(
        {
            "mode_slug": "komfort",
            "mode_label": "Komfort",
            "active_mode_label": "Komfort",
            "status_label": "Komfort",
            "raumsoll_aktuell": 22.5,
            "vorlaufist": 49.4,
            "vorlaufsoll_aktuell": 49.5,
            "steilheit_komfort": 1.07,
            "steilheit_normal": 0.91,
            "steilheit_absenk": 0.65,
        }
    )
    extreme_heating["ww"].update(
        {
            "status_code": 1,
            "status_label": "Zeitprogramm – Normal",
            "ist_temp": 54.2,
            "soll_aktuell": 55.0,
            "push_active": False,
            "pump_active": False,
        }
    )
    extreme_heating["wtc"].update(
        {
            "brenner_phase_code": 3,
            "brenner_phase_label": "Brenner ein: Regelbetrieb",
        }
    )

    extreme_bypass = json.loads(json.dumps(extreme_heating))
    extreme_bypass["kpis"].update(
        {
            "dhw_charging_active": True,
            "weiche_status": "dhw_bypass",
            "weiche_label": "WW-Ladebetrieb (Weiche im Bypass)",
            "condensing_context": "dhw_bypass",
            "water_pressure_optimal_range": "1.30–1.85 bar (WW)",
        }
    )
    extreme_bypass["hk1"].update(
        {
            "mode_slug": "auto",
            "mode_label": "Zeitprogramm 1",
            "active_mode_label": "Absenk",
            "status_label": "Absenken",
            "raumsoll_aktuell": 18.5,
            "vorlaufist": 33.6,
            "vorlaufsoll_aktuell": 33.4,
        }
    )
    extreme_bypass["ww"].update(
        {
            "status_code": 3,
            "status_label": "Warmwasserladung aktiv",
            "ist_temp": 54.2,
            "soll_aktuell": 55.0,
            "push_active": False,
            "pump_active": True,
        }
    )

    mock_state = {"payload": extreme_heating}

    def _handle_live_route(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(mock_state["payload"]),
        )

    page.route("**/api/live", _handle_live_route)
    try:
        # 4a. Extreme values (+33,1 K, 100 %, 15,0 kW, Pumpe 100 %) + Komfort steepness
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        expect(page.locator("#dash-vorlauf")).to_have_text("82,5 °C")
        expect(page.locator("#fn-kessel-mod")).to_have_text("100 % · 15,0 kW")
        expect(page.locator("#dash-ruecklauf")).to_have_text("58,4 °C")
        expect(page.locator("#dash-weiche-badge")).to_have_text("+33,1 K")
        expect(page.locator("#fn-weiche-st")).to_have_text("Erhöht")
        expect(page.locator("#fn-weiche-pump")).to_have_text("Pumpe 100 %")
        expect(page.locator("#dash-dewpoint-note")).to_have_text("RL 58,4° · Über Taupunkt")

        hk1_node.click()
        expect(hk1_node).to_have_attribute("aria-pressed", "true")
        expect(inspector).to_contain_text("Steilheit 1,07 (Komfort)")

        _assert_hydraulics_svg_no_clipping(page, "390px extreme heating (+33,1 K)")
        overflow_heat = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        assert overflow_heat <= 0, f"Expected 0px overflow on 390px extreme heating, got {overflow_heat}px"

        # 4b. Extreme values with dhw_charging_active=true (WW-Vorrang, Bypass, Auto->Absenk)
        mock_state["payload"] = extreme_bypass
        page.evaluate("() => window.dispatchEvent(new Event('online'))")

        expect(page.locator("#dash-condensing-badge")).to_contain_text("WW-Ladebetrieb")
        expect(page.locator("#dash-ww-status-text")).to_contain_text("Lädt")
        expect(page.locator("#hyd-pipe-ww")).to_have_class(re.compile(r"\bis-bypass\b"))
        expect(page.locator("#hyd-pipe-ww")).not_to_have_class(re.compile(r"\bis-dimmed\b"))
        expect(page.locator("#hyd-pipe-hk1")).to_have_class(re.compile(r"\bis-dimmed\b"))
        expect(page.locator("#hyd-pipe-hk1")).not_to_have_class(re.compile(r"\bis-bypass\b"))
        expect(page.locator("#dash-weiche-badge")).to_have_text("Bypass")
        expect(page.locator("#fn-weiche-st")).to_have_text("WW-Vorrang")
        expect(page.locator("#fn-ww-sub")).to_have_text("Soll 55° · Lädt")
        expect(page.locator("#dash-dewpoint-note")).to_have_text("RL 58,4° · WW-Ladung")

        # HK1 inspector shows Auto (Absenk) active steepness and WW-Vorrang pause
        expect(inspector).to_contain_text("WW-Vorrang (Pause)")
        expect(inspector).to_contain_text("Steilheit 0,65 (Absenk)")

        weiche_node.click()
        expect(inspector).to_contain_text("WW-Bypass")
        expect(inspector).to_contain_text("Bypass (WW)")

        ww_node.click()
        expect(inspector).to_contain_text("Lädt aktiv")
        expect(inspector).to_contain_text("Bypass aktiv")

        _assert_hydraulics_svg_no_clipping(page, "390px extreme bypass (WW-Vorrang)")
        overflow_bypass = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        assert overflow_bypass <= 0, f"Expected 0px overflow on 390px extreme bypass, got {overflow_bypass}px"
    finally:
        page.unroute("**/api/live", _handle_live_route)


def _is_allowed_e2e_request_url(url: str) -> bool:
    """Allow only loopback E2E server requests and local data/blob URIs."""
    if url.startswith(("data:", "blob:")):
        return True
    parsed = urlsplit(url)
    return parsed.scheme == "http" and parsed.netloc == "127.0.0.1:3099"


def _wait_for_tab_hydrated(page: Page, tab: str) -> None:
    """Wait until the target view, its ViewTransition, and its async data are ready."""
    expect(page.locator(f"#view-{tab}")).to_be_visible()
    page.wait_for_function(
        """() => document
            .getAnimations({ subtree: true })
            .every((anim) => !(anim.effect && anim.effect.pseudoElement && anim.effect.pseudoElement.startsWith('::view-transition')))"""
    )
    if tab == "dashboard":
        expect(page.locator("#dash-vorlauf")).to_contain_text("°C")
    elif tab == "circuits":
        expect(page.locator("#sched-week .sched-row")).to_have_count(7)
        expect(page.locator("#path-main-curve")).to_be_visible()
    elif tab == "analytics":
        expect(page.locator("#uplot-container .uplot")).to_be_visible()
        expect(page.locator("#eff-svg-chart rect[data-eff-bar-idx]").first).to_be_visible()
        expect(page.locator("#wem-yearly-bars [data-energy-idx]").first).to_be_visible()
    elif tab == "diagnostics":
        expect(page.locator("#diag-latency")).not_to_have_text("– ms")
        expect(page.locator("#diag-audit-list")).to_be_visible()


def _assert_no_horizontal_overflow(page: Page, context_label: str) -> None:
    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"[{context_label}] Expected <= 0px horizontal overflow, got {overflow}px"


def _assert_center_unobscured(page: Page, selector: str, context_label: str) -> None:
    """Verify the element center hits the element itself (not fixed header/tab bar)."""
    hit_ok = page.evaluate(
        """(sel) => {
          const el = document.querySelector(sel);
          if (!el) return { ok: false, reason: 'missing' };
          const r = el.getBoundingClientRect();
          const cx = r.left + r.width / 2;
          const cy = r.top + r.height / 2;
          const hit = document.elementFromPoint(cx, cy);
          return {
            ok: Boolean(hit && (el === hit || el.contains(hit))),
            hitTag: hit ? hit.tagName : null,
            hitId: hit ? hit.id : null,
            hitClass: hit ? hit.className : null,
          };
        }""",
        selector,
    )
    assert hit_ok["ok"], f"[{context_label}] {selector} center obscured at current scroll: {hit_ok}"


def test_18_mobile_390px_scroll_clearance_and_desktop_1440px_sidebar(page: Page):
    """Verify zero external network requests, 390x844 mobile scroll clearance (>= 16px above
    .mobile-tab-bar) & 0px overflow, and 1440x900 desktop sidebar + live ticker in Light & Dark.
    """
    observed_requests: list[str] = []
    external_requests: list[str] = []

    def _on_request(req) -> None:
        url = req.url
        observed_requests.append(url)
        if not _is_allowed_e2e_request_url(url):
            external_requests.append(url)

    page.on("request", _on_request)

    tabs = ("dashboard", "circuits", "analytics", "diagnostics")
    clearance_targets = {
        "circuits": ("#btn-save-curve", "#btn-rollback-baseline"),
        "analytics": ("#btn-full-export-analytics",),
        "diagnostics": ("#diag-audit-list",),
    }

    # 1. Mobile 390x844 (Light & Dark across all 4 tabs)
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(color_scheme="light")
    page.goto(BASE_URL, wait_until="networkidle")
    expect(page.locator("#hdr-online-pill")).to_have_text("Online")

    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        expect(page.locator("html")).to_have_class(re.compile(rf"\b{scheme}\b"))
        expect(page.locator("html")).to_have_attribute("data-theme", scheme)
        expect(page.locator("body")).to_have_css(
            "background-color", "rgb(0, 0, 0)" if scheme == "dark" else "rgb(242, 242, 247)"
        )

        for tab in tabs:
            if not page.locator(f"#view-{tab}").is_visible():
                click_tab(page, tab)
            _wait_for_tab_hydrated(page, tab)
            _assert_no_horizontal_overflow(page, f"390x844 {scheme} {tab}")

            expect(page.locator(".desktop-sidebar")).to_be_hidden()
            mobile_header = page.locator("header.mobile-header")
            mobile_tab_bar = page.locator(".mobile-tab-bar")
            expect(mobile_header).to_be_visible()
            expect(mobile_tab_bar).to_be_visible()

            for selector in clearance_targets.get(tab, ()):
                target = page.locator(selector)
                expect(target).to_be_visible()
                if selector != "#diag-audit-list":
                    expect(target).to_be_enabled()

                # Scroll target into viewport and confirm clickability + >= 16px clearance above tab bar
                target.evaluate("el => el.scrollIntoView({ block: 'end', behavior: 'instant' })")
                tab_bar_box = mobile_tab_bar.bounding_box()
                header_box = mobile_header.bounding_box()
                target_box = target.bounding_box()
                assert tab_bar_box is not None and header_box is not None and target_box is not None
                clearance_in_view = tab_bar_box["y"] - (target_box["y"] + target_box["height"])
                assert clearance_in_view >= 16.0, (
                    f"[390x844 {scheme} {tab}] {selector} clearance after scrollIntoView "
                    f"was {clearance_in_view:.1f}px (< 16.0px)"
                )
                assert target_box["y"] >= header_box["y"] + header_box["height"], (
                    f"[390x844 {scheme} {tab}] {selector} overlapped mobile header: {target_box}"
                )
                _assert_center_unobscured(page, selector, f"390x844 {scheme} {tab} (in-view)")
                target.click(trial=True)

                # Also scroll to document bottom and verify bottom edge stays >= 16px above .mobile-tab-bar
                page.evaluate("() => window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' })")
                tab_bar_box_max = mobile_tab_bar.bounding_box()
                target_box_max = target.bounding_box()
                assert tab_bar_box_max is not None and target_box_max is not None
                clearance_max_scroll = tab_bar_box_max["y"] - (target_box_max["y"] + target_box_max["height"])
                assert clearance_max_scroll >= 16.0, (
                    f"[390x844 {scheme} {tab}] {selector} clearance at max scroll "
                    f"was {clearance_max_scroll:.1f}px (< 16.0px)"
                )
                header_box_max = mobile_header.bounding_box()
                assert header_box_max is not None
                if target_box_max["y"] >= header_box_max["y"] + header_box_max["height"]:
                    _assert_center_unobscured(page, selector, f"390x844 {scheme} {tab} (max-scroll)")

    # 2. Desktop 1440x900 (Light & Dark across all 4 tabs)
    page.set_viewport_size({"width": 1440, "height": 900})
    sidebar = page.locator(".desktop-sidebar")

    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        expect(page.locator("html")).to_have_class(re.compile(rf"\b{scheme}\b"))
        expect(page.locator("html")).to_have_attribute("data-theme", scheme)
        expect(page.locator("body")).to_have_css(
            "background-color", "rgb(0, 0, 0)" if scheme == "dark" else "rgb(242, 242, 247)"
        )

        for tab in tabs:
            if not page.locator(f"#view-{tab}").is_visible():
                click_tab(page, tab)
            _wait_for_tab_hydrated(page, tab)
            _assert_no_horizontal_overflow(page, f"1440x900 {scheme} {tab}")

            expect(sidebar).to_be_visible()
            sb_box = sidebar.bounding_box()
            assert sb_box is not None and 240.0 <= sb_box["width"] <= 256.0, (
                f"[1440x900 {scheme} {tab}] Expected ~248px sidebar width in [240, 256], got {sb_box}"
            )
            expect(page.locator("header.mobile-header")).to_be_hidden()
            expect(page.locator(".mobile-tab-bar")).to_be_hidden()

            for nav_tab in tabs:
                nav_btn = sidebar.locator(f'button[data-tab="{nav_tab}"]')
                expect(nav_btn).to_be_visible()
                if nav_tab == tab:
                    expect(nav_btn).to_have_attribute("aria-current", "page")
                    expect(nav_btn).to_have_class(re.compile(r"\bis-active\b"))
                else:
                    expect(nav_btn).not_to_have_attribute("aria-current", "page")

            sb_status = page.locator("#sb-status-text")
            sb_burner = page.locator("#sb-burner")
            sb_vlrl = page.locator("#sb-vlrl")
            sb_press = page.locator("#sb-press")
            for ticker in (sb_status, sb_burner, sb_vlrl, sb_press):
                expect(ticker).to_be_visible()
                expect(ticker).not_to_have_text("")
                expect(ticker).not_to_have_text("–")
            expect(sb_status).to_contain_text("Online")
            expect(sb_status).to_contain_text("15 kW")
            expect(sb_burner).to_contain_text("kW")
            expect(sb_vlrl).to_contain_text("°")
            expect(sb_press).to_contain_text("bar")

    page.wait_for_load_state("networkidle")
    assert len(observed_requests) >= 5, f"Expected network requests during audit, got {observed_requests}"
    assert external_requests == [], f"Unexpected external requests detected: {external_requests}"


def test_19_webkit_safe_gradients_and_rollback_confirm_dialog(page: Page):
    """Verify WebKit-safe explicit hex SVG stop-colors (Dial & Heating Curve across Light/Dark
    and all 3 presets) and native #mode-confirm-dialog for #btn-rollback-baseline without window.confirm.
    """
    # 1. Dial gradient explicit hex stops in Light vs. Dark Mode
    page.emulate_media(color_scheme="light")
    expect(page.locator("html")).to_have_class(re.compile(r"\blight\b"))
    expect(page.locator("#dialThermalGrad")).to_have_attribute("gradientUnits", "userSpaceOnUse")
    expect(page.locator("#tempGaugeArc")).to_have_attribute("stroke", "url(#dialThermalGrad)")
    expect(page.locator("#dialGradCool")).to_have_attribute("stop-color", "#0066cc")
    expect(page.locator("#dialGradWarm")).to_have_attribute("stop-color", "#ea580c")
    expect(page.locator("#dialGradHot")).to_have_attribute("stop-color", "#dc2626")
    light_thumb_stroke = page.locator("#tempGaugeThumb").get_attribute("stroke") or ""
    assert light_thumb_stroke.startswith("rgb(") and "var(" not in light_thumb_stroke

    page.emulate_media(color_scheme="dark")
    expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
    expect(page.locator("#dialGradCool")).to_have_attribute("stop-color", "#409cff")
    expect(page.locator("#dialGradWarm")).to_have_attribute("stop-color", "#ff9f0a")
    expect(page.locator("#dialGradHot")).to_have_attribute("stop-color", "#ff453a")
    dark_thumb_stroke = page.locator("#tempGaugeThumb").get_attribute("stroke") or ""
    assert dark_thumb_stroke.startswith("rgb(") and "var(" not in dark_thumb_stroke

    # Restore Light Mode and navigate to Heizkurve (#view-circuits)
    page.emulate_media(color_scheme="light")
    expect(page.locator("html")).to_have_class(re.compile(r"\blight\b"))
    expect(page.locator("#dialGradCool")).to_have_attribute("stop-color", "#0066cc")

    click_tab(page, "circuits")
    expect(page.locator("#view-circuits")).to_be_visible()

    # 2. Heating curve gradient stops & main stroke across all 3 presets in Light & Dark Mode
    light_curve_colors = {
        "komfort": "#ea580c",
        "normal": "#0066cc",
        "absenk": "#15803d",
    }
    for preset, expected_hex in light_curve_colors.items():
        preset_btn = page.locator(f'.curve-preset-btn[data-curve-preset="{preset}"]')
        preset_btn.click()
        expect(preset_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#curveGradTop")).to_have_attribute("stop-color", expected_hex)
        expect(page.locator("#curveGradBot")).to_have_attribute("stop-color", expected_hex)
        expect(page.locator("#path-main-curve")).to_have_attribute("stroke", expected_hex)

    # Switch to Dark Mode live on circuits -> active preset ("absenk") immediately syncs
    page.emulate_media(color_scheme="dark")
    expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
    dark_curve_colors = {
        "komfort": "#ff9f0a",
        "normal": "#409cff",
        "absenk": "#30d158",
    }
    expect(page.locator("#curveGradTop")).to_have_attribute("stop-color", dark_curve_colors["absenk"])
    expect(page.locator("#curveGradBot")).to_have_attribute("stop-color", dark_curve_colors["absenk"])
    expect(page.locator("#path-main-curve")).to_have_attribute("stroke", dark_curve_colors["absenk"])

    for preset, expected_hex in dark_curve_colors.items():
        preset_btn = page.locator(f'.curve-preset-btn[data-curve-preset="{preset}"]')
        preset_btn.click()
        expect(preset_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#curveGradTop")).to_have_attribute("stop-color", expected_hex)
        expect(page.locator("#curveGradBot")).to_have_attribute("stop-color", expected_hex)
        expect(page.locator("#path-main-curve")).to_have_attribute("stroke", expected_hex)

    # 3. Rollback button uses native #mode-confirm-dialog (.btn-destructive) without window.confirm()
    native_dialogs: list[str] = []

    def _on_native_dialog(dlg) -> None:
        native_dialogs.append(f"{dlg.type}:{dlg.message}")
        dlg.dismiss()

    rollback_posts: list[str] = []
    page.on("dialog", _on_native_dialog)
    page.on(
        "request",
        lambda r: rollback_posts.append(r.post_data or "")
        if r.url.endswith("/api/rollback") and r.method == "POST"
        else None,
    )

    rollback_btn = page.locator("#btn-rollback-baseline")
    confirm_dialog = page.locator("#mode-confirm-dialog")
    cancel_btn = page.locator("#btn-mode-confirm-cancel")
    ok_btn = page.locator("#btn-mode-confirm-ok")

    expect(rollback_btn).to_be_visible()
    rollback_btn.click()

    assert native_dialogs == [], f"Unexpected native browser dialog(s): {native_dialogs}"
    expect(confirm_dialog).to_be_visible()
    expect(confirm_dialog).to_have_attribute("open", "")
    expect(page.locator("#modeConfirmTitle")).to_contain_text("Auf Hardware-Baseline zurücksetzen?")
    expect(cancel_btn).to_be_focused()
    expect(ok_btn).to_have_class(re.compile(r"\bbtn-destructive\b"))
    expect(ok_btn).not_to_have_class(re.compile(r"\bbtn-primary\b"))
    expect(ok_btn).to_have_text("Baseline wiederherstellen")

    cancel_btn.click()
    expect(confirm_dialog).not_to_be_visible()
    expect(confirm_dialog).not_to_have_attribute("open", "")
    page.wait_for_timeout(150)
    assert rollback_posts == []
    assert native_dialogs == []

    # Escape light-dismiss also closes without POST /api/rollback
    rollback_btn.click()
    expect(confirm_dialog).to_be_visible()
    expect(cancel_btn).to_be_focused()
    page.keyboard.press("Escape")
    expect(confirm_dialog).not_to_be_visible()
    page.wait_for_timeout(150)
    assert rollback_posts == []
    assert native_dialogs == []
