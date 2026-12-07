"""E2E Test Server for Playwright testing.
Runs a lightweight aiohttp server on 127.0.0.1:3099 with isolated /tmp/test_e2e.db
and a mock CAPI client simulating the Weishaupt heating boiler.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

# Ensure src is in python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aiohttp import web

from pwa_heizung.app import create_app
from pwa_heizung.capi import DecodedFrame, WriteVerificationResult
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB

logger = logging.getLogger("e2e_server")


class E2ECanApiClient:
    def __init__(self, db: TelemetryDB) -> None:
        self.db = db
        self.mock_registers: dict[str, float] = {
            "sg_systembetriebsart": 0.0,
            "sg_aussentemperatur": 12.8,
            "sg_waermeanforderung_hz": 33.4,
            "sg_waermeanforderung_ww": 0.0,
            "sg_fehlerblock": 0.0,
            "hk1_betriebsart_vorgabe": 0.0,
            "hk1_betriebsart_aktuell": 0.0,
            "hk1_status": 0.0,
            "hk1_sowi_umschaltung": 0.0,
            "hk1_raumsoll_komfort": 22.5,
            "hk1_raumsoll_normal": 21.0,
            "hk1_raumsoll_absenk": 18.5,
            "hk1_raumsoll_aktuell": 21.0,
            "hk1_vorlaufsoll_komfort": 70.0,
            "hk1_vorlaufsoll_normal": 60.0,
            "hk1_vorlaufsoll_absenk": 45.0,
            "hk1_vorlaufsoll_aktuell": 33.4,
            "hk1_vorlaufisttemperatur": 33.6,
            "ww_status": 0.0,
            "ww_push": 0.0,
            "ww_betriebsart": 0.0,
            "ww_soll_normal": 55.0,
            "ww_soll_absenk": 40.0,
            "ww_soll_aktuell": 55.0,
            "ww_isttemperatur": 54.2,
            "ww_pumpe": 0.0,
            "wtc_brennerphase": 0.0,
            "wtc_istleistung": 0.0,
            "wtc_vorlaufsoll": 33.4,
            "wtc_kesseltemperatur": 37.8,
            "wtc_abgastemperatur": 28.6,
            "wtc_ruecklauftemperatur": 32.1,
            "wtc_geblaese_rpm": 0.0,
            "wtc_betriebsphase": 0.0,
            "wtc_volumenstrom_vpt": 244.0,
            "wtc_anlagendruck": 1.64,
            "wtc_pumpe_modulation": 25.0,
            "wtc_waermeleistung": 0.2,
            "wtc_tageswaerme_gesamt": 46.2,
            "wtc_tageswaerme_heizen": 35.8,
            "wtc_tageswaerme_ww": 10.4,
            "wtc_brennerstarts": 22648.0,
            "wtc_betriebsstunden": 18081.0,
            "wtc_zeit_bis_wartung": 0.0,
            "wtc_wartungsintervall": 3500.0,
            "heizkurve_steilheit": 0.91,
            "heizkurve_verschiebung": 0.0,
        }

    async def read_parameters(self, params):
        result = {}
        for p in params:
            val = self.mock_registers.get(p.key)
            if val is None:
                val = 0.0
            raw_int = int(round(val / p.scale)) if p.scale else int(val)
            result[p.key] = DecodedFrame(
                cm=2,
                mi=p.mi,
                mx=p.mx,
                ox=p.ox,
                os=p.os,
                vs=p.vs,
                raw_hex=f"{raw_int & 0xFFFF:04x}",
                raw_int=raw_int,
                decoded=val,
            )
        return result

    async def write_parameter(self, param, value: float, raw_hex_override: str | None = None):
        self.mock_registers[param.key] = value
        raw_hex = raw_hex_override or f"{int(round(value / param.scale)) & 0xFFFF:04x}"
        return WriteVerificationResult(
            param_key=param.key,
            requested_value=value,
            sent_raw_hex=raw_hex,
            verified_raw_hex=raw_hex,
            verified_decoded=value,
            latency_ms=18,
        )


async def refresh_telemetry_timestamp_loop(db: TelemetryDB) -> None:
    """Keep the latest telemetry row fresh (< 60s) so the UI shows live status."""
    while True:
        try:
            with db.connect() as con:
                now_ts = int(time.time())
                con.execute("UPDATE telemetry SET timestamp = ? WHERE timestamp = (SELECT MAX(timestamp) FROM telemetry)", (now_ts,))
                con.commit()
        except Exception as e:
            logger.warning("Could not refresh telemetry timestamp: %s", e)
        await asyncio.sleep(20)


def run_e2e_server(port: int = 3099):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    db_path = Path("/tmp/test_e2e.db")
    if not db_path.exists():
        logger.error("DB file %s not found!", db_path)
        sys.exit(1)

    db = TelemetryDB(db_path)
    capi = E2ECanApiClient(db)

    repo_root = Path(__file__).resolve().parent.parent
    static_dir = repo_root / "client"

    cfg = AppConfig(
        host="127.0.0.1",
        port=port,
        boiler_host="127.0.0.1",
        boiler_port=80,
        boiler_user="admin",
        boiler_password="password",
        db_path=db_path,
        static_dir=static_dir,
        require_cf_access=False,
        admin_email="owner@example.com",
        allowed_emails=("owner@example.com", "member@example.com"),
        admin_pin="1234",
        poll_interval_s=60,
        stale_threshold_s=180,
    )

    app = create_app(cfg, db, capi)

    async def on_startup(app_instance):
        app_instance["ts_task"] = asyncio.create_task(refresh_telemetry_timestamp_loop(db))

    async def on_cleanup(app_instance):
        task = app_instance.get("ts_task")
        if task:
            task.cancel()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    logger.info("Starting E2E server on http://127.0.0.1:%d with static dir %s", port, static_dir)
    web.run_app(app, host="127.0.0.1", port=port, access_log=None)


if __name__ == "__main__":
    run_e2e_server()

