"""Tests for SQLite WAL persistence, existing WEM table preservation, and bucket queries."""
from __future__ import annotations

from datetime import datetime, timedelta
import shutil
from pathlib import Path
import time
from zoneinfo import ZoneInfo
import pytest

from pwa_heizung.db import TelemetryDB


def test_preserves_existing_wem_tables_and_enables_wal(tmp_path: Path):
    import sqlite3

    test_db_path = tmp_path / "telemetry.db"
    with sqlite3.connect(test_db_path) as raw:
        raw.executescript(
            """
            CREATE TABLE waermemenge_monat (
                monat TEXT NOT NULL,
                kategorie TEXT NOT NULL,
                kwh REAL NOT NULL,
                PRIMARY KEY (monat, kategorie)
            );
            CREATE TABLE waermemenge_jahr (
                jahr TEXT NOT NULL,
                kategorie TEXT NOT NULL,
                kwh REAL NOT NULL,
                PRIMARY KEY (jahr, kategorie)
            );
            INSERT INTO waermemenge_monat (monat, kategorie, kwh) VALUES
                ('2025-11', 'Heizung', 1500.0),
                ('2025-11', 'Warmwasser', 220.0),
                ('2025-11', 'Gesamt', 1720.0);
            INSERT INTO waermemenge_jahr (jahr, kategorie, kwh) VALUES
                ('2025', 'Heizung', 13200.0),
                ('2025', 'Warmwasser', 2400.0),
                ('2025', 'Gesamt', 15600.0);
            """
        )

    db = TelemetryDB(test_db_path)
    db.init_schema()

    health = db.check_health()
    assert health["db_ok"] is True
    assert health["journal_mode"].lower() == "wal"

    energy = db.get_energy_summary()
    assert len(energy["monthly"]) == 3
    assert len(energy["yearly"]) == 3


def test_telemetry_insert_and_history_bucketing(tmp_path: Path):
    db = TelemetryDB(tmp_path / "test.db")
    db.init_schema()

    base_ts = 1760000000
    for i in range(10):
        db.insert_telemetry(
            {
                "timestamp": base_ts + i * 60,
                "vorlauf_temp": 42.0 + i * 0.5,
                "ruecklauf_temp": 34.0 + i * 0.3,
                "hk1_vorlauf_temp": 33.5,
                "hk1_vorlauf_soll": 34.0,
                "hk1_raum_soll": 21.0,
                "hk1_raum_ist": None,
                "warmwasser_temp": 54.8,
                "warmwasser_soll": 55.0,
                "aussen_temp": 8.5,
                "abgas_temp": 41.2,
                "modulation": 32.0,
                "flamme": 1,
                "pumpe_leistung": 45.0,
                "volumenstrom_lh": 420.0,
                "geblaese_rpm": 2400,
                "ionisation_ua": None,
                "wasserdruck_bar": 1.64,
                "starts": 22648 + (1 if i > 5 else 0),
                "betriebsstunden": 18081.0,
                "betriebsstunden_ww": None,
                "waermemenge_kwh": 46.23,
                "waermemenge_heizen_kwh": 35.79,
                "waermemenge_ww_kwh": 10.44,
                "waermeleistung_kw": 5.8,
                "betriebsmodus": 2,
                "ww_push_aktiv": 0,
                "heizkurve_steilheit": 1.15,
                "heizkurve_verschiebung": 0.0,
                "fehlercode": 0,
            }
        )

    latest = db.get_latest_telemetry()
    assert latest is not None
    assert latest["timestamp"] == base_ts + 9 * 60
    assert latest["wasserdruck_bar"] == 1.64

    hist = db.get_history(range_key="24h", now_ts=base_ts + 600)
    assert len(hist["timestamps"]) == 10
    assert len(hist["vorlauf"]) == 10
    assert hist["vorlauf"][0] == 42.0
    assert hist["vorlauf"][-1] == 46.5


def test_parameter_baseline_preserves_initial_value(tmp_path: Path):
    db = TelemetryDB(tmp_path / "baseline.db")
    db.init_schema()

    db.upsert_baseline(
        param_key="hk1_raumsoll_normal",
        capi_mi="02",
        capi_mx="00",
        capi_ox="253a",
        capi_os="02",
        capi_vs="0002",
        raw_hex="00d2",
        decoded=21.0,
        now_ts=1000,
    )
    # Subsequent update changes last_raw_hex / last_decoded, but MUST NOT overwrite initial_raw_hex!
    db.upsert_baseline(
        param_key="hk1_raumsoll_normal",
        capi_mi="02",
        capi_mx="00",
        capi_ox="253a",
        capi_os="02",
        capi_vs="0002",
        raw_hex="00dc",
        decoded=22.0,
        now_ts=2000,
    )

    baselines = db.get_baselines()
    b = baselines["hk1_raumsoll_normal"]
    assert b["initial_raw_hex"] == "00d2"
    assert b["initial_decoded"] == 21.0
    assert b["last_raw_hex"] == "00dc"
    assert b["last_decoded"] == 22.0


@pytest.mark.asyncio
async def test_all_45_capi_parameters_persisted_on_poll(tmp_path: Path):
    from pwa_heizung.capi import DecodedFrame
    from pwa_heizung.catalog import PARAMETERS
    from pwa_heizung.collector import TelemetryCollector

    assert len(PARAMETERS) == 45

    class FakeCapi:
        async def read_parameters(self, params):
            out = {}
            for idx, p in enumerate(params, start=1):
                if p.key == "sg_fehlerblock":
                    out[p.key] = DecodedFrame(
                        cm=2,
                        mi=p.mi,
                        mx=p.mx,
                        ox=p.ox,
                        os=p.os,
                        vs=8,
                        raw_hex="ffff010300010700",
                        raw_int=0,
                        decoded=0.0,
                    )
                else:
                    out[p.key] = DecodedFrame(
                        cm=2,
                        mi=p.mi,
                        mx=p.mx,
                        ox=p.ox,
                        os=p.os,
                        vs=p.vs,
                        raw_hex="0010",
                        raw_int=idx,
                        decoded=float(idx),
                    )
            return out

    db = TelemetryDB(tmp_path / "full45.db")
    db.init_schema()
    collector = TelemetryCollector(capi_client=FakeCapi(), db=db, poll_interval_s=60)
    await collector.poll_once()

    latest = db.get_latest_telemetry()
    assert latest is not None
    # Verify newly added full-catalog columns are persisted in SQLite
    for col in (
        "sg_systembetriebsart",
        "sg_waermeanforderung_hz",
        "sg_waermeanforderung_ww",
        "sg_fehlerblock_hex",
        "hk1_betriebsart_aktuell",
        "hk1_status",
        "hk1_sowi_umschaltung",
        "hk1_raumsoll_komfort",
        "hk1_raumsoll_normal",
        "hk1_raumsoll_absenk",
        "hk1_vorlaufsoll_komfort",
        "hk1_vorlaufsoll_normal",
        "hk1_vorlaufsoll_absenk",
        "ww_status",
        "ww_betriebsart",
        "ww_soll_normal",
        "ww_soll_absenk",
        "ww_pumpe",
        "wtc_brennerphase",
        "wtc_vorlaufsoll",
        "wtc_betriebsphase",
        "wtc_zeit_bis_wartung",
        "wtc_wartungsintervall",
    ):
        assert latest[col] is not None, f"Column {col} was not persisted in telemetry"


def test_wem_csv_import_and_daily_monthly_yearly_energy_evaluation(tmp_path: Path):
    db = TelemetryDB(tmp_path / "wem_import.db")
    db.init_schema()

    csv_dir = tmp_path / "csv_fixtures"
    csv_dir.mkdir()
    (csv_dir / "waermemengen_monate.csv").write_text(
        "monat;kategorie;datum;kwh\n"
        "2025-11;Heizung;2025-11-01;1600.0\n"
        "2025-11;Warmwasser;2025-11-01;220.0\n"
        "2025-11;Gesamt;2025-11-01;1820.0\n"
        "2025-12;Heizung;2025-12-01;2100.0\n"
        "2025-12;Warmwasser;2025-12-01;240.0\n"
        "2025-12;Gesamt;2025-12-01;2340.0\n",
        encoding="utf-8",
    )
    (csv_dir / "waermemengen_jahre.csv").write_text(
        "jahr;kategorie;datum;kwh\n"
        "2024;Heizung;2024-01-01;12000.0\n"
        "2024;Warmwasser;2024-01-01;2200.0\n"
        "2024;Gesamt;2024-01-01;14200.0\n"
        "2025;Heizung;2025-01-01;13500.0\n"
        "2025;Warmwasser;2025-01-01;2400.0\n"
        "2025;Gesamt;2025-01-01;15900.0\n",
        encoding="utf-8",
    )

    stats = db.import_wem_csv_exports(csv_dir)
    assert stats["imported_months"] == 6
    assert stats["imported_years"] == 6

    # Also test importing boiler /sd/DLOG_ACT.CSV format
    dlog_sample = (
        "DP-Nr;DP01;DP02;DP03\r\n"
        "MI;09;09;09\r\n"
        "Date;Value\r\n"
        "25.10.26 12:01:25;46,2;35,8;10,4;;;;;;;;;;;;;;;;;\r\n"
    )
    dlog_count = db.import_dlog_csv_text(dlog_sample)
    assert dlog_count == 3

    summary = db.get_energy_summary()
    assert len(summary["monthly"]) == 6
    assert len(summary["monthly_pivoted"]) == 2
    assert len(summary["yearly"]) == 6
    assert len(summary["yearly_pivoted"]) == 2
    assert len(summary["daily_pivoted"]) >= 1

    day_25 = next(d for d in summary["daily_pivoted"] if d["datum"] == "2026-10-25")
    assert day_25["gesamt_kwh"] == 46.2
    assert day_25["heizung_kwh"] == 35.8
    assert day_25["warmwasser_kwh"] == 10.4


def test_historical_context_evaluation(tmp_path: Path):
    db = TelemetryDB(tmp_path / "hist_test.db")
    db.init_schema()

    # Empty DB
    assert db.get_historical_context() == {}

    base_ts = 1760000000
    # Seed 24h worth of points (e.g. 24h ago to now)
    # T-24h
    db.insert_telemetry({
        "timestamp": base_ts - 86400,
        "flamme": 0,
        "starts": 1000,
        "betriebsstunden": 500.0,
        "wasserdruck_bar": 1.50,
        "vorlauf_temp": 30.0,
        "hk1_vorlauf_temp": 28.0,
    })
    # T-15m
    db.insert_telemetry({
        "timestamp": base_ts - 900,
        "flamme": 0,
        "starts": 1010,
        "betriebsstunden": 508.0,
        "wasserdruck_bar": 1.60,
        "vorlauf_temp": 35.0,
        "hk1_vorlauf_temp": 32.0,
    })
    # T-10m: flame turned on
    db.insert_telemetry({
        "timestamp": base_ts - 600,
        "flamme": 1,
        "starts": 1012,
        "betriebsstunden": 509.0,
        "wasserdruck_bar": 1.70,
        "vorlauf_temp": 40.0,
        "hk1_vorlauf_temp": 36.0,
    })
    # Now
    db.insert_telemetry({
        "timestamp": base_ts,
        "flamme": 1,
        "starts": 1012,
        "betriebsstunden": 510.0,
        "wasserdruck_bar": 1.65,
        "vorlauf_temp": 42.0,
        "hk1_vorlauf_temp": 37.0,
    })

    ctx = db.get_historical_context(base_ts)
    assert ctx["current_flamme"] == 1
    # Flame transition from 0 to 1 was at base_ts - 600 (10 mins ago)
    assert ctx["flame_duration_min"] == 10.0
    # Starts 24h: 1012 - 1000 = 12
    assert ctx["starts_24h"] == 12
    # Hours 24h: 510.0 - 500.0 = 10.0 h
    assert ctx["hours_24h"] == 10.0
    # Avg run 24h: 10.0 * 60 / 12 = 50.0 min
    assert ctx["avg_run_24h_min"] == 50.0
    # Avg run lifetime: 510.0 * 60 / 1012 = 30.2 min
    assert ctx["avg_run_lifetime_min"] == 30.2
    # Pressure 24h: min 1.50, max 1.70, delta 0.20
    assert ctx["pressure_24h_min"] == 1.50
    assert ctx["pressure_24h_max"] == 1.70
    assert ctx["pressure_24h_delta"] == 0.20
    # Gradient 15m: kessel 42 - 35 = +7.0 K, hk1 37 - 32 = +5.0 K
    assert ctx["grad_kessel_15m"] == 7.0
    assert ctx["grad_hk1_15m"] == 5.0


def test_historical_context_pressure_spike_drop_and_8h_window(tmp_path: Path):
    """Verify single-sample drops (> 0.25 bar) are captured and smoothed by rolling 3P median."""
    db = TelemetryDB(tmp_path / "spike_test.db")
    db.init_schema()

    base_ts = 1760000000

    # 1. T-20h (Baseline evening)
    db.insert_telemetry({
        "timestamp": base_ts - 72000,
        "wasserdruck_bar": 1.62,
        "vorlauf_temp": 45.0,
        "starts": 100,
        "betriebsstunden": 100.0,
        "flamme": 0,
    })
    # 2. T-19h (19:48 equivalent before valve switch)
    db.insert_telemetry({
        "timestamp": base_ts - 68400,
        "wasserdruck_bar": 1.60,
        "vorlauf_temp": 68.0,
        "starts": 101,
        "betriebsstunden": 101.0,
        "flamme": 1,
    })
    # 3. T-19h + 60s: Single-sample drop on WW valve switch to 0.99 bar
    db.insert_telemetry({
        "timestamp": base_ts - 68340,
        "wasserdruck_bar": 0.99,
        "vorlauf_temp": 67.5,
        "starts": 101,
        "betriebsstunden": 101.02,
        "flamme": 1,
    })
    # 4. T-19h + 120s: Pressure recovers immediately to 1.61 bar
    db.insert_telemetry({
        "timestamp": base_ts - 68280,
        "wasserdruck_bar": 1.61,
        "vorlauf_temp": 40.0,
        "starts": 101,
        "betriebsstunden": 101.03,
        "flamme": 0,
    })
    # 5. T-6h (Inside 8h night window): Resting night pressure 1.58 bar @ 26.0 °C
    db.insert_telemetry({
        "timestamp": base_ts - 21600,
        "wasserdruck_bar": 1.58,
        "vorlauf_temp": 26.0,
        "starts": 101,
        "betriebsstunden": 101.03,
        "flamme": 0,
    })
    # 6. T-2h (Inside 8h night window): Sustained daytime heating pressure 1.64 bar @ 42.0 °C
    db.insert_telemetry({
        "timestamp": base_ts - 7200,
        "wasserdruck_bar": 1.64,
        "vorlauf_temp": 42.0,
        "starts": 102,
        "betriebsstunden": 102.5,
        "flamme": 1,
    })
    db.insert_telemetry({
        "timestamp": base_ts - 7140,
        "wasserdruck_bar": 1.64,
        "vorlauf_temp": 42.1,
        "starts": 102,
        "betriebsstunden": 102.52,
        "flamme": 1,
    })
    # 7. Now
    db.insert_telemetry({
        "timestamp": base_ts,
        "wasserdruck_bar": 1.63,
        "vorlauf_temp": 38.0,
        "starts": 102,
        "betriebsstunden": 103.0,
        "flamme": 1,
    })

    ctx = db.get_historical_context(base_ts)

    # Raw 24h min must reflect the 0.99 bar drop and include timestamp and temp
    assert ctx["pressure_24h_min"] == 0.99
    assert ctx["pressure_24h_min_ts"] == base_ts - 68340
    assert ctx["pressure_24h_min_temp"] == 67.5
    assert ctx["pressure_24h_max"] == 1.64
    assert ctx["pressure_24h_delta"] == 0.65

    # Drops list must capture the single-sample drop with WW switch context
    assert ctx["pressure_drops_count_24h"] == 1
    assert len(ctx["pressure_drops_24h"]) == 1
    drop = ctx["pressure_drops_24h"][0]
    assert drop["pressure"] == 0.99
    assert drop["timestamp"] == base_ts - 68340
    assert drop["temp"] == 67.5
    assert drop["is_ww_switch"] is True

    # Cleaned 24h (rolling 3P median after excluding 0.99): single 1.58 point is smoothed
    assert ctx["pressure_clean_24h_min"] == 1.60
    assert ctx["pressure_clean_24h_max"] == 1.64
    assert ctx["pressure_clean_24h_delta"] == 0.04  # Well within <= 0.35 bar

    # 8h night window: isolated from the 19h-ago drop
    assert ctx["pressure_8h_min"] == 1.58
    assert ctx["pressure_8h_min_ts"] == base_ts - 21600
    assert ctx["pressure_8h_min_temp"] == 26.0
    assert ctx["pressure_8h_max"] == 1.64
    assert ctx["pressure_8h_delta"] == 0.06
    assert ctx["pressure_drops_count_8h"] == 0
    assert ctx["pressure_clean_8h_delta"] <= 0.06
    assert ctx["pressure_drops_count_7d"] == 1
    assert ctx["pressure_clean_7d_min"] == 1.60
    assert ctx["pressure_clean_7d_max"] == 1.64
    assert ctx["pressure_clean_7d_delta"] == 0.04


def test_daily_energy_vortag_date_attribution_and_backfill(tmp_path: Path):
    """Verify that daily energy registers (Vortag) are persisted with target date (dt - 1 day) and backfilled efficiently."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    berlin_tz = ZoneInfo("Europe/Berlin")

    db = TelemetryDB(tmp_path / "vortag_test.db")
    db.init_schema()

    # Telemetry poll recorded on 2026-10-28 10:00:00 Europe/Berlin
    poll_dt = datetime(2026, 10, 28, 10, 0, 0, tzinfo=berlin_tz)
    poll_ts = int(poll_dt.timestamp())

    # Row carries completed heat from yesterday (2026-10-27)
    db.insert_telemetry({
        "timestamp": poll_ts,
        "waermemenge_kwh": 52.4,
        "waermemenge_heizen_kwh": 41.2,
        "waermemenge_ww_kwh": 11.2,
    })

    summary = db.get_energy_summary()
    daily = summary["daily_pivoted"]
    assert len(daily) == 1
    # Target date MUST be 2026-10-27 (yesterday), NOT 2026-10-28 (today)
    assert daily[0]["datum"] == "2026-10-27"
    assert daily[0]["gesamt_kwh"] == 52.4
    assert daily[0]["heizung_kwh"] == 41.2
    assert daily[0]["warmwasser_kwh"] == 11.2





def test_gateway_reboot_does_not_overwrite_daily_energy_or_pressure_minimum(tmp_path: Path):
    """A mid-day boiler reboot resets the Vortag registers and emits one 0.0 bar poll."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "reboot.db")
    db.init_schema()
    t_before = int(datetime(2026, 10, 30, 10, 0, tzinfo=tz).timestamp())
    t_reboot = int(datetime(2026, 10, 30, 11, 3, tzinfo=tz).timestamp())
    t_after = int(datetime(2026, 10, 30, 11, 10, tzinfo=tz).timestamp())

    db.insert_telemetry({"timestamp": t_before, "waermemenge_kwh": 76.92, "waermemenge_heizen_kwh": 66.61,
                         "waermemenge_ww_kwh": 10.31, "wasserdruck_bar": 1.62, "vorlauf_temp": 40.0})
    db.insert_telemetry({"timestamp": t_reboot, "wasserdruck_bar": 0.0, "vorlauf_temp": None})
    db.insert_telemetry({"timestamp": t_after, "waermemenge_kwh": 0.59, "waermemenge_heizen_kwh": 0.59,
                         "waermemenge_ww_kwh": 0.0, "wasserdruck_bar": 1.61, "vorlauf_temp": 39.0})

    day = db.get_energy_summary()["daily_pivoted"][0]
    assert day["datum"] == "2026-10-29"
    assert (day["gesamt_kwh"], day["heizung_kwh"], day["warmwasser_kwh"]) == (76.92, 66.61, 10.31)

    ctx = db.get_historical_context(now_ts=t_after + 60)
    assert ctx["pressure_24h_min"] == 1.61
    assert ctx["pressure_8h_min"] == 1.61
    assert ctx["pressure_7d_min"] == 1.61


def test_midnight_rollover_poll_does_not_overwrite_daytime_vortag_energy(tmp_path: Path):
    """Verify that a 23:59 poll (premature boiler rollover to a higher value) does NOT overwrite a 12:00 daytime value."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "midnight_drift.db")
    db.init_schema()

    # 1. Daytime poll at 12:00 on 2026-11-05 carries true completed energy for 2026-11-04 (62.67 kWh)
    ts_noon = int(datetime(2026, 11, 5, 12, 0, 0, tzinfo=tz).timestamp())
    db.insert_telemetry(
        {
            "timestamp": ts_noon,
            "waermemenge_heizen_kwh": 57.42,
            "waermemenge_ww_kwh": 5.25,
            "waermemenge_kwh": 62.67,
        }
    )

    # 2. Premature boiler rollover poll at 23:59:48 on 2026-11-05 already reports 2026-11-05's higher total (68.45 kWh)
    ts_midnight_drift = int(datetime(2026, 11, 5, 23, 59, 48, tzinfo=tz).timestamp())
    db.insert_telemetry(
        {
            "timestamp": ts_midnight_drift,
            "waermemenge_heizen_kwh": 63.19,
            "waermemenge_ww_kwh": 5.26,
            "waermemenge_kwh": 68.45,
        }
    )

    # Also test CEST rollover at 22:59 and early-morning 00:05 transition window
    ts_cest_drift = int(datetime(2026, 11, 5, 22, 59, 10, tzinfo=tz).timestamp())
    db.insert_telemetry(
        {
            "timestamp": ts_cest_drift,
            "waermemenge_heizen_kwh": 99.0,
            "waermemenge_ww_kwh": 10.0,
            "waermemenge_kwh": 109.0,
        }
    )

    summary = db.get_energy_summary()
    day_04 = next(d for d in summary["daily_pivoted"] if d["datum"] == "2026-11-04")
    assert day_04["heizung_kwh"] == 57.42
    assert day_04["warmwasser_kwh"] == 5.25
    assert day_04["gesamt_kwh"] == 62.67

    # 3. Verify import_wem_csv_exports() repairs a previously corrupted waermemenge_tag row from stable telemetry
    conn = db.connect()
    conn.execute(
        "UPDATE waermemenge_tag SET kwh = 68.45 WHERE datum = '2026-11-04' AND kategorie = 'Gesamt';"
    )
    conn.execute(
        "UPDATE waermemenge_tag SET kwh = 63.19 WHERE datum = '2026-11-04' AND kategorie = 'Heizung';"
    )
    conn.commit()

    db.import_wem_csv_exports(tmp_path)
    repaired = db.get_energy_summary()
    day_04_repaired = next(d for d in repaired["daily_pivoted"] if d["datum"] == "2026-11-04")
    assert day_04_repaired["heizung_kwh"] == 57.42
    assert day_04_repaired["warmwasser_kwh"] == 5.25
    assert day_04_repaired["gesamt_kwh"] == 62.67


def test_db_creates_secure_permissions_0600(tmp_path: Path):
    """MAJ-01 regression: DB parent dir (when newly created) is 0700 and DB/WAL/SHM files are 0600."""
    db_dir = tmp_path / "secure_data"
    db_path = db_dir / "telemetry.db"

    db = TelemetryDB(db_path)
    db.init_schema()
    try:
        assert (db_dir.stat().st_mode & 0o777) == 0o700
        assert (db_path.stat().st_mode & 0o777) == 0o600
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                assert (sidecar.stat().st_mode & 0o777) == 0o600
    finally:
        db.close()


def test_maj10_import_wem_does_not_overwrite_historical_totals_after_reboot(tmp_path: Path):
    """MAJ-10 regression: restart backfill must preserve higher historical daily/monthly/yearly totals."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "restart_preserve.db")
    db.init_schema()
    try:
        conn = db.connect()
        conn.execute(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES ('2026-10-15', 'Heizung', 40.0, 1000), ('2026-10-15', 'Warmwasser', 5.2, 1000), ('2026-10-15', 'Gesamt', 45.2, 1000);"
        )
        conn.execute(
            "INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh) VALUES ('2026-10', 'Heizung', '2026-10-01', 820.0), ('2026-10', 'Warmwasser', '2026-10-01', 130.0), ('2026-10', 'Gesamt', '2026-10-01', 950.0);"
        )
        conn.execute(
            "INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh) VALUES ('2026', 'Heizung', '2026-01-01', 9700.0), ('2026', 'Warmwasser', '2026-01-01', 1500.0), ('2026', 'Gesamt', '2026-01-01', 11200.0);"
        )
        # Simulate a post-reboot daytime poll on 2026-10-16 reporting smaller partial values for Vortag 2026-10-15
        ts_daytime = int(datetime(2026, 10, 16, 12, 0, 0, tzinfo=tz).timestamp())
        conn.execute(
            """
            INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh)
            VALUES (?, 3.5, 0.6, 4.1);
            """,
            (ts_daytime,),
        )
        conn.commit()

        db.import_wem_csv_exports(tmp_path)
        summary = db.get_energy_summary()
        day_15 = next(d for d in summary["daily_pivoted"] if d["datum"] == "2026-10-15")
        mon_10 = next(m for m in summary["monthly_pivoted"] if m["monat"] == "2026-10")
        yr_26 = next(y for y in summary["yearly_pivoted"] if y["jahr"] == "2026")
        assert day_15["gesamt_kwh"] == 45.2
        assert day_15["heizung_kwh"] == 40.0
        assert mon_10["gesamt_kwh"] == 950.0
        assert yr_26["gesamt_kwh"] == 11200.0
    finally:
        db.close()


async def test_maj11_persist_poll_snapshot_and_thread_safe_queries_and_close(tmp_path: Path):
    """MAJ-11 regression: batched poll transaction + asyncio.to_thread SQLite reads + clean close."""
    import asyncio

    db = TelemetryDB(tmp_path / "threaded.db")
    db.init_schema()
    now_ts = int(time.time())
    baselines = [
        {
            "param_key": "hk1_raumsoll_normal",
            "capi_mi": "02",
            "capi_mx": "00",
            "capi_ox": "253a",
            "capi_os": "02",
            "capi_vs": "0002",
            "raw_hex": "00d2",
            "decoded": 21.0,
            "now_ts": now_ts,
        },
        {
            "param_key": "ww_soll_normal",
            "capi_mi": "03",
            "capi_mx": "00",
            "capi_ox": "2601",
            "capi_os": "02",
            "capi_vs": "0002",
            "raw_hex": "0226",
            "decoded": 55.0,
            "now_ts": now_ts,
        },
    ]
    row = {
        "timestamp": now_ts,
        "vorlauf_temp": 42.5,
        "ruecklauf_temp": 34.0,
        "wasserdruck_bar": 1.64,
        "fehlercode": 0,
    }
    await asyncio.to_thread(db.persist_poll_snapshot, baselines, row)

    # Concurrent worker-thread reads must NOT raise sqlite3.ProgrammingError
    hist, energy, csv_txt, latest = await asyncio.gather(
        asyncio.to_thread(db.get_history, "24h"),
        asyncio.to_thread(db.get_energy_summary),
        asyncio.to_thread(db.export_telemetry_csv, 100),
        asyncio.to_thread(db.get_latest_telemetry),
    )
    assert len(hist["timestamps"]) == 1
    assert "daily_pivoted" in energy
    assert "42.5" in csv_txt
    assert latest is not None and latest["vorlauf_temp"] == 42.5
    assert len(db.get_baselines()) == 2

    db.close()
    assert len(db._all_conns) == 0


def test_min08_retention_counter_reset_energy_daily_and_history_berlin_tz(tmp_path: Path):
    """MIN-08 regressions: retention, counter-reset deltas, daily summary consistency, Berlin-TZ bucketing, config bounds."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from pwa_heizung.config import AppConfig

    with pytest.raises(ValueError):
        AppConfig(poll_interval_s=120, stale_threshold_s=60, enable_background_poller=False)
    with pytest.raises(ValueError):
        AppConfig(poll_interval_s=0, enable_background_poller=False)

    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "min08.db")
    db.init_schema()
    try:
        # Unknown history range raises ValueError
        with pytest.raises(ValueError):
            db.get_history("bogus_range")

        # 1. Retention: old rows deleted (>730d), mid-age rows downsampled (90d..730d), recent untouched
        now_ts = int(datetime(2026, 10, 28, 12, 0, tzinfo=tz).timestamp())
        very_old_ts = now_ts - 800 * 86400
        mid_bucket = ((now_ts - 100 * 86400) // 900) * 900
        recent_ts = now_ts - 3600

        db.insert_telemetry({"timestamp": very_old_ts, "vorlauf_temp": 30.0})
        db.insert_telemetry({"timestamp": mid_bucket + 60, "vorlauf_temp": 40.0, "flamme": 0, "starts": 10})
        db.insert_telemetry({"timestamp": mid_bucket + 120, "vorlauf_temp": 42.0, "flamme": 1, "starts": 11})
        db.insert_telemetry({"timestamp": mid_bucket + 180, "vorlauf_temp": 44.0, "flamme": 1, "starts": 12})
        db.insert_telemetry({"timestamp": recent_ts, "vorlauf_temp": 55.0})

        conn = db.connect()
        with conn:
            conn.execute(
                "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, ?, ?, ?);",
                ("2024-01-01", "Gesamt", 12.3, very_old_ts),
            )

        stats1 = db.apply_retention(now_ts=now_ts, full_res_days=90, max_days=730)
        assert stats1["deleted_old"] == 1
        assert stats1["downsampled_buckets"] == 1
        assert stats1["deleted_samples"] == 3

        rows_left = conn.execute("SELECT timestamp, vorlauf_temp, flamme, starts FROM telemetry ORDER BY timestamp ASC;").fetchall()
        assert [int(r["timestamp"]) for r in rows_left] == [mid_bucket, recent_ts]
        assert rows_left[0]["vorlauf_temp"] == 42.0
        assert rows_left[0]["flamme"] == 1
        assert rows_left[0]["starts"] == 12
        # Daily energy aggregate table is preserved
        assert conn.execute("SELECT COUNT(*) FROM waermemenge_tag;").fetchone()[0] == 1

        # Repeated run is a no-op
        stats2 = db.apply_retention(now_ts=now_ts, full_res_days=90, max_days=730)
        assert stats2 == {"deleted_old": 0, "downsampled_buckets": 0, "deleted_samples": 0}

        # 2. Counter-reset-safe deltas in get_24h_cycling_stats & get_historical_context
        db2 = TelemetryDB(tmp_path / "min08_reset.db")
        db2.init_schema()
        try:
            t_ref = 1_793_000_000
            for dt_offset, s, h, fl, mod in (
                (-86400, 5000, 1200.0, 1, 40.0),
                (-36000, 5003, 1201.5, 1, 50.0),
                (-18000, 1, 0.5, 1, 60.0),
                (-600, 4, 2.0, 0, 0.0),
            ):
                db2.insert_telemetry({
                    "timestamp": t_ref + dt_offset,
                    "starts": s,
                    "betriebsstunden": h,
                    "flamme": fl,
                    "modulation": mod,
                })
            cyc = db2.get_24h_cycling_stats(now_ts=t_ref)
            assert cyc["starts_24h"] == 7
            assert cyc["runtime_hours_24h"] == 3.5
            ctx = db2.get_historical_context(now_ts=t_ref)
            assert ctx["starts_24h"] == 7
            assert ctx["hours_24h"] == 3.5
        finally:
            db2.close()

        # 3. Energy summary daily matches persisted Vortag (2026-10-27) even after mid-day reboot 0.0
        # 4. get_history("all") buckets 2026-10-28 00:30 CET (= 2026-10-27 23:30 UTC) with 12:00 CET
        db3 = TelemetryDB(tmp_path / "min08_tz.db")
        db3.init_schema()
        try:
            t_early = int(datetime(2026, 10, 28, 0, 30, tzinfo=tz).timestamp())
            t_noon = int(datetime(2026, 10, 28, 10, 0, tzinfo=tz).timestamp())
            t_reboot = int(datetime(2026, 10, 28, 12, 0, tzinfo=tz).timestamp())
            db3.insert_telemetry({
                "timestamp": t_early,
                "vorlauf_temp": 40.0,
            })
            db3.insert_telemetry({
                "timestamp": t_noon,
                "vorlauf_temp": 50.0,
                "waermemenge_kwh": 52.4,
                "waermemenge_heizen_kwh": 41.2,
                "waermemenge_ww_kwh": 11.2,
            })
            db3.insert_telemetry({
                "timestamp": t_reboot,
                "vorlauf_temp": 30.0,
                "waermemenge_kwh": 0.0,
                "waermemenge_heizen_kwh": 0.0,
                "waermemenge_ww_kwh": 0.0,
            })
            summary = db3.get_energy_summary()
            assert summary["daily"]["datum"] == "2026-10-27"
            assert summary["daily"]["gesamt_kwh"] == 52.4
            assert summary["daily"]["heizen_kwh"] == 41.2
            assert summary["daily"]["warmwasser_kwh"] == 11.2

            hist_all = db3.get_history("all", now_ts=t_reboot + 60)
            expected_day_ts = int(datetime(2026, 10, 28, 0, 0, tzinfo=tz).timestamp())
            assert hist_all["timestamps"] == [expected_day_ts]
            assert hist_all["vorlauf"] == [40.0]
        finally:
            db3.close()
    finally:
        db.close()


def test_system_events_crud_and_snapshot_capture(tmp_path: Path):
    """Point 5: Verify record_system_event and get_system_events capture telemetry snapshots."""
    db = TelemetryDB(tmp_path / "events.db")
    db.init_schema()
    try:
        assert db.get_system_events() == []

        # Insert latest telemetry snapshot
        db.insert_telemetry({
            "timestamp": 1763200000,
            "wasserdruck_bar": 1.654,
            "geblaese_rpm": 2180,
            "betriebsstunden": 18204.56,
            "starts": 22780,
        })

        ev1 = db.record_system_event(
            event_type="refill",
            note="Nachgefüllt von 1,35 auf 1,65 bar <script>",
            water_meta="VE-Patrone · 24 µS/cm",
            actor="household",
            timestamp=1763200010,
        )
        assert ev1["id"] == 1
        assert ev1["event_type"] == "refill"
        assert "<" not in ev1["note"]
        assert ev1["water_meta"] == "VE-Patrone · 24 µS/cm"
        assert ev1["pressure_bar"] == 1.65
        assert ev1["fan_rpm"] == 2180.0
        assert ev1["operating_hours"] == 18204.6
        assert ev1["starts"] == 22780

        # Invalid event_type falls back to 'maintenance'
        ev2 = db.record_system_event(
            event_type="unknown_type",
            note="Wartung durchgeführt",
            water_meta="   ",
            timestamp=1763200050,
        )
        assert ev2["event_type"] == "maintenance"
        assert ev2["water_meta"] is None

        events = db.get_system_events(limit=10)
        assert len(events) == 2
        assert events[0]["id"] == ev2["id"]
        assert events[1]["id"] == ev1["id"]
    finally:
        db.close()


def test_history_volumenstrom_and_spreizung_across_ranges(tmp_path: Path):
    """Point 3: Verify get_history returns volumenstrom and spreizung across 24h, 7d, and all ranges."""
    db = TelemetryDB(tmp_path / "hist_hyd.db")
    db.init_schema()
    try:
        base_ts = 1763200200  # divisible by 300
        db.insert_telemetry({
            "timestamp": base_ts,
            "vorlauf_temp": 40.0,
            "ruecklauf_temp": 34.5,
            "volumenstrom_lh": 820.4,
        })
        db.insert_telemetry({
            "timestamp": base_ts + 60,
            "vorlauf_temp": 42.0,
            "ruecklauf_temp": 35.5,
            "volumenstrom_lh": 859.6,
        })

        h_24h = db.get_history("24h", now_ts=base_ts + 120)
        assert h_24h["volumenstrom"] == [820.4, 859.6]
        assert h_24h["spreizung"] == [5.5, 6.5]

        h_7d = db.get_history("7d", now_ts=base_ts + 120)
        assert h_7d["volumenstrom"] == [840.0]
        assert h_7d["spreizung"] == [6.0]

        h_all = db.get_history("all", now_ts=base_ts + 120)
        assert h_all["volumenstrom"] == [840.0]
        assert h_all["spreizung"] == [6.0]
    finally:
        db.close()


def test_24h_cycling_stats_heat_integral_condensing_and_p_crit_low(tmp_path: Path):
    """Points 1, 2, 4: Verify physical 24h heat integral, condensing score, and P_CRIT_LOW counter."""
    db = TelemetryDB(tmp_path / "cyc_diag.db")
    db.init_schema()
    try:
        empty_stats = db.get_24h_cycling_stats(now_ts=1763200000)
        assert empty_stats["integral_total_kwh"] is None
        assert empty_stats["condensing_50_pct"] is None
        assert empty_stats["p_crit_low_count_24h"] == 0
        assert empty_stats["p_crit_low_min_bar_24h"] is None

        base_ts = 1763200000
        # Insert 10 heating samples (60s apart, 6.0 kW each -> 10 * 6.0 * (60/3600) = 1.00 kWh HZ)
        # First 8 have ruecklauf 36.0 (<50°C), 1 has 52.0 (<55°C), 1 has 56.0 (>=55°C)
        rl_temps = [36.0] * 8 + [52.0, 56.0]
        for i in range(10):
            p_bar = 1.05 if i == 3 else (1.12 if i == 7 else 1.50)
            db.insert_telemetry({
                "timestamp": base_ts + i * 60,
                "starts": 100 + (1 if i >= 5 else 0),
                "betriebsstunden": 500.0 + i * 0.016,
                "flamme": 1,
                "modulation": 35.0,
                "vorlauf_temp": 42.0,
                "ruecklauf_temp": rl_temps[i],
                "hk1_vorlauf_temp": 40.0,
                "waermeleistung_kw": 6.0,
                "wasserdruck_bar": p_bar,
                "ww_status": 48,
                "ww_pumpe": 0,
                "hk1_status": 81,
                "ww_push_aktiv": 0,
                "waermemenge_kwh": 0.45,
                "waermemenge_heizen_kwh": 0.45,
                "waermemenge_ww_kwh": 0.0,
            })

        # Add 2 DHW samples (60s apart, 12.0 kW each -> 2 * 12.0 * (60/3600) = 0.40 kWh WW)
        for j in range(2):
            db.insert_telemetry({
                "timestamp": base_ts + (10 + j) * 60,
                "starts": 101,
                "betriebsstunden": 500.2,
                "flamme": 1,
                "modulation": 70.0,
                "vorlauf_temp": 65.0,
                "ruecklauf_temp": 58.0,
                "hk1_vorlauf_temp": 38.0,
                "waermeleistung_kw": 12.0,
                "wasserdruck_bar": 1.52,
                "ww_status": 3,
                "ww_pumpe": 1,
                "hk1_status": 51,
                "ww_push_aktiv": 0,
                "waermemenge_kwh": 0.45,
                "waermemenge_heizen_kwh": 0.45,
                "waermemenge_ww_kwh": 0.0,
            })

        stats = db.get_24h_cycling_stats(now_ts=base_ts + 15 * 60)
        assert stats["integral_hz_kwh"] == 1.0
        assert stats["integral_ww_kwh"] == 0.4
        assert stats["integral_total_kwh"] == 1.4
        assert stats["wem_divergence"] is True
        assert stats["wem_delta_pct"] < -15.0

        # Condensing score evaluated strictly on HZ burner rows (10 rows: 8 < 50°C, 9 < 55°C)
        assert stats["condensing_50_pct"] == 80.0
        assert stats["condensing_55_pct"] == 90.0
        assert stats["avg_hz_ruecklauf_temp"] == 39.6

        # Isolated 1-sample drops (1.05 and 1.12) are debounced and must not count as P_CRIT_LOW
        assert stats["p_crit_low_count_24h"] == 0
        assert stats["p_crit_low_min_bar_24h"] is None
    finally:
        db.close()


def test_24h_cycling_stats_pressure_debouncing_vs_confirmed_crit_low(tmp_path: Path):
    """Verify 1-2 sample WW impulses and transient drops are debounced while >=3 samples <1.20 or <0.85 count."""
    db = TelemetryDB(tmp_path / "cyc_debounce.db")
    db.init_schema()
    try:
        base_ts = 1763200000
        # 1. WW charging followed by 2-sample WW switching impulse (1.02, 1.15) -> must NOT count
        samples = [
            (0, 1.45, 66.0, 32.0, 51, 3, 1, 0),
            (60, 1.02, 66.9, 31.1, 80, 1, 0, 0),
            (120, 1.15, 42.0, 36.0, 80, 1, 0, 0),
            (180, 1.52, 35.0, 33.0, 80, 1, 0, 0),
            # 2. Regular heating: 2 transient samples < 1.20 bar -> must NOT count
            (600, 1.52, 40.0, 38.0, 80, 1, 0, 0),
            (660, 1.14, 40.0, 38.0, 80, 1, 0, 0),
            (720, 1.16, 40.0, 38.0, 80, 1, 0, 0),
            (780, 1.52, 40.0, 38.0, 80, 1, 0, 0),
        ]
        for offset, p_bar, vl, hk1_vl, hk1_st, ww_st, ww_p, ww_push in samples:
            db.insert_telemetry({
                "timestamp": base_ts + offset,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": vl,
                "hk1_vorlauf_temp": hk1_vl,
                "hk1_status": hk1_st,
                "ww_status": ww_st,
                "ww_pumpe": ww_p,
                "ww_push_aktiv": ww_push,
            })

        stats_clean = db.get_24h_cycling_stats(now_ts=base_ts + 800)
        assert stats_clean["p_crit_low_count_24h"] == 0
        assert stats_clean["p_crit_low_min_bar_24h"] is None

        # 3. Confirmed >= 3 consecutive samples < 1.20 bar -> must count (sample #3 counts)
        for idx, p_bar in enumerate((1.14, 1.12, 1.10)):
            db.insert_telemetry({
                "timestamp": base_ts + 1200 + idx * 60,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": 40.0,
                "hk1_vorlauf_temp": 38.0,
                "hk1_status": 80,
                "ww_status": 1,
                "ww_pumpe": 0,
                "ww_push_aktiv": 0,
            })

        stats_crit = db.get_24h_cycling_stats(now_ts=base_ts + 1500)
        assert stats_crit["p_crit_low_count_24h"] == 1
        assert stats_crit["p_crit_low_min_bar_24h"] == 1.10
    finally:
        db.close()


def test_get_recent_pressure_context_window(tmp_path: Path):
    """Verify get_recent_pressure_context returns ordered context dicts strictly inside window_s."""
    db = TelemetryDB(tmp_path / "recent_ctx.db")
    db.init_schema()
    try:
        ref_ts = 1763201000
        for offset, p_bar, ww_st in ((-700, 1.50, 3), (-600, 1.48, 3), (-60, 1.02, 1), (0, 1.46, 1), (60, 1.55, 1)):
            db.insert_telemetry({
                "timestamp": ref_ts + offset,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": 65.0,
                "hk1_vorlauf_temp": 35.0,
                "hk1_status": 80,
                "ww_status": ww_st,
                "ww_pumpe": 1 if ww_st == 3 else 0,
                "ww_push_aktiv": 0,
            })

        ctx = db.get_recent_pressure_context(ref_ts=ref_ts, window_s=600)
        assert [row["timestamp"] for row in ctx] == [ref_ts - 600, ref_ts - 60, ref_ts]
        assert ctx[1]["wasserdruck_bar"] == 1.02
        assert set(ctx[0].keys()) == {
            "timestamp",
            "wasserdruck_bar",
            "vorlauf_temp",
            "hk1_vorlauf_temp",
            "hk1_status",
            "ww_status",
            "ww_pumpe",
            "ww_push_aktiv",
        }
    finally:
        db.close()


def test_historical_context_8h_7d_two_sample_ww_and_live_tail_impulse(tmp_path: Path):
    """Verify 8h/7d 3P-median excludes 2-sample WW switching impulses and open live-tail impulses."""
    db = TelemetryDB(tmp_path / "hist_ww_tail.db")
    db.init_schema()
    try:
        base_ts = 1763200000
        # 2 days ago: normal stable pressure
        db.insert_telemetry({
            "timestamp": base_ts - 2 * 86400,
            "wasserdruck_bar": 1.50,
            "vorlauf_temp": 38.0,
            "hk1_status": 80,
            "ww_status": 1,
            "ww_pumpe": 0,
        })
        # Inside 8h window: stable 1.50 -> WW active -> 2-sample switching impulse (1.02, 1.15) -> recovers 1.48 -> 1.54 -> open live-tail impulse 1.04
        series = [
            (-3600, 1.50, 40.0, 35.0, 80, 1, 0),
            (-3540, 1.49, 67.3, 31.1, 51, 3, 1),
            (-3480, 1.02, 66.9, 31.1, 80, 1, 0),
            (-3420, 1.15, 41.0, 36.0, 80, 1, 0),
            (-3360, 1.48, 36.0, 34.0, 80, 1, 0),
            (-3000, 1.52, 39.0, 37.0, 80, 1, 0),
            (-120, 1.54, 42.0, 38.0, 80, 1, 0),
            (-60, 1.51, 67.0, 32.0, 51, 3, 1),
            (0, 1.04, 66.8, 32.0, 80, 1, 0),
        ]
        for offset, p_bar, vl, hk1_vl, hk1_st, ww_st, ww_p in series:
            db.insert_telemetry({
                "timestamp": base_ts + offset,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": vl,
                "hk1_vorlauf_temp": hk1_vl,
                "hk1_status": hk1_st,
                "ww_status": ww_st,
                "ww_pumpe": ww_p,
                "ww_push_aktiv": 0,
            })

        ctx = db.get_historical_context(now_ts=base_ts)
        # Raw 8h reflects the 1.02 drop
        assert ctx["pressure_8h_min"] == 1.02
        assert ctx["pressure_8h_max"] == 1.54
        assert ctx["pressure_8h_delta"] == 0.52

        # Clean 8h and 7d must exclude both the 2-sample impulse and the open live-tail impulse
        assert ctx["pressure_drops_count_8h"] == 2
        assert all(d["is_ww_switch"] is True for d in ctx["pressure_drops_8h"])
        assert ctx["pressure_clean_8h_min"] >= 1.48
        assert ctx["pressure_clean_8h_delta"] <= 0.06

        assert ctx["pressure_7d_min"] == 1.02
        assert ctx["pressure_drops_count_7d"] == 2
        assert ctx["pressure_clean_7d_min"] >= 1.48
        assert ctx["pressure_clean_7d_delta"] <= 0.06
    finally:
        db.close()


def test_intraday_wem_reset_2026_11_16_and_double_reboot_and_glitch_filter(tmp_path: Path):
    """Verify intra-day WEM counter resets (2026-11-16, 2026-10-30), 1-poll glitch filtering (2026-10-26), and rollups."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "wem_resets.db")
    db.init_schema()
    try:
        conn = db.connect()

        # 1. 2026-10-26: 1-poll bus glitch (61.51 -> 46.20 -> 61.51) must NOT create a second plateau
        for hh, mm, hz, ww, ges in (
            (13, 27, 54.03, 7.48, 61.51),
            (13, 28, 54.03, 7.48, 61.51),
            (13, 29, 35.80, 10.40, 46.20),
            (13, 31, 54.03, 7.48, 61.51),
            (13, 32, 54.03, 7.48, 61.51),
        ):
            ts = int(datetime(2026, 10, 26, hh, mm, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, ?, ?, ?);",
                (ts, hz, ww, ges),
            )

        # 2. 2026-10-30: Double reboot (P_0=76.92 for Oct 29, P_1=36.20 + P_2=0.59 on Oct 30, P_0(Oct 31)=45.14)
        for hh, mm, hz, ww, ges in (
            (10, 50, 66.61, 10.31, 76.92),
            (10, 51, 66.61, 10.31, 76.92),
            (10, 53, 33.53, 2.67, 36.20),
            (10, 54, 33.53, 2.67, 36.20),
            (10, 55, 33.53, 2.67, 36.20),
            (11, 10, 0.59, 0.00, 0.59),
            (11, 11, 0.59, 0.00, 0.59),
            (11, 12, 0.59, 0.00, 0.59),
        ):
            ts = int(datetime(2026, 10, 30, hh, mm, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, ?, ?, ?);",
                (ts, hz, ww, ges),
            )
        for mm in (15, 16, 17):
            ts = int(datetime(2026, 10, 31, 1, mm, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, 33.90, 11.24, 45.14);",
                (ts,),
            )

        # 3. 2026-11-16: Maintenance reboot (P_0=101.75 for Nov 15, 0.0 boot, P_1=23.54, P_0(Nov 17)=46.61)
        for hh, mm, hz, ww, ges in (
            (8, 34, 89.52, 12.23, 101.75),
            (8, 35, 89.52, 12.23, 101.75),
            (10, 7, 0.0, 0.0, 0.0),
            (10, 8, 0.0, 0.0, 0.0),
            (10, 9, 21.33, 2.21, 23.54),
            (10, 10, 21.33, 2.21, 23.54),
            (10, 11, 21.33, 2.21, 23.54),
        ):
            ts = int(datetime(2026, 11, 16, hh, mm, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, ?, ?, ?);",
                (ts, hz, ww, ges),
            )
        for mm in (15, 16):
            ts = int(datetime(2026, 11, 17, 1, mm, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, 41.83, 4.78, 46.61);",
                (ts,),
            )
        # Seed prior corrupted state for 2026-11-16 (only 46.61 persisted before fix)
        conn.execute(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES ('2026-11-16', 'Heizung', 41.83, 1000), ('2026-11-16', 'Warmwasser', 4.78, 1000), ('2026-11-16', 'Gesamt', 46.61, 1000);"
        )
        conn.commit()

        db.import_wem_csv_exports(tmp_path)
        # Second call must be idempotent
        db.import_wem_csv_exports(tmp_path)

        summary = db.get_energy_summary()
        by_day = {d["datum"]: d for d in summary["daily_pivoted"]}

        assert by_day["2026-10-25"]["gesamt_kwh"] == 61.51
        assert "2026-10-26" not in by_day

        assert by_day["2026-10-29"]["gesamt_kwh"] == 76.92
        assert by_day["2026-10-30"] == {
            "datum": "2026-10-30",
            "heizung_kwh": 68.02,
            "warmwasser_kwh": 13.91,
            "gesamt_kwh": 81.93,
        }

        assert by_day["2026-11-15"]["gesamt_kwh"] == 101.75
        assert by_day["2026-11-16"] == {
            "datum": "2026-11-16",
            "heizung_kwh": 63.16,
            "warmwasser_kwh": 6.99,
            "gesamt_kwh": 70.15,
        }

        by_month = {m["monat"]: m for m in summary["monthly_pivoted"]}
        assert by_month["2026-11"]["gesamt_kwh"] == 171.90
        assert by_month["2026-11"]["heizung_kwh"] == 152.68
        assert by_month["2026-11"]["warmwasser_kwh"] == 19.22
    finally:
        db.close()


def test_realtime_upsert_requires_two_poll_confirmation_for_intraday_reset(tmp_path: Path):
    """Verify _upsert_daily_energy_conn requires >=2 polls before latching a new reset plateau."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "realtime_reset.db")
    db.init_schema()
    try:
        # Normal morning polls for Vortag 2026-11-15
        for mm in (0, 1):
            db.insert_telemetry({
                "timestamp": int(datetime(2026, 11, 16, 8, mm, tzinfo=tz).timestamp()),
                "waermemenge_heizen_kwh": 89.52,
                "waermemenge_ww_kwh": 12.23,
                "waermemenge_kwh": 101.75,
            })

        # Boot poll (0.0) + single unconfirmed reset poll (23.54, count == 1)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 16, 10, 7, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 0.0,
            "waermemenge_ww_kwh": 0.0,
            "waermemenge_kwh": 0.0,
        })
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 16, 10, 9, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 21.33,
            "waermemenge_ww_kwh": 2.21,
            "waermemenge_kwh": 23.54,
        })

        by_day_1 = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert "2026-11-16" not in by_day_1

        # Second confirming poll (count == 2) latches 23.54 onto 2026-11-16
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 16, 10, 10, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 21.33,
            "waermemenge_ww_kwh": 2.21,
            "waermemenge_kwh": 23.54,
        })
        by_day_2 = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert by_day_2["2026-11-16"]["gesamt_kwh"] == 23.54

        # Next day rollover poll adds P_0(2026-11-17) = 46.61 -> 70.15 kWh for 2026-11-16
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 17, 1, 0, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 41.83,
            "waermemenge_ww_kwh": 4.78,
            "waermemenge_kwh": 46.61,
        })
        by_day_3 = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert by_day_3["2026-11-16"] == {
            "datum": "2026-11-16",
            "heizung_kwh": 63.16,
            "warmwasser_kwh": 6.99,
            "gesamt_kwh": 70.15,
        }
    finally:
        db.close()


def test_vpt_integral_plausibility_guard_prevents_overcounting(tmp_path: Path):
    """Verify VPT daily integral plausibility guard keeps P_0(D+1) if plateau sum exceeds 1.6x integral (>20 kWh excess)."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "vpt_guard.db")
    db.init_schema()
    try:
        conn = db.connect()
        # Seed 2026-11-16 with 8 hours of 5.0 kW active heating -> VPT integral = 40.0 kWh
        # plus two bogus reset plateaus summing to 95.0 kWh (> 1.6 * 40.0 = 64.0 and 95 - 40 = 55 > 20)
        start_ts = int(datetime(2026, 11, 16, 1, 0, tzinfo=tz).timestamp())
        for step in range(480):  # 480 * 60s = 8 hours
            ts = start_ts + step * 60
            if step < 100:
                hz, ww, ges = 90.0, 10.0, 100.0
            elif step < 200:
                hz, ww, ges = 45.0, 5.0, 50.0
            else:
                hz, ww, ges = 40.0, 5.0, 45.0
            conn.execute(
                """
                INSERT INTO telemetry (
                    timestamp, flamme, modulation, waermeleistung_kw,
                    waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh
                ) VALUES (?, 1, 50.0, 5.0, ?, ?, ?);
                """,
                (ts, hz, ww, ges),
            )

        # Next day P_0(2026-11-17) = 42.0 kWh (plausible vs 40.0 kWh integral)
        for mm in (15, 16):
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, 37.0, 5.0, 42.0);",
                (int(datetime(2026, 11, 17, 1, mm, tzinfo=tz).timestamp()),),
            )
        conn.commit()

        db.import_wem_csv_exports(tmp_path)
        by_day = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert by_day["2026-11-16"]["gesamt_kwh"] == 42.0
    finally:
        db.close()


def test_live_tail_below_switching_floor_not_filtered_as_ww_switch(tmp_path: Path):
    """Verify a severe live-tail pressure drop (<0.85 bar) is NOT masked as a 3-way-valve switching impulse."""
    db = TelemetryDB(tmp_path / "severe_tail.db")
    db.init_schema()
    try:
        base_ts = 1763400000
        samples = [
            (base_ts, 1.55, 65.0, 3),
            (base_ts + 60, 1.54, 66.0, 3),
            (base_ts + 120, 0.72, 66.5, 1),
        ]
        for ts, press, vtemp, ww_st in samples:
            db.insert_telemetry({
                "timestamp": ts,
                "wasserdruck_bar": press,
                "vorlauf_temp": vtemp,
                "hk1_vorlauf_temp": 32.0,
                "ww_status": ww_st,
                "ww_pumpe": 1 if ww_st == 3 else 0,
                "hk1_status": 51 if ww_st == 3 else 80,
                "ww_push_aktiv": 0,
            })
        ctx = db.get_historical_context(now_ts=base_ts + 120)
        assert ctx["pressure_drops_count_8h"] == 0
        assert ctx["pressure_8h_min"] == 0.72
        assert ctx["pressure_clean_8h_min"] == 1.13
    finally:
        db.close()


def test_historical_context_berlin_yesterday_and_dst_transitions(tmp_path: Path):
    """Verify Berlin calendar-yesterday [00:00, 24:00) boundaries across 25h fall-back and 23h spring-forward DST days."""
    tz = ZoneInfo("Europe/Berlin")

    # Case A: 25-hour fall-back DST day (2026-10-25)
    db_fall = TelemetryDB(tmp_path / "dst_fall.db")
    db_fall.init_schema()
    try:
        samples_fall = [
            (int(datetime(2026, 10, 24, 23, 59, tzinfo=tz).timestamp()), -20.0),  # before yesterday
            (int(datetime(2026, 10, 25, 0, 0, tzinfo=tz).timestamp()), 4.0),     # start of yesterday (inclusive)
            (int(datetime(2026, 10, 25, 2, 30, fold=0, tzinfo=tz).timestamp()), 2.0),  # CEST
            (int(datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=tz).timestamp()), 0.0),  # CET (0.0 C preserved)
            (int(datetime(2026, 10, 25, 23, 59, tzinfo=tz).timestamp()), 6.0),   # end of yesterday
            (int(datetime(2026, 10, 26, 0, 0, tzinfo=tz).timestamp()), 30.0),    # today midnight (exclusive)
        ]
        for ts, temp in samples_fall:
            db_fall.insert_telemetry({"timestamp": ts, "aussen_temp": temp})

        now_fall = int(datetime(2026, 10, 26, 10, 0, tzinfo=tz).timestamp())
        ctx_fall = db_fall.get_historical_context(now_ts=now_fall)
        assert ctx_fall["yesterday_date"] == "2026-10-25"
        assert ctx_fall["aussen_temp_yesterday_samples"] == 4
        assert ctx_fall["aussen_temp_yesterday_min"] == 0.0
        assert ctx_fall["aussen_temp_yesterday_max"] == 6.0
        assert ctx_fall["aussen_temp_yesterday_avg"] == 3.0
    finally:
        db_fall.close()

    # Case B: 23-hour spring-forward DST day (2026-03-29)
    db_spring = TelemetryDB(tmp_path / "dst_spring.db")
    db_spring.init_schema()
    try:
        samples_spring = [
            (int(datetime(2026, 3, 28, 23, 59, tzinfo=tz).timestamp()), -15.0),
            (int(datetime(2026, 3, 29, 0, 0, tzinfo=tz).timestamp()), 5.0),
            (int(datetime(2026, 3, 29, 1, 59, tzinfo=tz).timestamp()), 3.0),
            (int(datetime(2026, 3, 29, 3, 0, tzinfo=tz).timestamp()), 7.0),
            (int(datetime(2026, 3, 29, 23, 59, tzinfo=tz).timestamp()), 9.0),
            (int(datetime(2026, 3, 30, 0, 0, tzinfo=tz).timestamp()), 25.0),
        ]
        for ts, temp in samples_spring:
            db_spring.insert_telemetry({"timestamp": ts, "aussen_temp": temp})

        now_spring = int(datetime(2026, 3, 30, 8, 0, tzinfo=tz).timestamp())
        ctx_spring = db_spring.get_historical_context(now_ts=now_spring)
        assert ctx_spring["yesterday_date"] == "2026-03-29"
        assert ctx_spring["aussen_temp_yesterday_samples"] == 4
        assert ctx_spring["aussen_temp_yesterday_min"] == 3.0
        assert ctx_spring["aussen_temp_yesterday_max"] == 9.0
        assert ctx_spring["aussen_temp_yesterday_avg"] == 6.0
    finally:
        db_spring.close()


def test_historical_context_rolling_weather_null_zero_and_7d_scan_boundary(tmp_path: Path):
    """Verify rolling 24h/7d outdoor stats (NULL skipped, 0.0 preserved) and strict [t_7d, ts_ref] pressure slice."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "weather_roll.db")
    db.init_schema()
    try:
        now_ts = int(datetime(2026, 11, 18, 18, 0, tzinfo=tz).timestamp())
        t_7d = now_ts - 7 * 86400
        t_24h = now_ts - 86400

        # Inside [win7_start_ts, t_7d): must NOT leak into rolling 7d weather or pressure_7d_*
        early_ts = int(datetime(2026, 11, 11, 10, 0, tzinfo=tz).timestamp())
        assert early_ts < t_7d
        db.insert_telemetry({
            "timestamp": early_ts,
            "aussen_temp": -10.0,
            "wasserdruck_bar": 0.80,
            "vorlauf_temp": 40.0,
        })

        # Inside [t_7d, t_24h)
        db.insert_telemetry({"timestamp": t_7d, "aussen_temp": 0.0, "wasserdruck_bar": 1.60, "vorlauf_temp": 40.0})
        db.insert_telemetry({"timestamp": t_7d + 3600, "aussen_temp": 10.0, "wasserdruck_bar": 1.62, "vorlauf_temp": 41.0})
        db.insert_telemetry({"timestamp": t_7d + 7200, "aussen_temp": 5.0, "wasserdruck_bar": None})

        # Inside [t_24h, now_ts]
        db.insert_telemetry({"timestamp": t_24h, "aussen_temp": 0.0, "wasserdruck_bar": 1.64, "vorlauf_temp": 42.0})
        db.insert_telemetry({"timestamp": t_24h + 60, "aussen_temp": None, "wasserdruck_bar": 1.65, "vorlauf_temp": 42.0})
        db.insert_telemetry({"timestamp": now_ts, "aussen_temp": 6.0, "wasserdruck_bar": 1.66, "vorlauf_temp": 43.0})

        ctx = db.get_historical_context(now_ts=now_ts)
        assert ctx["aussen_temp_24h_min"] == 0.0
        assert ctx["aussen_temp_24h_max"] == 6.0
        assert ctx["aussen_temp_24h_avg"] == 3.0

        assert ctx["aussen_temp_7d_min"] == 0.0
        assert ctx["aussen_temp_7d_max"] == 10.0
        assert ctx["aussen_temp_7d_avg"] == 4.2

        # Pressure 7d windows stay strictly inside [t_7d, now_ts]
        assert ctx["pressure_7d_min"] == 1.60
        assert ctx["pressure_clean_7d_min"] >= 1.60

        # Non-finite values passed directly to _analyze_pressure_window are safely ignored
        nan_res = TelemetryDB._analyze_pressure_window([
            {"timestamp": now_ts - 60, "wasserdruck_bar": float("nan")},
            {"timestamp": now_ts, "wasserdruck_bar": float("inf")},
            (now_ts + 60, float("nan")),
        ])
        assert nan_res["raw_min"] is None
        assert nan_res["clean_min"] is None
    finally:
        db.close()


def test_historical_context_heating_index_wem_ssot_fallback_clamp_and_zero(tmp_path: Path):
    """Verify waermemenge_tag SSOT, fallback to telemetry, 7d filtering, mild clamp, and zero-heating yesterday."""
    tz = ZoneInfo("Europe/Berlin")

    # 1. waermemenge_tag SSOT + 7d filtering
    db = TelemetryDB(tmp_path / "heating_ssot.db")
    db.init_schema()
    try:
        conn = db.connect()
        # Day -6 (2026-11-10): valid 50.0 kWh, default raum_ref 21.0, aussen 11.0 -> dt=10.0 -> 5.0
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp) VALUES (?, 11.0);",
            (int(datetime(2026, 11, 10, 12, 0, tzinfo=tz).timestamp()),),
        )
        # Day -5 (2026-11-11): 0.0 kWh -> excluded from 7d mean
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp) VALUES (?, 16.0);",
            (int(datetime(2026, 11, 11, 12, 0, tzinfo=tz).timestamp()),),
        )
        # Day -4 (2026-11-12): missing aussen_temp -> excluded from 7d mean
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp) VALUES (?, NULL);",
            (int(datetime(2026, 11, 12, 12, 0, tzinfo=tz).timestamp()),),
        )
        # Day -3 (2026-11-13): valid 30.0 kWh, raum 21.0, aussen 11.0 -> dt=10.0 -> 3.0
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, 11.0, 21.0);",
            (int(datetime(2026, 11, 13, 12, 0, tzinfo=tz).timestamp()),),
        )
        # Day 0 / Vortag (2026-11-16): repaired 63.16 kWh in waermemenge_tag vs lower 41.83 in telemetry
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, 11.5, 21.5);",
            (int(datetime(2026, 11, 16, 12, 0, tzinfo=tz).timestamp()),),
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, waermemenge_heizen_kwh) VALUES (?, 10.0, 41.83);",
            (int(datetime(2026, 11, 17, 10, 0, tzinfo=tz).timestamp()),),
        )
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, 1000);",
            [
                ("2026-11-10", 50.0),
                ("2026-11-11", 0.0),
                ("2026-11-12", 40.0),
                ("2026-11-13", 30.0),
                ("2026-11-16", 63.16),
            ],
        )
        conn.commit()

        ctx = db.get_historical_context(now_ts=int(datetime(2026, 11, 17, 12, 0, tzinfo=tz).timestamp()))
        assert ctx["yesterday_date"] == "2026-11-16"
        assert ctx["heating_kwh_yesterday"] == 63.16
        assert ctx["heating_index_yesterday_raum_ref"] == 21.5
        assert ctx["heating_index_yesterday_dt"] == 10.0
        assert ctx["heating_index_yesterday_clamped"] is False
        assert ctx["heating_index_yesterday"] == 6.32
        assert ctx["heating_index_7d_days"] == 3
        # Unrounded mean: (5.0 + 3.0 + 6.316) / 3 = 4.772 -> 4.77
        assert ctx["heating_index_7d_avg"] == 4.77
    finally:
        db.close()

    # 2. Fallback to ref_row.waermemenge_heizen_kwh + pre-rollover guard
    db_fb = TelemetryDB(tmp_path / "heating_fallback.db")
    db_fb.init_schema()
    try:
        conn = db_fb.connect()
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, 11.0, 21.0);",
            (int(datetime(2026, 11, 16, 12, 0, tzinfo=tz).timestamp()),),
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, waermemenge_heizen_kwh) VALUES (?, 10.0, 45.0);",
            (int(datetime(2026, 11, 17, 9, 0, tzinfo=tz).timestamp()),),
        )
        # Later day row must NOT be used when querying historical now_ts on 2026-11-17
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, waermemenge_heizen_kwh) VALUES (?, 9.0, 55.0);",
            (int(datetime(2026, 11, 18, 9, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()

        ctx_mid = db_fb.get_historical_context(now_ts=int(datetime(2026, 11, 17, 12, 0, tzinfo=tz).timestamp()))
        assert ctx_mid["heating_kwh_yesterday"] == 45.0
        assert ctx_mid["heating_index_yesterday"] == 4.5
        assert ctx_mid["heating_index_7d_days"] == 1
        assert ctx_mid["heating_index_7d_avg"] == 4.5

        # Pre-rollover on 2026-11-17 00:05 when latest row <= now_ts is from 2026-11-16
        ctx_pre = db_fb.get_historical_context(now_ts=int(datetime(2026, 11, 17, 0, 5, tzinfo=tz).timestamp()))
        assert ctx_pre["heating_kwh_yesterday"] is None
        assert ctx_pre["heating_index_yesterday"] is None
    finally:
        db_fb.close()

    # 3. Mild-day denominator clamp (max(2.0, ...)) & zero-heating yesterday (0.0)
    db_mild = TelemetryDB(tmp_path / "heating_mild.db")
    db_mild.init_schema()
    try:
        conn = db_mild.connect()
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, 20.5, 21.0);",
            (int(datetime(2026, 11, 16, 12, 0, tzinfo=tz).timestamp()),),
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, waermemenge_heizen_kwh) VALUES (?, 19.0, 4.0);",
            (int(datetime(2026, 11, 17, 10, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()

        ctx_clamped = db_mild.get_historical_context(now_ts=int(datetime(2026, 11, 17, 12, 0, tzinfo=tz).timestamp()))
        assert ctx_clamped["heating_index_yesterday_clamped"] is True
        assert ctx_clamped["heating_index_yesterday_dt"] == 2.0
        assert ctx_clamped["heating_index_yesterday"] == 2.0

        # Zero heating yesterday -> 0.0 index, excluded from 7d mean
        conn.execute(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES ('2026-11-16', 'Heizung', 0.0, 1000);"
        )
        conn.commit()
        ctx_zero = db_mild.get_historical_context(now_ts=int(datetime(2026, 11, 17, 12, 0, tzinfo=tz).timestamp()))
        assert ctx_zero["heating_kwh_yesterday"] == 0.0
        assert ctx_zero["heating_index_yesterday"] == 0.0
        assert ctx_zero["heating_index_yesterday_clamped"] is True
        assert ctx_zero["heating_index_7d_days"] == 0
        assert ctx_zero["heating_index_7d_avg"] is None
    finally:
        db_mild.close()


def test_historical_context_24h_pressure_anomalies_and_cycling_consistency(tmp_path: Path):
    """Verify shared 24h evaluate_water_pressure anomaly classification and consistency with get_24h_cycling_stats."""
    db = TelemetryDB(tmp_path / "pressure_anomalies.db")
    db.init_schema()
    try:
        base_ts = 1763200000
        samples = [
            # Normal optimal & tolerance (NOT anomalies)
            (0, 1.60, 40.0, 35.0, 80, 1, 0, 0),
            (60, 1.95, 42.0, 36.0, 80, 1, 0, 0),
            # WW charging with NULL pressure (must preserve WW cooldown in window_buf) -> 2-sample WW impulse (1.02, 1.15)
            (300, None, 66.0, 32.0, 51, 3, 1, 0),
            (360, 1.02, 42.0, 34.0, 80, 1, 0, 0),
            (420, 1.15, 40.0, 34.0, 80, 1, 0, 0),
            (480, 1.55, 38.0, 34.0, 80, 1, 0, 0),
            # Real Modus A low (2 samples)
            (1000, 1.40, 40.0, 38.0, 80, 1, 0, 0),
            (1060, 1.35, 40.0, 38.0, 80, 1, 0, 0),
            # Real Modus A sustained drop < 1.20 (first 2 -> low, 3rd -> critical_low)
            (2000, 1.18, 40.0, 38.0, 80, 1, 0, 0),
            (2060, 1.15, 40.0, 38.0, 80, 1, 0, 0),
            (2120, 1.12, 40.0, 38.0, 80, 1, 0, 0),
            # Real elevated & critical_high (2 high)
            (3000, 2.20, 45.0, 40.0, 80, 1, 0, 0),
            (3060, 2.42, 45.0, 40.0, 80, 1, 0, 0),
        ]
        for offset, p_bar, vl, hk1_vl, hk1_st, ww_st, ww_p, ww_push in samples:
            db.insert_telemetry({
                "timestamp": base_ts + offset,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": vl,
                "hk1_vorlauf_temp": hk1_vl,
                "hk1_status": hk1_st,
                "ww_status": ww_st,
                "ww_pumpe": ww_p,
                "ww_push_aktiv": ww_push,
            })

        now_ts = base_ts + 3100
        ctx = db.get_historical_context(now_ts=now_ts)
        cyc = db.get_24h_cycling_stats(now_ts=now_ts)

        assert ctx["pressure_24h_crit_low_count"] == 1
        assert ctx["pressure_24h_low_count"] == 4
        assert ctx["pressure_24h_high_count"] == 2
        assert ctx["pressure_24h_anomaly_count"] == 7
        assert ctx["pressure_24h_anomaly_min_bar"] == 1.12
        assert ctx["pressure_24h_anomaly_max_bar"] == 2.42

        assert cyc["p_crit_low_count_24h"] == ctx["pressure_24h_crit_low_count"] == 1
        assert cyc["p_crit_low_min_bar_24h"] == 1.12
    finally:
        db.close()


def test_historical_context_pressure_matches_analyze_pressure_window(tmp_path: Path):
    """Verify prepared single-pass pressure summary matches _analyze_pressure_window() across 24h, 8h, and 7d."""
    db = TelemetryDB(tmp_path / "pressure_equiv.db")
    db.init_schema()
    try:
        now_ts = 1763485200
        t_7d = now_ts - 7 * 86400
        t_24h = now_ts - 86400
        t_8h = now_ts - 8 * 3600

        samples = [
            # Before t_7d (must not affect rows_7d)
            (t_7d - 3600, 0.90, 40.0, 35.0, 80, 1, 0),
            # 7d window (outside 24h): tie plateau + 1-sample WW impulse
            (t_7d, 1.58, 39.0, 34.0, 80, 1, 0),
            (t_7d + 60, 1.58, 41.0, 34.0, 80, 1, 0),
            (t_7d + 120, 1.56, 66.0, 32.0, 51, 3, 1),
            (t_7d + 180, 1.01, 65.5, 32.0, 80, 1, 0),
            (t_7d + 240, 1.60, 42.0, 35.0, 80, 1, 0),
            (t_7d + 300, None, 42.0, 35.0, 80, 1, 0),
            (t_7d + 360, 0.0, 42.0, 35.0, 80, 1, 0),
            # 24h window (outside 8h): 2-sample WW impulse + plateau max tie
            (t_24h, 1.65, 44.0, 36.0, 80, 1, 0),
            (t_24h + 60, 1.65, 45.0, 36.0, 80, 1, 0),
            (t_24h + 120, 1.55, 67.0, 31.0, 51, 3, 1),
            (t_24h + 180, 1.05, 66.5, 31.0, 80, 1, 0),
            (t_24h + 240, 1.18, 43.0, 35.0, 80, 1, 0),
            (t_24h + 300, 1.59, 40.0, 35.0, 80, 1, 0),
            # 8h window: non-WW single-sample drop + recovery
            (t_8h, 1.61, 38.0, 34.0, 80, 1, 0),
            (t_8h + 60, 1.62, 38.5, 34.0, 80, 1, 0),
            (t_8h + 120, 1.30, 38.5, 34.0, 80, 1, 0),
            (t_8h + 180, 1.60, 38.2, 34.0, 80, 1, 0),
            (now_ts, 1.61, 38.4, 34.0, 80, 1, 0),
        ]
        for ts, p_bar, vl, hk1_vl, hk1_st, ww_st, ww_p in samples:
            db.insert_telemetry({
                "timestamp": ts,
                "wasserdruck_bar": p_bar,
                "vorlauf_temp": vl,
                "hk1_vorlauf_temp": hk1_vl,
                "hk1_status": hk1_st,
                "ww_status": ww_st,
                "ww_pumpe": ww_p,
                "ww_push_aktiv": 0,
            })

        ctx = db.get_historical_context(now_ts=now_ts)
        conn = db.connect()
        rows_7d = conn.execute(
            """
            SELECT timestamp, wasserdruck_bar, vorlauf_temp, hk1_vorlauf_temp,
                   hk1_status, ww_status, ww_pumpe, ww_push_aktiv
            FROM telemetry
            WHERE timestamp BETWEEN ? AND ?
            ORDER BY timestamp ASC;
            """,
            (t_7d, now_ts),
        ).fetchall()

        w24 = TelemetryDB._analyze_pressure_window(rows_7d, ts_start=t_24h)
        w8 = TelemetryDB._analyze_pressure_window(rows_7d, ts_start=t_8h)
        w7 = TelemetryDB._analyze_pressure_window(rows_7d, ts_start=None)

        for label, win in (("24h", w24), ("8h", w8)):
            assert ctx[f"pressure_{label}_min"] == win["raw_min"]
            assert ctx[f"pressure_{label}_min_ts"] == win["raw_min_ts"]
            assert ctx[f"pressure_{label}_min_temp"] == win["raw_min_temp"]
            assert ctx[f"pressure_{label}_max"] == win["raw_max"]
            assert ctx[f"pressure_{label}_max_ts"] == win["raw_max_ts"]
            assert ctx[f"pressure_{label}_max_temp"] == win["raw_max_temp"]
            assert ctx[f"pressure_{label}_delta"] == win["raw_delta"]
            assert ctx[f"pressure_clean_{label}_min"] == win["clean_min"]
            assert ctx[f"pressure_clean_{label}_min_ts"] == win["clean_min_ts"]
            assert ctx[f"pressure_clean_{label}_min_temp"] == win["clean_min_temp"]
            assert ctx[f"pressure_clean_{label}_max"] == win["clean_max"]
            assert ctx[f"pressure_clean_{label}_max_ts"] == win["clean_max_ts"]
            assert ctx[f"pressure_clean_{label}_max_temp"] == win["clean_max_temp"]
            assert ctx[f"pressure_clean_{label}_delta"] == win["clean_delta"]
            assert ctx[f"pressure_drops_{label}"] == win["drops"]
            assert ctx[f"pressure_drops_count_{label}"] == win["drops_count"]

        assert ctx["pressure_7d_min"] == w7["raw_min"]
        assert ctx["pressure_7d_max"] == w7["raw_max"]
        assert ctx["pressure_7d_delta"] == w7["raw_delta"]
        assert ctx["pressure_clean_7d_min"] == w7["clean_min"]
        assert ctx["pressure_clean_7d_max"] == w7["clean_max"]
        assert ctx["pressure_clean_7d_delta"] == w7["clean_delta"]
        assert ctx["pressure_drops_7d"] == w7["drops"]
        assert ctx["pressure_drops_count_7d"] == w7["drops_count"]

        # Edge cases: empty, future ts_start, 1-point, 2-point, and heterogeneous dict rows
        assert TelemetryDB._analyze_pressure_window([])["raw_min"] is None
        assert TelemetryDB._analyze_pressure_window(rows_7d, ts_start=now_ts + 1)["raw_min"] is None
        assert TelemetryDB._analyze_pressure_window([{"timestamp": 100, "wasserdruck_bar": 1.55}])["clean_min"] == 1.55
        res_2 = TelemetryDB._analyze_pressure_window([
            {"timestamp": 100, "wasserdruck_bar": 1.60, "vorlauf_temp": 40.0},
            {"timestamp": 160, "wasserdruck_bar": 1.52},
        ])
        assert (res_2["clean_min"], res_2["clean_max"], res_2["clean_min_ts"]) == (1.52, 1.60, 160)
    finally:
        db.close()


def test_heating_efficiency_ssot_parity_exclusions_clamping_and_partial_month(tmp_path: Path):
    """ADR 0006 AC-2: Verify 0.00 kWh/K SSOT parity with get_historical_context(), exclusions, clamping, and partial month."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "eff_ssot.db")
    db.init_schema()
    try:
        conn = db.connect()
        # Partial month 2026-10:
        # 2026-10-24 has 35.79 kWh in waermemenge_tag but 0 aussen_temp samples -> MUST be excluded from daily & Oct sum
        # 2026-10-25..31 have 7 valid days summing to 397.20 kWh
        oct_days = [
            ("2026-10-24", 35.79, None, None),
            ("2026-10-25", 54.03, 11.0, 21.0),
            ("2026-10-26", 58.17, 10.5, 21.0),
            ("2026-10-27", 56.00, 10.0, 21.0),
            ("2026-10-28", 48.37, 12.0, 21.0),
            ("2026-10-29", 66.61, 8.5, 21.0),
            ("2026-10-30", 68.02, 8.0, 21.0),
            ("2026-10-31", 46.00, 11.8, 21.0),
        ]
        # November 2026 days including:
        # - 0.0 kWh non-heating day (2026-11-11) -> excluded
        # - Mild day with T_raum - avg_out < 2.0 K (2026-11-12: raum 21.0, aussen 20.2 -> raw_dt 0.8 -> clamped to 2.0 K)
        # - Reboot-repaired maintenance day (2026-11-16 = 63.16 kWh)
        # - Yesterday (2026-11-17 = 60.20 kWh, raum 21.0, aussen 11.0 -> dt 10.0 K -> 6.02 kWh/K)
        # - Running current day (2026-11-18 = 25.00 kWh) -> MUST be excluded everywhere
        nov_days = [
            ("2026-11-10", 52.00, 11.0, 21.0),
            ("2026-11-11", 0.00, 15.0, 21.0),
            ("2026-11-12", 10.00, 20.2, 21.0),
            ("2026-11-13", 55.00, 10.0, 21.0),
            ("2026-11-14", 58.00, 9.4, 21.0),
            ("2026-11-15", 89.52, 5.0, 21.0),
            ("2026-11-16", 63.16, 10.0, 21.5),
            ("2026-11-17", 60.20, 11.0, 21.0),
            ("2026-11-18", 25.00, 9.0, 21.0),
        ]

        for d_str, kwh_val, out_t, raum_t in oct_days + nov_days:
            conn.execute(
                "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, 1000);",
                (d_str, kwh_val),
            )
            dt_obj = datetime.strptime(d_str, "%Y-%m-%d")
            ts_noon = int(datetime(dt_obj.year, dt_obj.month, dt_obj.day, 12, 0, tzinfo=tz).timestamp())
            if out_t is not None:
                conn.execute(
                    "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, ?, ?);",
                    (ts_noon, out_t, raum_t),
                )
        # Partial telemetry row on 2026-11-17 (aussen_temp IS NULL, hk1_raumsoll_normal = 21.0)
        # verifies get_historical_context and get_heating_efficiency collect identical room setpoint rows
        ts_1117_late = int(datetime(2026, 11, 17, 18, 0, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, NULL, 21.0);",
            (ts_1117_late,),
        )
        conn.commit()

        now_ts = int(datetime(2026, 11, 18, 14, 0, tzinfo=tz).timestamp())
        ctx = db.get_historical_context(now_ts=now_ts)
        eff = db.get_heating_efficiency(now_ts=now_ts)

        assert eff["today_berlin"] == "2026-11-18"
        assert eff["season_label"] == "2026/27"
        assert eff["season_start"] == "2026-09-01"

        # 1. Exact SSOT parity (0.00 kWh/K difference) between get_historical_context and get_heating_efficiency
        daily_by_date = {d["datum"]: d for d in eff["daily"]}
        assert "2026-11-17" in daily_by_date
        y_day = daily_by_date["2026-11-17"]
        assert y_day["index_kwh_k"] == ctx["heating_index_yesterday"] == 6.02
        assert abs(y_day["index_kwh_k"] - ctx["heating_index_yesterday"]) == 0.0
        assert y_day["delta_t_k"] == ctx["heating_index_yesterday_dt"] == 10.0
        assert y_day["t_raum_ref_c"] == ctx["heating_index_yesterday_raum_ref"] == 21.0
        assert y_day["clamped"] == ctx["heating_index_yesterday_clamped"] is False

        assert eff["summary"]["days_7d"] == ctx["heating_index_7d_days"] == 6
        assert eff["summary"]["avg_7d_kwh_k"] == ctx["heating_index_7d_avg"]
        assert abs(eff["summary"]["avg_7d_kwh_k"] - ctx["heating_index_7d_avg"]) == 0.0

        # 2. Exclusions: running today (2026-11-18), 0-kWh day (2026-11-11), and 0-sample day (2026-10-24)
        assert "2026-11-18" not in daily_by_date
        assert "2026-11-11" not in daily_by_date
        assert "2026-10-24" not in daily_by_date

        # 3. Mild-day denominator clamping on 2026-11-12
        mild_day = daily_by_date["2026-11-12"]
        assert mild_day["clamped"] is True
        assert mild_day["delta_t_k"] == 2.0
        assert mild_day["index_kwh_k"] == 5.0

        # 4. Partial month 2026-10 sums heating_kwh strictly across the 7 evaluated heating_days (397.20 kWh)
        months_by_key = {m["monat"]: m for m in eff["months"]}
        assert [m["monat"] for m in eff["months"]] == ["2026-11", "2026-10"]
        oct_m = months_by_key["2026-10"]
        assert oct_m["label"] == "Okt. 2026"
        assert oct_m["heating_days"] == 7
        assert oct_m["heating_kwh"] == 397.2
        assert oct_m["trend_pct"] is None

        nov_m = months_by_key["2026-11"]
        assert nov_m["label"] == "Nov. 2026"
        assert nov_m["heating_days"] == 7
        expected_trend = round(
            ((nov_m["avg_index_kwh_k"] - oct_m["avg_index_kwh_k"]) / oct_m["avg_index_kwh_k"]) * 100.0,
            1,
        )
        assert nov_m["trend_pct"] == expected_trend
    finally:
        db.close()


def test_heating_efficiency_status_bands_dst_and_cache_invalidation(tmp_path: Path):
    """ADR 0006 AC-2 & AC-3: Verify all 4 status bands, DST boundary accuracy, intra-day cache hit, invalidation, and bypass."""
    from datetime import timedelta

    tz = ZoneInfo("Europe/Berlin")

    def _seed_days(db_inst: TelemetryDB, day_specs: list[tuple[str, float, float]]) -> None:
        conn = db_inst.connect()
        conn.execute("DELETE FROM waermemenge_tag;")
        conn.execute("DELETE FROM telemetry;")
        for d_str, kwh_val, out_t in day_specs:
            conn.execute(
                "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, 1000);",
                (d_str, kwh_val),
            )
            dt_obj = datetime.strptime(d_str, "%Y-%m-%d")
            ts_noon = int(datetime(dt_obj.year, dt_obj.month, dt_obj.day, 12, 0, tzinfo=tz).timestamp())
            conn.execute(
                "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, ?, 21.0);",
                (ts_noon, out_t),
            )
        conn.commit()

    db = TelemetryDB(tmp_path / "eff_bands.db")
    db.init_schema()
    try:
        now_ts = int(datetime(2026, 11, 20, 12, 0, tzinfo=tz).timestamp())

        # Band 1: insufficient_baseline (< 8 evaluated days in 30d window)
        specs_short = [
            (f"2026-11-1{i}", 50.0, 11.0) for i in range(3, 10)  # 7 days: Nov 13..19
        ]
        _seed_days(db, specs_short)
        res_short = db.get_heating_efficiency(now_ts=now_ts)
        assert res_short["summary"]["days_30d"] == 7
        assert res_short["summary"]["status"] == "insufficient_baseline"
        assert res_short["summary"]["status_label"] == "Aufbau"
        assert res_short["summary"]["deviation_pct"] is None

        # Band 2: normal (|deviation_pct| <= 10.0 %, e.g. all 10 days at 5.00 kWh/K -> 0.0 %)
        specs_normal = [
            (f"2026-11-{day:02d}", 50.0, 11.0) for day in range(10, 20)  # 10 days: Nov 10..19
        ]
        _seed_days(db, specs_normal)
        res_normal = db.get_heating_efficiency(now_ts=now_ts)
        assert res_normal["summary"]["days_30d"] == 10
        assert res_normal["summary"]["deviation_pct"] == 0.0
        assert res_normal["summary"]["status"] == "normal"
        assert res_normal["summary"]["status_label"] == "Normalbereich"

        # Band 3: improved (deviation_pct < -10.0 %, older days high index 10.0 kWh/K, recent 7d low index 4.0 kWh/K)
        specs_improved = [
            (f"2026-11-{day:02d}", 100.0 if day < 13 else 40.0, 11.0)
            for day in range(5, 20)  # Nov 5..12 (8 days @ 10.0), Nov 13..19 (7 days @ 4.0)
        ]
        _seed_days(db, specs_improved)
        res_improved = db.get_heating_efficiency(now_ts=now_ts)
        assert res_improved["summary"]["status"] == "improved"
        assert res_improved["summary"]["status_label"] == "Sparsamer"
        assert res_improved["summary"]["deviation_pct"] < -10.0

        # Band 4: elevated (deviation_pct > +10.0 %, older days low index 4.0 kWh/K, recent 7d high index 8.0 kWh/K)
        specs_elevated = [
            (f"2026-11-{day:02d}", 40.0 if day < 13 else 80.0, 11.0)
            for day in range(5, 20)
        ]
        _seed_days(db, specs_elevated)
        res_elevated = db.get_heating_efficiency(now_ts=now_ts)
        assert res_elevated["summary"]["status"] == "elevated"
        assert res_elevated["summary"]["status_label"] == "Erhöht"
        assert res_elevated["summary"]["deviation_pct"] > 10.0

        # DST 25-hour fall-back day (2026-10-25) & 23-hour spring-forward day (2026-03-29)
        conn = db.connect()
        conn.execute("DELETE FROM waermemenge_tag;")
        conn.execute("DELETE FROM telemetry;")
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, 2000);",
            [("2026-03-29", 30.0), ("2026-10-25", 36.0)],
        )
        for ts, temp in [
            (int(datetime(2026, 3, 28, 23, 59, tzinfo=tz).timestamp()), -15.0),
            (int(datetime(2026, 3, 29, 0, 0, tzinfo=tz).timestamp()), 5.0),
            (int(datetime(2026, 3, 29, 3, 0, tzinfo=tz).timestamp()), 7.0),
            (int(datetime(2026, 3, 30, 0, 0, tzinfo=tz).timestamp()), 25.0),
            (int(datetime(2026, 10, 24, 23, 59, tzinfo=tz).timestamp()), -20.0),
            (int(datetime(2026, 10, 25, 0, 0, tzinfo=tz).timestamp()), 2.0),
            (int(datetime(2026, 10, 25, 2, 30, fold=0, tzinfo=tz).timestamp()), 3.0),
            (int(datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=tz).timestamp()), 4.0),
            (int(datetime(2026, 10, 26, 0, 0, tzinfo=tz).timestamp()), 30.0),
        ]:
            conn.execute("INSERT INTO telemetry (timestamp, aussen_temp) VALUES (?, ?);", (ts, temp))
        conn.commit()

        res_dst = db.get_heating_efficiency(now_ts=int(datetime(2026, 10, 26, 12, 0, tzinfo=tz).timestamp()))
        dst_by_date = {d["datum"]: d for d in res_dst["daily"]}
        # 2026-03-29: samples 5.0 and 7.0 -> avg 6.0, dt 15.0, kwh 30.0 -> index 2.0
        assert dst_by_date["2026-03-29"]["aussen_samples"] == 2
        assert dst_by_date["2026-03-29"]["avg_outdoor_temp_c"] == 6.0
        assert dst_by_date["2026-03-29"]["index_kwh_k"] == 2.0
        # 2026-10-25: samples 2.0, 3.0, 4.0 -> avg 3.0, dt 18.0, kwh 36.0 -> index 2.0
        assert dst_by_date["2026-10-25"]["aussen_samples"] == 3
        assert dst_by_date["2026-10-25"]["avg_outdoor_temp_c"] == 3.0
        assert dst_by_date["2026-10-25"]["index_kwh_k"] == 2.0

        # Explicit now_ts MUST bypass reading and writing _efficiency_cache
        assert db._efficiency_cache is None

        # Intra-day cache hit when now_ts is None
        cold = db.get_heating_efficiency()
        assert db._efficiency_cache is not None
        sig_initial = db._efficiency_cache[0]

        # Mutate returned dict to prove cache returns a clean copy
        cold["daily"].clear()
        warm = db.get_heating_efficiency()
        assert len(warm["daily"]) == 2
        assert db._efficiency_cache[0] == sig_initial

        # Inserting a telemetry row without changing waermemenge_tag or system_events proves warm cache skips scanning telemetry
        conn.execute(
            "INSERT INTO telemetry (timestamp, aussen_temp) VALUES (?, 5.0);",
            (int(datetime(2026, 10, 25, 14, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()
        warm_skip_telem = db.get_heating_efficiency()
        assert next(d for d in warm_skip_telem["daily"] if d["datum"] == "2026-10-25")["aussen_samples"] == 3

        # Automatic cache invalidation when today_berlin date rolls over
        with db._conn_lock:
            stale_sig = ("2026-10-26", *db._efficiency_cache[0][1:])
            db._efficiency_cache = (stale_sig, db._efficiency_cache[1])
        after_rollover = db.get_heating_efficiency()
        assert db._efficiency_cache[0][0] != "2026-10-26"
        assert next(d for d in after_rollover["daily"] if d["datum"] == "2026-10-25")["aussen_samples"] == 4

        # Restore 3 samples on 2026-10-25 for subsequent assertions
        conn.execute(
            "DELETE FROM telemetry WHERE timestamp = ?;",
            (int(datetime(2026, 10, 25, 14, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()
        db._efficiency_cache = None
        _ = db.get_heating_efficiency()
        sig_initial = db._efficiency_cache[0]

        # Passing explicit now_ts does not overwrite warm cache
        _ = db.get_heating_efficiency(now_ts=int(datetime(2026, 10, 25, 12, 0, tzinfo=tz).timestamp()))
        assert db._efficiency_cache[0] == sig_initial

        # Automatic cache invalidation when waermemenge_tag changes
        conn.execute(
            "UPDATE waermemenge_tag SET kwh = 54.0, updated_at = 3000 WHERE datum = '2026-10-25' AND kategorie = 'Heizung';"
        )
        conn.commit()
        after_tag = db.get_heating_efficiency()
        assert db._efficiency_cache[0] != sig_initial
        sig_after_tag = db._efficiency_cache[0]
        assert next(d for d in after_tag["daily"] if d["datum"] == "2026-10-25")["index_kwh_k"] == 3.0

        # Automatic cache invalidation when system_events (event_type='maintenance') changes
        db.record_system_event(
            event_type="maintenance",
            note="W1-Nachkontrolle Brennerdichtung",
            timestamp=int(datetime(2026, 11, 17, 10, 0, tzinfo=tz).timestamp()),
        )
        after_maint = db.get_heating_efficiency()
        assert db._efficiency_cache[0] != sig_after_tag
        marker_dates = [m["datum"] for m in after_maint["markers"]]
        assert "2026-01-01" in marker_dates
        assert "2026-11-17" in marker_dates

        # Quantified latency budget (Analytics.Efficiency.EndpointLatency): <= 150 ms cold 180-day scan, <= 2 ms warm hit
        conn.execute("DELETE FROM waermemenge_tag;")
        conn.execute("DELETE FROM telemetry;")
        base_day = datetime(2026, 5, 1, 12, 0, tzinfo=tz).date()
        tag_batch = []
        telem_batch = []
        for offset in range(180):
            d_cur = base_day + timedelta(days=offset)
            d_iso = d_cur.isoformat()
            d_start = int(datetime(d_cur.year, d_cur.month, d_cur.day, 0, 0, tzinfo=tz).timestamp())
            tag_batch.append((d_iso, 45.0 + (offset % 10) * 2.5, d_start + 43200))
            for sample_idx in range(24):
                telem_batch.append((d_start + sample_idx * 3600, 4.0 + (offset % 8), 21.0))
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Heizung', ?, ?);",
            tag_batch,
        )
        conn.executemany(
            "INSERT INTO telemetry (timestamp, aussen_temp, hk1_raumsoll_normal) VALUES (?, ?, ?);",
            telem_batch,
        )
        conn.commit()
        db._efficiency_cache = None

        t_cold_0 = time.perf_counter()
        cold_180 = db.get_heating_efficiency()
        cold_ms = (time.perf_counter() - t_cold_0) * 1000.0
        assert sum(m["heating_days"] for m in cold_180["months"]) == 180
        assert cold_ms <= 150.0, f"Expected cold 180d scan <= 150 ms, got {cold_ms:.2f} ms"

        t_warm_0 = time.perf_counter()
        warm_180 = db.get_heating_efficiency()
        warm_ms = (time.perf_counter() - t_warm_0) * 1000.0
        assert sum(m["heating_days"] for m in warm_180["months"]) == 180
        assert warm_ms <= 2.0, f"Expected warm cache hit <= 2 ms, got {warm_ms:.2f} ms"
    finally:
        db.close()


def test_historical_context_ww_normal_case_24h_night_cycles_and_7d():
    """Verify WW 24h min/max/delta, clean 23:00-04:00 standby loss, 2 charging cycles (incl. gap), and 7d energy."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(":memory:")
    db.init_schema()
    try:
        # Reference time: 2026-11-24 14:00 CET
        now_dt = datetime(2026, 11, 24, 14, 0, tzinfo=tz)
        now_ts = int(now_dt.timestamp())

        # Populate 7 completed days (2026-11-17 .. 2026-11-23) via multi-poll inserts on following days
        # Daily WW kWh: [11.0, 12.0, 10.5, 11.5, 12.5, 10.93, 7.52] -> sum = 75.95 / 7 = 10.85 kWh
        daily_ww = [
            (datetime(2026, 11, 18, 10, 0, tzinfo=tz), 11.00),
            (datetime(2026, 11, 19, 10, 0, tzinfo=tz), 12.00),
            (datetime(2026, 11, 20, 10, 0, tzinfo=tz), 10.50),
            (datetime(2026, 11, 21, 10, 0, tzinfo=tz), 11.50),
            (datetime(2026, 11, 22, 10, 0, tzinfo=tz), 12.50),
            (datetime(2026, 11, 23, 10, 0, tzinfo=tz), 10.93),
        ]
        for dt_poll, ww_val in daily_ww:
            db.insert_telemetry({
                "timestamp": int(dt_poll.timestamp()),
                "warmwasser_temp": 52.0,
                "ww_pumpe": 0,
                "sg_waermeanforderung_ww": 0.0,
                "waermemenge_ww_kwh": ww_val,
                "waermemenge_heizen_kwh": 30.0,
                "waermemenge_kwh": round(30.0 + ww_val, 2),
            })

        # 24h series: 2026-11-23 14:00 .. 2026-11-24 14:00 (CET)
        # Minimum at 22:15 (46.8 °C)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 23, 22, 15, tzinfo=tz).timestamp()),
            "warmwasser_temp": 46.8,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
        })

        # Clean undisturbed night window: 2026-11-23 23:00 (51.8 °C) -> 2026-11-24 04:00 (49.7 °C)
        # Delta = -2.1 K over 5.0 h -> -0.42 K/h
        night_start = datetime(2026, 11, 23, 23, 0, tzinfo=tz)
        for step in range(11):  # every 30 min from 23:00 to 04:00
            ts_step = int((night_start + timedelta(minutes=step * 30)).timestamp())
            temp_step = round(51.8 - (2.1 * step / 10.0), 2)
            db.insert_telemetry({
                "timestamp": ts_step,
                "warmwasser_temp": temp_step,
                "ww_pumpe": 0,
                "sg_waermeanforderung_ww": 0.0,
            })

        # Cycle 1: 04:15 .. 04:38 (24 min, with a 1-min gap at 04:25 tolerated)
        c1_start = datetime(2026, 11, 24, 4, 15, tzinfo=tz)
        for m in range(24):
            if m == 10:
                continue  # 1-min missed poll inside cycle 1
            db.insert_telemetry({
                "timestamp": int((c1_start + timedelta(minutes=m)).timestamp()),
                "warmwasser_temp": round(50.0 + m * 0.4, 1),
                "ww_pumpe": 1,
                "sg_waermeanforderung_ww": 62.0,
                "waermemenge_ww_kwh": 7.52,
                "waermemenge_heizen_kwh": 28.0,
                "waermemenge_kwh": 35.52,
            })
        # Inactive right after cycle 1 at 04:39, peak temp at 04:42 (59.8 °C)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 24, 4, 39, tzinfo=tz).timestamp()),
            "warmwasser_temp": 59.4,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
            "waermemenge_ww_kwh": 7.52,
            "waermemenge_heizen_kwh": 28.0,
            "waermemenge_kwh": 35.52,
        })
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 24, 4, 42, tzinfo=tz).timestamp()),
            "warmwasser_temp": 59.8,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
            "waermemenge_ww_kwh": 7.52,
            "waermemenge_heizen_kwh": 28.0,
            "waermemenge_kwh": 35.52,
        })

        # Cycle 2: 05:32 .. 05:55 (24 min, triggered via sg_waermeanforderung_ww > 0 even when ww_pumpe == 0)
        c2_start = datetime(2026, 11, 24, 5, 32, tzinfo=tz)
        for m in range(24):
            db.insert_telemetry({
                "timestamp": int((c2_start + timedelta(minutes=m)).timestamp()),
                "warmwasser_temp": 55.0,
                "ww_pumpe": 0,
                "sg_waermeanforderung_ww": 60.0,
                "waermemenge_ww_kwh": 7.52,
                "waermemenge_heizen_kwh": 28.0,
                "waermemenge_kwh": 35.52,
            })
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 24, 5, 56, tzinfo=tz).timestamp()),
            "warmwasser_temp": 57.5,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
            "waermemenge_ww_kwh": 7.52,
            "waermemenge_heizen_kwh": 28.0,
            "waermemenge_kwh": 35.52,
        })

        # Final poll at now_ts
        db.insert_telemetry({
            "timestamp": now_ts,
            "warmwasser_temp": 52.0,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
            "waermemenge_ww_kwh": 7.52,
            "waermemenge_heizen_kwh": 28.0,
            "waermemenge_kwh": 35.52,
        })

        ctx = db.get_historical_context(now_ts=now_ts)

        # 1. WW 24h temperature band
        assert ctx["ww_temp_24h_min"] == 46.8
        assert ctx["ww_temp_24h_min_ts"] == int(datetime(2026, 11, 23, 22, 15, tzinfo=tz).timestamp())
        assert ctx["ww_temp_24h_max"] == 59.8
        assert ctx["ww_temp_24h_max_ts"] == int(datetime(2026, 11, 24, 4, 42, tzinfo=tz).timestamp())
        assert ctx["ww_temp_24h_delta"] == 13.0

        # 2. WW night standby loss
        assert ctx["ww_night_loss_status"] == "ok"
        assert ctx["ww_night_loss_is_fallback"] is False
        assert ctx["ww_night_loss_start_date"] == "2026-11-23"
        assert ctx["ww_night_loss_end_date"] == "2026-11-24"
        assert ctx["ww_night_loss_start_temp"] == 51.8
        assert ctx["ww_night_loss_end_temp"] == 49.7
        assert ctx["ww_night_loss_delta_k"] == -2.1
        assert ctx["ww_night_loss_rate_k_h"] == -0.42
        assert ctx["ww_night_loss_start_ts"] == int(datetime(2026, 11, 23, 23, 0, tzinfo=tz).timestamp())
        assert ctx["ww_night_loss_end_ts"] == int(datetime(2026, 11, 24, 4, 0, tzinfo=tz).timestamp())

        # 3. WW charging cycles (24h)
        assert ctx["ww_cycles_24h_count"] == 2
        assert ctx["ww_cycles_24h_duration_min"] == 48.0
        assert ctx["ww_cycles_24h_starts"] == [
            int(datetime(2026, 11, 24, 4, 15, tzinfo=tz).timestamp()),
            int(datetime(2026, 11, 24, 5, 32, tzinfo=tz).timestamp()),
        ]

        # 4. WW daily energy (Vortag vs 7d avg)
        assert ctx["ww_kwh_yesterday"] == 7.52
        assert ctx["ww_kwh_7d_days"] == 7
        assert ctx["ww_kwh_7d_avg"] == 10.85
    finally:
        db.close()


def test_historical_context_ww_disturbed_night_fallback_and_unusable():
    """Verify disturbed night window falls back to longest >=2h clean sub-interval in 22:30-04:30 or reports disturbed."""
    tz = ZoneInfo("Europe/Berlin")

    # Case A: Charging at 00:30-00:45 inside 23:00-04:00 -> fallback selects longest clean slot 01:00-04:30 (3.5h)
    db_fb = TelemetryDB(":memory:")
    db_fb.init_schema()
    try:
        conn = db_fb.connect()
        # 22:30 .. 00:25 cooling (1h55m < 2h)
        t0 = datetime(2026, 11, 23, 22, 30, tzinfo=tz)
        for m in range(0, 120, 15):
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (int((t0 + timedelta(minutes=m)).timestamp()), round(52.0 - m * 0.01, 2)),
            )
        # Charging burst 00:30 .. 00:45
        t_chg = datetime(2026, 11, 24, 0, 30, tzinfo=tz)
        for m in (0, 5, 10, 15):
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 1, 60.0);",
                (int((t_chg + timedelta(minutes=m)).timestamp()), round(50.5 + m * 0.5, 2)),
            )
        # Undisturbed cooling 01:00 (58.0 °C) -> 04:30 (55.2 °C): -2.8 K over 3.5 h = -0.80 K/h
        t_cool = datetime(2026, 11, 24, 1, 0, tzinfo=tz)
        for step in range(8):  # 01:00, 01:30, ..., 04:30
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (int((t_cool + timedelta(minutes=step * 30)).timestamp()), round(58.0 - 0.4 * step, 2)),
            )
        now_ts = int(datetime(2026, 11, 24, 12, 0, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 53.0, 0, 0.0);",
            (now_ts,),
        )
        conn.commit()

        ctx = db_fb.get_historical_context(now_ts=now_ts)
        assert ctx["ww_night_loss_status"] == "fallback"
        assert ctx["ww_night_loss_is_fallback"] is True
        assert ctx["ww_night_loss_start_ts"] == int(datetime(2026, 11, 24, 1, 0, tzinfo=tz).timestamp())
        assert ctx["ww_night_loss_end_ts"] == int(datetime(2026, 11, 24, 4, 30, tzinfo=tz).timestamp())
        assert ctx["ww_night_loss_start_temp"] == 58.0
        assert ctx["ww_night_loss_end_temp"] == 55.2
        assert ctx["ww_night_loss_delta_k"] == -2.8
        assert ctx["ww_night_loss_rate_k_h"] == -0.80
    finally:
        db_fb.close()

    # Case B: Unflagged temperature rise (> +1.0 K) with ww_pumpe=0 still triggers fallback
    db_rise = TelemetryDB(":memory:")
    db_rise.init_schema()
    try:
        conn = db_rise.connect()
        pts = [
            (datetime(2026, 11, 23, 23, 0, tzinfo=tz), 50.0),
            (datetime(2026, 11, 23, 23, 30, tzinfo=tz), 49.5),
            (datetime(2026, 11, 24, 0, 0, tzinfo=tz), 53.0),  # +3.5 K unflagged rise
            (datetime(2026, 11, 24, 0, 15, tzinfo=tz), 58.0),  # peak
            (datetime(2026, 11, 24, 1, 15, tzinfo=tz), 56.8),
            (datetime(2026, 11, 24, 2, 15, tzinfo=tz), 55.6),
            (datetime(2026, 11, 24, 3, 15, tzinfo=tz), 54.4),
            (datetime(2026, 11, 24, 4, 15, tzinfo=tz), 53.2),
        ]
        for dt_p, temp_p in pts:
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (int(dt_p.timestamp()), temp_p),
            )
        now_ts = int(datetime(2026, 11, 24, 10, 0, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 51.0, 0, 0.0);",
            (now_ts,),
        )
        conn.commit()

        ctx = db_rise.get_historical_context(now_ts=now_ts)
        assert ctx["ww_night_loss_status"] == "fallback"
        assert ctx["ww_night_loss_is_fallback"] is True
        assert ctx["ww_night_loss_start_temp"] == 58.0
        assert ctx["ww_night_loss_end_temp"] == 53.2
        assert ctx["ww_night_loss_delta_k"] == -4.8
        assert ctx["ww_night_loss_rate_k_h"] == -1.20
    finally:
        db_rise.close()

    # Case C: Repeated charging every 90 min across 22:30-04:30 -> no clean >=2h interval -> "disturbed"
    db_dist = TelemetryDB(":memory:")
    db_dist.init_schema()
    try:
        conn = db_dist.connect()
        t_start = datetime(2026, 11, 23, 22, 30, tzinfo=tz)
        for m in range(0, 361, 15):
            is_chg = 1 if (m % 90 == 0) else 0
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, ?, ?);",
                (int((t_start + timedelta(minutes=m)).timestamp()), 54.0, is_chg, 60.0 if is_chg else 0.0),
            )
        now_ts = int(datetime(2026, 11, 24, 10, 0, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 53.0, 0, 0.0);",
            (now_ts,),
        )
        conn.commit()

        ctx = db_dist.get_historical_context(now_ts=now_ts)
        assert ctx["ww_night_loss_status"] == "disturbed"
        assert ctx["ww_night_loss_delta_k"] is None
        assert ctx["ww_night_loss_rate_k_h"] is None
    finally:
        db_dist.close()

    # Case D: Query before 04:00 (e.g. 02:30) evaluates previous completed night (2026-11-22 23:00 -> 2026-11-23 04:00)
    db_early = TelemetryDB(":memory:")
    db_early.init_schema()
    try:
        conn = db_early.connect()
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 52.0, 0, 0.0);",
            (int(datetime(2026, 11, 22, 23, 0, tzinfo=tz).timestamp()),),
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 50.0, 0, 0.0);",
            (int(datetime(2026, 11, 23, 4, 0, tzinfo=tz).timestamp()),),
        )
        now_early = int(datetime(2026, 11, 24, 2, 30, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 48.0, 0, 0.0);",
            (now_early,),
        )
        conn.commit()

        ctx = db_early.get_historical_context(now_ts=now_early)
        assert ctx["ww_night_loss_status"] == "ok"
        assert ctx["ww_night_loss_start_temp"] == 52.0
        assert ctx["ww_night_loss_end_temp"] == 50.0
        assert ctx["ww_night_loss_rate_k_h"] == -0.40
    finally:
        db_early.close()


def test_historical_context_ww_energy_deduplication_raw_and_tag_ssot():
    """Verify wtc_tageswaerme_ww (waermemenge_ww_kwh) deduplicates multiple polls/day and respects waermemenge_tag SSOT."""
    tz = ZoneInfo("Europe/Berlin")

    # 1. Raw telemetry table ONLY (no waermemenge_tag rows): 20 identical polls on Day 1, 3 on Day 2 (+ 1-poll glitch)
    db_raw = TelemetryDB(":memory:")
    db_raw.init_schema()
    try:
        conn = db_raw.connect()
        # Poll day 2026-11-22 -> represents completed Vortag 2026-11-21 (10.00 kWh, repeated 20x + 1-poll glitch 99.0)
        for h in range(1, 21):
            val = 99.0 if h == 10 else 10.0
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_ww_kwh) VALUES (?, ?);",
                (int(datetime(2026, 11, 22, h, 0, tzinfo=tz).timestamp()), val),
            )
        # Poll day 2026-11-23 -> represents completed Vortag 2026-11-22 (14.00 kWh, repeated 2x)
        for h in (8, 12):
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_ww_kwh) VALUES (?, 14.0);",
                (int(datetime(2026, 11, 23, h, 0, tzinfo=tz).timestamp()),),
            )
        # Poll day 2026-11-24 -> represents completed Vortag 2026-11-23 (6.00 kWh, repeated 5x)
        for h in (6, 8, 10, 12, 14):
            conn.execute(
                "INSERT INTO telemetry (timestamp, waermemenge_ww_kwh) VALUES (?, 6.0);",
                (int(datetime(2026, 11, 24, h, 0, tzinfo=tz).timestamp()),),
            )
        conn.commit()

        now_ts = int(datetime(2026, 11, 24, 15, 0, tzinfo=tz).timestamp())
        ctx = db_raw.get_historical_context(now_ts=now_ts)
        # Equal day weighting: (10.0 + 14.0 + 6.0) / 3 = 10.00 (NOT weighted by poll count 20:2:5!)
        assert ctx["ww_kwh_yesterday"] == 6.0
        assert ctx["ww_kwh_7d_days"] == 3
        assert ctx["ww_kwh_7d_avg"] == 10.0

        # Pre-rollover on 2026-11-24 00:05 when no 2026-11-24 polls exist yet -> yesterday WW is None
        pre_ts = int(datetime(2026, 11, 24, 0, 5, tzinfo=tz).timestamp())
        ctx_pre = db_raw.get_historical_context(now_ts=pre_ts)
        assert ctx_pre["ww_kwh_yesterday"] is None
    finally:
        db_raw.close()

    # 2. waermemenge_tag SSOT takes precedence over lower/post-reboot telemetry values
    db_ssot = TelemetryDB(":memory:")
    db_ssot.init_schema()
    try:
        conn = db_ssot.connect()
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, 'Warmwasser', ?, 1000);",
            [
                ("2026-11-22", 12.0),
                ("2026-11-23", 8.0),
            ],
        )
        # Post-reboot lower value in telemetry on 2026-11-24
        conn.execute(
            "INSERT INTO telemetry (timestamp, waermemenge_ww_kwh) VALUES (?, 2.0);",
            (int(datetime(2026, 11, 24, 12, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()

        ctx = db_ssot.get_historical_context(
            now_ts=int(datetime(2026, 11, 24, 12, 0, tzinfo=tz).timestamp())
        )
        assert ctx["ww_kwh_yesterday"] == 8.0
        assert ctx["ww_kwh_7d_days"] == 2
        assert ctx["ww_kwh_7d_avg"] == 10.0
    finally:
        db_ssot.close()


def test_historical_context_ww_sparse_missing_columns_and_null_safety():
    """Verify missing WW columns, empty DB, NULL values, and single-poll DB never raise exceptions."""
    tz = ZoneInfo("Europe/Berlin")

    # 1. Stripped legacy DB missing WW columns and waermemenge_tag
    db_legacy = TelemetryDB(":memory:")
    conn = db_legacy.connect()
    conn.execute(
        """
        CREATE TABLE telemetry (
            timestamp INTEGER PRIMARY KEY,
            vorlauf_temp REAL,
            hk1_vorlauf_temp REAL,
            wasserdruck_bar REAL,
            flamme INTEGER,
            starts INTEGER,
            betriebsstunden REAL,
            aussen_temp REAL,
            hk1_status INTEGER,
            ww_status INTEGER,
            ww_push_aktiv INTEGER,
            hk1_raumsoll_normal REAL,
            waermemenge_heizen_kwh REAL
        );
        """
    )
    now_ts = int(datetime(2026, 11, 24, 12, 0, tzinfo=tz).timestamp())
    conn.execute(
        "INSERT INTO telemetry (timestamp, vorlauf_temp, flamme) VALUES (?, 40.0, 1);",
        (now_ts,),
    )
    conn.commit()
    try:
        ctx = db_legacy.get_historical_context(now_ts=now_ts)
        assert ctx["ww_temp_24h_min"] is None
        assert ctx["ww_temp_24h_max"] is None
        assert ctx["ww_temp_24h_delta"] is None
        assert ctx["ww_night_loss_status"] == "insufficient"
        assert ctx["ww_night_loss_delta_k"] is None
        assert ctx["ww_cycles_24h_count"] is None
        assert ctx["ww_cycles_24h_starts"] == []
        assert ctx["ww_kwh_yesterday"] is None
        assert ctx["ww_kwh_7d_avg"] is None
        assert ctx["ww_kwh_7d_days"] == 0
    finally:
        db_legacy.close()

    # 2. Standard schema with a single all-NULL WW row
    db_null = TelemetryDB(":memory:")
    db_null.init_schema()
    try:
        db_null.insert_telemetry({"timestamp": now_ts, "vorlauf_temp": 38.0})
        ctx_null = db_null.get_historical_context(now_ts=now_ts)
        assert ctx_null["ww_temp_24h_min"] is None
        assert ctx_null["ww_night_loss_status"] == "insufficient"
        assert ctx_null["ww_cycles_24h_count"] is None
        assert ctx_null["ww_kwh_yesterday"] is None
    finally:
        db_null.close()


def test_historical_context_ww_night_loss_cutoff_boundaries():
    """Verify 04:00 CET cutoff for 06:28, 04:05 (incl. fallback bound), and 03:30 polls across two nights."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(":memory:")
    db.init_schema()
    try:
        conn = db.connect()

        # Night 1 (23./24.11.): 23:00 (51.4 C) -> 04:00 (49.0 C) => -2.4 K, -0.48 K/h
        n1_start = datetime(2026, 11, 23, 23, 0, tzinfo=tz)
        for step in range(11):  # every 30 min
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (
                    int((n1_start + timedelta(minutes=step * 30)).timestamp()),
                    round(51.4 - (2.4 * step / 10.0), 3),
                ),
            )

        # Night 2 (24./25.11.): 23:00 (52.0 C) -> 04:00 (48.4 C) => -3.6 K, -0.72 K/h
        n2_start = datetime(2026, 11, 24, 23, 0, tzinfo=tz)
        for step in range(11):  # every 30 min
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (
                    int((n2_start + timedelta(minutes=step * 30)).timestamp()),
                    round(52.0 - (3.6 * step / 10.0), 3),
                ),
            )

        # Additional polls at 04:05 and 06:28 on 25.11.
        ts_0330 = int(datetime(2026, 11, 25, 3, 30, tzinfo=tz).timestamp())
        ts_0405 = int(datetime(2026, 11, 25, 4, 5, tzinfo=tz).timestamp())
        ts_0628 = int(datetime(2026, 11, 25, 6, 28, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 48.3, 0, 0.0);",
            (ts_0405,),
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 58.0, 0, 0.0);",
            (ts_0628,),
        )
        conn.commit()

        # 1. Poll at 06:28 CET -> evaluates completed Night 2 (24./25.11.)
        ctx_0628 = db.get_historical_context(now_ts=ts_0628)
        assert ctx_0628["ww_night_loss_status"] == "ok"
        assert ctx_0628["ww_night_loss_is_fallback"] is False
        assert ctx_0628["ww_night_loss_start_date"] == "2026-11-24"
        assert ctx_0628["ww_night_loss_end_date"] == "2026-11-25"
        assert ctx_0628["ww_night_loss_start_temp"] == 52.0
        assert ctx_0628["ww_night_loss_end_temp"] == 48.4
        assert ctx_0628["ww_night_loss_delta_k"] == -3.6
        assert ctx_0628["ww_night_loss_rate_k_h"] == -0.72
        assert ctx_0628["ww_night_loss_start_ts"] == int(datetime(2026, 11, 24, 23, 0, tzinfo=tz).timestamp())
        assert ctx_0628["ww_night_loss_end_ts"] == int(datetime(2026, 11, 25, 4, 0, tzinfo=tz).timestamp())

        # 2. Poll at 04:05 CET -> already evaluates just-completed Night 2 (24./25.11.)
        ctx_0405 = db.get_historical_context(now_ts=ts_0405)
        assert ctx_0405["ww_night_loss_status"] == "ok"
        assert ctx_0405["ww_night_loss_is_fallback"] is False
        assert ctx_0405["ww_night_loss_start_date"] == "2026-11-24"
        assert ctx_0405["ww_night_loss_end_date"] == "2026-11-25"
        assert ctx_0405["ww_night_loss_delta_k"] == -3.6
        assert ctx_0405["ww_night_loss_rate_k_h"] == -0.72

        # 3. Poll at 03:30 CET -> ongoing night incomplete, evaluates previous completed Night 1 (23./24.11.)
        ctx_0330 = db.get_historical_context(now_ts=ts_0330)
        assert ctx_0330["ww_night_loss_status"] == "ok"
        assert ctx_0330["ww_night_loss_is_fallback"] is False
        assert ctx_0330["ww_night_loss_start_date"] == "2026-11-23"
        assert ctx_0330["ww_night_loss_end_date"] == "2026-11-24"
        assert ctx_0330["ww_night_loss_start_temp"] == 51.4
        assert ctx_0330["ww_night_loss_end_temp"] == 49.0
        assert ctx_0330["ww_night_loss_delta_k"] == -2.4
        assert ctx_0330["ww_night_loss_rate_k_h"] == -0.48
        assert ctx_0330["ww_night_loss_start_ts"] == int(datetime(2026, 11, 23, 23, 0, tzinfo=tz).timestamp())
        assert ctx_0330["ww_night_loss_end_ts"] == int(datetime(2026, 11, 24, 4, 0, tzinfo=tz).timestamp())
    finally:
        db.close()

    # 2b. Fallback upper-bound check at 04:05 CET: min(now_local, end_date 04:30)
    db_cap = TelemetryDB(":memory:")
    db_cap.init_schema()
    try:
        conn = db_cap.connect()
        # Charging burst at 23:30-23:45 on 24.11., then undisturbed cooling 00:05 -> 04:30 (with polls up to 04:30)
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 55.0, 1, 62.0);",
            (int(datetime(2026, 11, 24, 23, 30, tzinfo=tz).timestamp()),),
        )
        t_start = datetime(2026, 11, 25, 0, 5, tzinfo=tz)
        for step in range(9):  # 00:05, 00:35, ..., 04:05 (4.0 h)
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (
                    int((t_start + timedelta(minutes=step * 30)).timestamp()),
                    round(56.0 - 0.25 * step, 2),
                ),
            )
        # Future row at 04:30 after ts_ref=04:05 must not be included
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 50.0, 0, 0.0);",
            (int(datetime(2026, 11, 25, 4, 30, tzinfo=tz).timestamp()),),
        )
        conn.commit()

        ts_0405 = int(datetime(2026, 11, 25, 4, 5, tzinfo=tz).timestamp())
        ctx_cap = db_cap.get_historical_context(now_ts=ts_0405)
        assert ctx_cap["ww_night_loss_status"] == "fallback"
        assert ctx_cap["ww_night_loss_is_fallback"] is True
        assert ctx_cap["ww_night_loss_start_date"] == "2026-11-24"
        assert ctx_cap["ww_night_loss_end_date"] == "2026-11-25"
        assert ctx_cap["ww_night_loss_start_ts"] == int(datetime(2026, 11, 25, 0, 5, tzinfo=tz).timestamp())
        assert ctx_cap["ww_night_loss_end_ts"] == ts_0405
        assert ctx_cap["ww_night_loss_start_temp"] == 56.0
        assert ctx_cap["ww_night_loss_end_temp"] == 54.0
        assert ctx_cap["ww_night_loss_delta_k"] == -2.0
        assert ctx_cap["ww_night_loss_rate_k_h"] == -0.50
    finally:
        db_cap.close()


def test_historical_context_ww_night_loss_tuesday_legionella_0300():
    """Verify Tuesday 03:00 CET WW charging selects the undisturbed 22:30-03:00 sub-interval of the same night."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(":memory:")
    db.init_schema()
    try:
        conn = db.connect()

        # Previous night (Mon 22./23.11., 23:00-04:00): clean -2.4 K (must NOT be silently used on Tue morning)
        prev_start = datetime(2026, 11, 22, 23, 0, tzinfo=tz)
        for step in range(11):
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (
                    int((prev_start + timedelta(minutes=step * 30)).timestamp()),
                    round(51.4 - (2.4 * step / 10.0), 3),
                ),
            )

        # Tuesday night (23./24.11.):
        # Undisturbed cooling 22:30 (52.0 C) -> 02:45 (50.3 C) over 4.25 h => -1.7 K, -0.40 K/h
        tue_start = datetime(2026, 11, 23, 22, 30, tzinfo=tz)
        for step in range(18):  # 22:30, 22:45, ..., 02:45
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (
                    int((tue_start + timedelta(minutes=step * 15)).timestamp()),
                    round(52.0 - (1.7 * step / 17.0), 3),
                ),
            )
        # Legionella WW charging starts at 03:00 .. 03:45 (65.0 C)
        leg_start = datetime(2026, 11, 24, 3, 0, tzinfo=tz)
        for step in range(4):  # 03:00, 03:15, 03:30, 03:45
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 1, 65.0);",
                (
                    int((leg_start + timedelta(minutes=step * 15)).timestamp()),
                    round(51.5 + step * 4.5, 2),
                ),
            )
        # Post-charge cooling 04:00 .. 04:30 (< 2h) and morning poll at 06:28
        for m_after, temp_after in ((0, 64.8), (5, 64.7), (15, 64.5), (30, 64.3)):
            conn.execute(
                "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, ?, 0, 0.0);",
                (int(datetime(2026, 11, 24, 4, m_after, tzinfo=tz).timestamp()), temp_after),
            )
        ts_0405 = int(datetime(2026, 11, 24, 4, 5, tzinfo=tz).timestamp())
        ts_0628 = int(datetime(2026, 11, 24, 6, 28, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, warmwasser_temp, ww_pumpe, sg_waermeanforderung_ww) VALUES (?, 62.5, 0, 0.0);",
            (ts_0628,),
        )
        conn.commit()

        for poll_ts in (ts_0405, ts_0628):
            ctx = db.get_historical_context(now_ts=poll_ts)
            assert ctx["ww_night_loss_status"] == "fallback"
            assert ctx["ww_night_loss_is_fallback"] is True
            assert ctx["ww_night_loss_start_date"] == "2026-11-23"
            assert ctx["ww_night_loss_end_date"] == "2026-11-24"
            assert ctx["ww_night_loss_start_ts"] == int(datetime(2026, 11, 23, 22, 30, tzinfo=tz).timestamp())
            assert ctx["ww_night_loss_end_ts"] == int(datetime(2026, 11, 24, 2, 45, tzinfo=tz).timestamp())
            assert ctx["ww_night_loss_start_temp"] == 52.0
            assert ctx["ww_night_loss_end_temp"] == 50.3
            assert ctx["ww_night_loss_delta_k"] == -1.7
            assert ctx["ww_night_loss_rate_k_h"] == -0.40
    finally:
        db.close()


def test_falling_daily_energy_after_midnight_overhang_month_boundary(tmp_path: Path):
    """Regression: 00:00 CET pre-rollover overhang at 30.11.->01.12. must never poison waermemenge_tag or averages."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "nov_dec_rollover.db")
    db.init_schema()
    try:
        # 2026-11-29 outdoor temps + 2026-11-30 polls reporting completed Vortag 2026-11-29 (96.33 / 9.79 / 106.12)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 29, 12, 0, 0, tzinfo=tz).timestamp()),
            "aussen_temp": 3.0,
            "hk1_raumsoll_normal": 21.0,
            "waermemenge_heizen_kwh": 99.40,
            "waermemenge_ww_kwh": 11.97,
            "waermemenge_kwh": 111.37,
        })
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=tz).timestamp()),
            "aussen_temp": 3.7,
            "hk1_raumsoll_normal": 21.0,
            "waermemenge_heizen_kwh": 96.33,
            "waermemenge_ww_kwh": 9.79,
            "waermemenge_kwh": 106.12,
        })

        # 2026-12-01 00:00:00 CET: WTC has NOT switched yet -> still reports 2026-11-29's HIGHER values!
        ts_dec1_0000 = int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp())
        db.insert_telemetry({
            "timestamp": ts_dec1_0000,
            "aussen_temp": 4.0,
            "hk1_raumsoll_normal": 21.0,
            "waermemenge_heizen_kwh": 96.33,
            "waermemenge_ww_kwh": 9.79,
            "waermemenge_kwh": 106.12,
        })

        # 2026-12-01 00:01:00 CET: WTC rolls over to LOWER true 2026-11-30 values (still inside 00:00..00:14 guard)
        ts_dec1_0001 = int(datetime(2026, 12, 1, 0, 1, 0, tzinfo=tz).timestamp())
        db.insert_telemetry({
            "timestamp": ts_dec1_0001,
            "aussen_temp": 4.0,
            "hk1_raumsoll_normal": 21.0,
            "waermemenge_heizen_kwh": 96.24,
            "waermemenge_ww_kwh": 7.03,
            "waermemenge_kwh": 103.27,
        })

        # During 00:00..00:14 window, 2026-11-30 must NOT yet be latched in waermemenge_tag or leaked into ctx
        mid_days = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert "2026-11-30" not in mid_days
        ctx_pre = db.get_historical_context(now_ts=ts_dec1_0001 + 30)
        assert ctx_pre["yesterday_date"] == "2026-11-30"
        assert ctx_pre["heating_kwh_yesterday"] is None
        assert ctx_pre["ww_kwh_yesterday"] is None
        assert ctx_pre["gesamt_kwh_yesterday"] is None

        # 2026-12-01 00:15:00 & 12:00:00 CET: stable daytime polls latch true 2026-11-30 values
        for hh, mm in ((0, 15), (12, 0)):
            db.insert_telemetry({
                "timestamp": int(datetime(2026, 12, 1, hh, mm, 0, tzinfo=tz).timestamp()),
                "aussen_temp": 4.3,
                "hk1_raumsoll_normal": 21.0,
                "waermemenge_heizen_kwh": 96.24,
                "waermemenge_ww_kwh": 7.03,
                "waermemenge_kwh": 103.27,
            })

        # 2026-12-02 00:30:00 CET: next day Vortag 2026-12-01
        ts_dec2_0030 = int(datetime(2026, 12, 2, 0, 30, 0, tzinfo=tz).timestamp())
        db.insert_telemetry({
            "timestamp": ts_dec2_0030,
            "aussen_temp": 4.5,
            "hk1_raumsoll_normal": 21.0,
            "waermemenge_heizen_kwh": 99.02,
            "waermemenge_ww_kwh": 8.23,
            "waermemenge_kwh": 107.25,
        })

        summary = db.get_energy_summary()
        by_day = {d["datum"]: d for d in summary["daily_pivoted"]}
        assert by_day["2026-11-28"] == {
            "datum": "2026-11-28",
            "heizung_kwh": 99.40,
            "warmwasser_kwh": 11.97,
            "gesamt_kwh": 111.37,
        }
        assert by_day["2026-11-29"] == {
            "datum": "2026-11-29",
            "heizung_kwh": 96.33,
            "warmwasser_kwh": 9.79,
            "gesamt_kwh": 106.12,
        }
        assert by_day["2026-11-30"] == {
            "datum": "2026-11-30",
            "heizung_kwh": 96.24,
            "warmwasser_kwh": 7.03,
            "gesamt_kwh": 103.27,
        }
        assert by_day["2026-12-01"] == {
            "datum": "2026-12-01",
            "heizung_kwh": 99.02,
            "warmwasser_kwh": 8.23,
            "gesamt_kwh": 107.25,
        }

        by_month = {m["monat"]: m for m in summary["monthly_pivoted"]}
        assert by_month["2026-11"]["heizung_kwh"] == round(99.40 + 96.33 + 96.24, 2)
        assert by_month["2026-11"]["warmwasser_kwh"] == round(11.97 + 9.79 + 7.03, 2)
        assert by_month["2026-11"]["gesamt_kwh"] == round(111.37 + 106.12 + 103.27, 2)
        assert by_month["2026-12"]["gesamt_kwh"] == 107.25

        # Efficiency API sees distinct 96.33 vs 96.24 for Nov 29 vs Nov 30
        eff = db.get_heating_efficiency(now_ts=ts_dec2_0030)
        eff_by_day = {d["datum"]: d for d in eff["daily"]}
        assert eff_by_day["2026-11-29"]["heating_kwh"] == 96.33
        assert eff_by_day["2026-11-30"]["heating_kwh"] == 96.24
        assert eff_by_day["2026-12-01"]["heating_kwh"] == 99.02

        # Historical context on Dec 1 noon and Dec 2 matches SSOT across all 3 categories + 7d averages
        ctx_dec1 = db.get_historical_context(now_ts=int(datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz).timestamp()))
        assert ctx_dec1["heating_kwh_yesterday"] == 96.24
        assert ctx_dec1["ww_kwh_yesterday"] == 7.03
        assert ctx_dec1["gesamt_kwh_yesterday"] == 103.27
        assert ctx_dec1["ww_kwh_7d_avg"] == round((11.97 + 9.79 + 7.03) / 3, 2)

        ctx_dec2 = db.get_historical_context(now_ts=ts_dec2_0030)
        assert ctx_dec2["heating_kwh_yesterday"] == 99.02
        assert ctx_dec2["ww_kwh_yesterday"] == 8.23
        assert ctx_dec2["gesamt_kwh_yesterday"] == 107.25
        assert ctx_dec2["ww_kwh_7d_avg"] == round(sum([11.97, 9.79, 7.03, 8.23]) / 4, 2)
    finally:
        db.close()


def test_live_self_healing_repairs_legacy_midnight_overhang_without_touching_reboot_totals(tmp_path: Path):
    """Verify stable daytime poll heals prior midnight-overhang corruption in tag/month/year, yet keeps reboot totals."""
    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(tmp_path / "self_heal.db")
    db.init_schema()
    try:
        conn = db.connect()
        # 1. Seed a legacy DB already poisoned at 2026-12-01 00:00:00 CET with 2026-11-29's higher values
        ts_0000 = int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp())
        conn.execute(
            "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, 96.33, 9.79, 106.12);",
            (ts_0000,),
        )
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES (?, ?, ?, ?);",
            [
                ("2026-11-29", "Heizung", 96.33, ts_0000 - 3600),
                ("2026-11-29", "Warmwasser", 9.79, ts_0000 - 3600),
                ("2026-11-29", "Gesamt", 106.12, ts_0000 - 3600),
                ("2026-11-30", "Heizung", 96.33, ts_0000),
                ("2026-11-30", "Warmwasser", 9.79, ts_0000),
                ("2026-11-30", "Gesamt", 106.12, ts_0000),
            ],
        )
        conn.executemany(
            "INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh) VALUES ('2026-11', ?, '2026-11-01', ?);",
            [("Heizung", 192.66), ("Warmwasser", 19.58), ("Gesamt", 212.24)],
        )
        conn.executemany(
            "INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh) VALUES ('2026', ?, '2026-01-01', ?);",
            [("Heizung", 192.66), ("Warmwasser", 19.58), ("Gesamt", 212.24)],
        )
        conn.commit()

        # Next stable daytime poll at 00:15:00 CET heals tag, month, and year immediately
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 12, 1, 0, 15, 0, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 96.24,
            "waermemenge_ww_kwh": 7.03,
            "waermemenge_kwh": 103.27,
        })

        summary = db.get_energy_summary()
        by_day = {d["datum"]: d for d in summary["daily_pivoted"]}
        by_month = {m["monat"]: m for m in summary["monthly_pivoted"]}
        by_year = {y["jahr"]: y for y in summary["yearly_pivoted"]}

        assert by_day["2026-11-30"] == {
            "datum": "2026-11-30",
            "heizung_kwh": 96.24,
            "warmwasser_kwh": 7.03,
            "gesamt_kwh": 103.27,
        }
        assert by_month["2026-11"]["heizung_kwh"] == 192.57
        assert by_month["2026-11"]["warmwasser_kwh"] == 16.82
        assert by_month["2026-11"]["gesamt_kwh"] == 209.39
        assert by_year["2026"]["gesamt_kwh"] == 209.39

        # 2. Genuine higher historical pre-reboot value must NOT be overwritten even if a 23:59 poll has a higher value
        conn.executemany(
            "INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at) VALUES ('2026-10-15', ?, ?, 1000);",
            [("Heizung", 40.0), ("Warmwasser", 5.2), ("Gesamt", 45.2)],
        )
        conn.execute(
            "INSERT INTO telemetry (timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh) VALUES (?, 50.0, 10.0, 60.0);",
            (int(datetime(2026, 10, 16, 23, 59, 0, tzinfo=tz).timestamp()),),
        )
        conn.commit()
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 10, 16, 12, 0, 0, tzinfo=tz).timestamp()),
            "waermemenge_heizen_kwh": 3.5,
            "waermemenge_ww_kwh": 0.6,
            "waermemenge_kwh": 4.1,
        })
        db.import_wem_csv_exports(tmp_path)
        by_day_2 = {d["datum"]: d for d in db.get_energy_summary()["daily_pivoted"]}
        assert by_day_2["2026-10-15"]["gesamt_kwh"] == 45.2
    finally:
        db.close()


def test_utc_vs_cet_boundary_groups_by_europe_berlin_day(tmp_path: Path):
    """Verify UTC 22:30 / 23:00 / 23:30 on Nov 30 map strictly to CET (23:30 Nov 30, 00:00 Dec 1, 00:30 Dec 1)."""
    from datetime import timezone

    utc = timezone.utc
    db = TelemetryDB(tmp_path / "utc_cet_boundary.db")
    db.init_schema()
    try:
        # 2026-11-30 22:30 UTC == 2026-11-30 23:30 CET -> inside midnight guard for poll day Nov 30 (ignored)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 30, 22, 30, 0, tzinfo=utc).timestamp()),
            "waermemenge_heizen_kwh": 120.0,
            "waermemenge_ww_kwh": 15.0,
            "waermemenge_kwh": 135.0,
        })
        # 2026-11-30 23:00 UTC == 2026-12-01 00:00 CET -> inside midnight guard for poll day Dec 1 (ignored)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 30, 23, 0, 0, tzinfo=utc).timestamp()),
            "waermemenge_heizen_kwh": 96.33,
            "waermemenge_ww_kwh": 9.79,
            "waermemenge_kwh": 106.12,
        })
        assert db.get_energy_summary()["daily_pivoted"] == []

        # 2026-11-30 23:30 UTC == 2026-12-01 00:30 CET -> stable poll for CET day Dec 1 -> Vortag = 2026-11-30!
        ts_cet_0030 = int(datetime(2026, 11, 30, 23, 30, 0, tzinfo=utc).timestamp())
        db.insert_telemetry({
            "timestamp": ts_cet_0030,
            "waermemenge_heizen_kwh": 96.24,
            "waermemenge_ww_kwh": 7.03,
            "waermemenge_kwh": 103.27,
        })

        summary = db.get_energy_summary()
        assert len(summary["daily_pivoted"]) == 1
        assert summary["daily_pivoted"][0] == {
            "datum": "2026-11-30",
            "heizung_kwh": 96.24,
            "warmwasser_kwh": 7.03,
            "gesamt_kwh": 103.27,
        }

        # Raw telemetry fallback (without waermemenge_tag) must also respect CET boundary and ignore 23:00 UTC (00:00 CET)
        conn = db.connect()
        conn.execute("DELETE FROM waermemenge_tag;")
        conn.commit()
        ctx_raw = db.get_historical_context(now_ts=ts_cet_0030)
        assert ctx_raw["yesterday_date"] == "2026-11-30"
        assert ctx_raw["heating_kwh_yesterday"] == 96.24
        assert ctx_raw["ww_kwh_yesterday"] == 7.03
        assert ctx_raw["gesamt_kwh_yesterday"] == 103.27
    finally:
        db.close()










