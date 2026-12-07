"""Unit tests for the Full Telemetry Markdown Export Engine and API integration."""
from __future__ import annotations

import time
from typing import Any

import pytest

from pwa_heizung.catalog import PARAMETERS, PLANT_MASTER_DATA
from pwa_heizung.exporter import generate_telemetry_markdown


@pytest.fixture
def sample_telemetry() -> dict[str, Any]:
    return {
        "timestamp": 1730048400,
        "vorlauf_temp": 39.2,
        "ruecklauf_temp": 31.8,
        "hk1_vorlauf_temp": 37.5,
        "wtc_vorlaufsoll": 39.0,
        "hk1_vorlauf_soll": 37.0,
        "hk1_raum_soll": 21.0,
        "hk1_raum_ist": 21.2,
        "warmwasser_temp": 52.4,
        "warmwasser_soll": 50.0,
        "aussen_temp": 10.8,
        "abgas_temp": 41.5,
        "modulation": 24.0,
        "flamme": 1,
        "pumpe_leistung": 68.0,
        "volumenstrom_lh": 435.0,
        "geblaese_rpm": 1820,
        "wasserdruck_bar": 1.68,
        "starts": 14210,
        "betriebsstunden": 3485.0,
        "waermemenge_kwh": 15.62,
        "waermemenge_heizen_kwh": 12.12,
        "waermemenge_ww_kwh": 3.50,
        "waermeleistung_kw": 3.90,
        "betriebsmodus": 2,
        "sg_systembetriebsart": 3,
        "hk1_betriebsart_aktuell": 6,  # Komfort
        "hk1_status": 80,  # Komfort
        "hk1_sowi_umschaltung": 0,
        "hk1_raumsoll_komfort": 22.5,
        "hk1_raumsoll_normal": 21.0,
        "hk1_raumsoll_absenk": 18.5,
        "hk1_vorlaufsoll_komfort": 70.0,
        "hk1_vorlaufsoll_normal": 60.0,
        "hk1_vorlaufsoll_absenk": 45.0,
        "wtc_brennerphase": 3,
        "wtc_betriebsphase": 0,
        "wtc_zeit_bis_wartung": 15.0,
        "wtc_wartungsintervall": 3500.0,
        "sg_fehlerblock_hex": "ffff010300010700",
        "fehlercode": 0,
    }


def test_markdown_export_full_sections_and_completeness(sample_telemetry: dict[str, Any]):
    """Verify all 6/7 sections are generated with complete headings, topology and tables."""
    hist_ctx = {
        "current_flamme": 1,
        "flame_duration_min": 65.8,
        "starts_24h": 14,
        "hours_24h": 16.0,
        "avg_run_24h_min": 68.6,
        "avg_run_lifetime_min": 47.9,
        "pressure_24h_min": 1.17,
        "pressure_24h_max": 1.77,
        "pressure_24h_delta": 0.60,
        "pressure_7d_min": 1.05,
        "pressure_7d_max": 1.77,
        "pressure_7d_delta": 0.72,
        "grad_kessel_15m": -0.3,
        "grad_hk1_15m": -0.4,
    }
    raw_snap = {
        "wtc_istleistung": {"decoded": 18.01, "raw_hex": "0709"},
        "wtc_anlagendruck": {"decoded": 1.62, "raw_hex": "00a2"},
        "wtc_waermeleistung": {"decoded": 2.30, "raw_hex": "00e6"},
        "sg_fehlerblock": {"decoded": 18446463711129438208, "raw_hex": "ffff010300010700"},
    }
    fault_info = {"title": "W1 Wartung fällig", "description": "Wartungsintervall überschritten", "raw_hex": "ffff010300010700"}
    md, count = generate_telemetry_markdown(
        sample_telemetry,
        raw_snapshot=raw_snap,
        latency_ms=145,
        fault_info=fault_info,
        historical_context=hist_ctx,
    )

    assert count >= 60
    assert "# Weishaupt WTC Telemetrie — Voll-Export (Fresh Poll)" in md
    assert "CET" in md or "CEST" in md
    assert "UTC" in md
    assert "**Topologie:** Weishaupt WTC-GW 15-B • Hydraulische Weiche" in md
    assert "## 1. System- & Betriebsmodi" in md
    assert "## 2. Temperaturen & Hydraulik" in md
    assert "## 3. Leistung, Modulation & Aktoren" in md
    assert "## 4. Heizkennlinie & Solltemperaturen" in md
    assert "## 5. Zähler, Wärmemengen & Wartung" in md
    assert "## 6. CAPI Register-Dump (45 bestätigte Kesselparameter)" in md
    assert "## 7. Historischer Kontext & Taktung (SQLite)" in md

    # Check that all 45 CAPI registers are in section 6
    for param in PARAMETERS:
        assert f"`{param.key}`" in md, f"Missing register {param.key} in export"
        addr = f"`{param.mi_hex}/{param.mx_hex}/{param.ox_hex}/{param.os_hex}`"
        assert addr in md, f"Missing address {addr} for {param.key}"


def test_markdown_export_heating_curve_steepness_pairs(sample_telemetry: dict[str, Any]):
    """Verify distinct, transparent steepness calculation for Normal, Komfort, and Absenk."""
    md, _ = generate_telemetry_markdown(sample_telemetry)

    # Normal: (60 - 21) / (35.0^0.8 * 2.5) = 0.91
    assert "Steilheit Normal (60/21)" in md
    assert "0.91" in md

    # Komfort: (70 - 22.5) / (36.5^0.8 * 2.5) = 1.07
    assert "Steilheit Komfort (70/22.5)" in md
    assert "1.07" in md

    # Absenk: (45 - 18.5) / (32.5^0.8 * 2.5) = 0.65
    assert "Steilheit Absenk (45/18.5)" in md
    assert "0.65" in md

    # Active mode is Komfort
    assert "Aktive Steilheit" in md
    assert "Effektive Steilheit im aktuellen Modus (Komfort)" in md


def test_markdown_export_decimal_scaling_and_fault_block():
    """Verify significant decimals (18.01%, 1.62 bar, 2.30 kW) and decoded fault text in Section 6."""
    raw_snap = {
        "wtc_istleistung": {"decoded": 18.01, "raw_hex": "0709"},
        "wtc_anlagendruck": {"decoded": 1.62, "raw_hex": "00a2"},
        "wtc_waermeleistung": {"decoded": 2.30, "raw_hex": "00e6"},
        "sg_fehlerblock": {"decoded": 18446463711129438208, "raw_hex": "ffff010300010700"},
    }
    fault_info = {"title": "W1 Wartung fällig", "description": "Wartungsintervall überschritten", "raw_hex": "ffff010300010700"}
    md, _ = generate_telemetry_markdown(
        {"timestamp": 1730048400, "sg_fehlerblock_hex": "ffff010300010700"},
        raw_snapshot=raw_snap,
        fault_info=fault_info,
    )

    # Section 6 should show 18.01 %, 1.62 bar, 2.30 kW
    assert "| `wtc_istleistung` | `07/00/2534/00` | Brenner Istleistung (Modulation) | `0709` | 18.01 | % |" in md
    assert "| `wtc_anlagendruck` | `09/01/2614/02` | Anlagendruck | `00a2` | 1.62 | bar |" in md
    assert "| `wtc_waermeleistung` | `09/01/2631/02` | Wärmeleistung VPT | `00e6` | 2.30 | kW |" in md

    # Section 6 should show decoded fault text rather than raw uint64
    assert "18446463711129438208" not in md
    assert "| `sg_fehlerblock` | `01/00/263f/00` | CANopen Fehlerblock | `ffff010300010700` | W1 Wartung fällig | – |" in md


def test_markdown_export_tageswaerme_vortag_naming(sample_telemetry: dict[str, Any]):
    """Verify Section 5 and Section 6 unifies daily heat quantities as Vortag."""
    md, _ = generate_telemetry_markdown(sample_telemetry)

    assert "Tageswärmemenge Vortag Gesamt" in md
    assert "Tageswärmemenge Vortag Heizen" in md
    assert "Tageswärmemenge Vortag Warmwasser" in md
    assert "Abgeschlossener Wärmeertrag Vortag" in md


def test_markdown_export_derived_hydraulic_metrics(sample_telemetry: dict[str, Any]):
    """Verify Q_calc, control deviation and condensing indicators."""
    # delta_t = 39.2 - 31.8 = 7.4 K
    # volumenstrom = 435 l/h
    # Q_calc = 435 * 1.163 * 7.4 / 1000 = 3.74 kW
    # hk1_dev = 37.5 - 37.0 = +0.5 K
    # brennwert_reserve = 56.0 - 31.8 = +24.2 K
    md, _ = generate_telemetry_markdown(sample_telemetry)

    assert "Berechnete Wärmeabgabe (Q̇_calc)" in md
    assert "3.74 kW" in md
    assert "Regelabweichung HK1 Vorlauf" in md
    assert "+0.5 K" in md
    assert "Brennwert-Reserve Rücklauf" in md
    assert "+24.2 K (Kondensation aktiv)" in md
    assert "Taupunktabstand Abgas" in md
    assert "+14.5 K" in md


def test_markdown_export_historical_context_section():
    """Verify Section 7 renders cycling and trend analytics from SQLite."""
    hist_ctx = {
        "current_flamme": 1,
        "flame_duration_min": 65.8,
        "starts_24h": 14,
        "hours_24h": 16.0,
        "avg_run_24h_min": 68.6,
        "avg_run_lifetime_min": 47.9,
        "pressure_24h_min": 1.17,
        "pressure_24h_max": 1.77,
        "pressure_24h_delta": 0.60,
        "pressure_7d_min": 1.05,
        "pressure_7d_max": 1.77,
        "pressure_7d_delta": 0.72,
        "grad_kessel_15m": -0.3,
        "grad_hk1_15m": -0.4,
    }
    md, count = generate_telemetry_markdown({"timestamp": 1730048400}, historical_context=hist_ctx)

    assert "## 7. Historischer Kontext & Taktung (SQLite)" in md
    assert "Brenner aktiv (Flamme erkannt) seit ~66 Min" in md
    assert "14 Starts" in md
    assert "16.0 h" in md
    assert "68.6 Min / Start" in md
    assert "Geringe Taktung • Stabiler Modulationslauf" in md
    assert "47.9 Min / Start" in md
    assert "1.17 – 1.77 bar (Δ 0.60 bar)" in md
    assert "1.05 – 1.77 bar (Δ 0.72 bar)" in md
    assert "-0.3 K / 15 Min" in md
    assert "-0.4 K / 15 Min" in md


def test_markdown_export_graceful_missing_data():
    """Verify empty or sparse dictionary does not raise exceptions and handles None as '–'."""
    sparse_row: dict[str, Any] = {}
    md, count = generate_telemetry_markdown(sparse_row)

    assert count >= 45
    assert "# Weishaupt WTC Telemetrie — Voll-Export (Fresh Poll)" in md
    assert "–" in md
    assert not any(err in md for err in ("None", "NaN", "undefined"))


def test_section4_mode_resolution_matrix_and_dynamic_labels():
    """Verify Section 4 resolves active mode robustly and formats dynamic register curve labels."""
    base_telem: dict[str, Any] = {
        "timestamp": 1730048400,
        "hk1_vorlaufsoll_normal": 60.0,
        "hk1_raumsoll_normal": 21.0,
        "hk1_vorlaufsoll_komfort": 64.0,
        "hk1_raumsoll_komfort": 22.5,
        "hk1_vorlaufsoll_absenk": 45.0,
        "hk1_raumsoll_absenk": 18.5,
    }

    # 1. Dynamic label check (64/22.5 instead of static 70/22.5)
    md_base, _ = generate_telemetry_markdown(base_telem)
    assert "Steilheit Komfort (64/22.5)" in md_base
    assert "Steilheit Normal (60/21)" in md_base
    assert "Steilheit Absenk (45/18.5)" in md_base

    # 2. Yesterday evening scenario: hk1_betriebsart_aktuell == 12 (Komfort), hk1_status == 255
    telem_yesterday = dict(base_telem, hk1_betriebsart_aktuell=12, hk1_status=255)
    md_yesterday, _ = generate_telemetry_markdown(telem_yesterday)
    assert "Effektive Steilheit im aktuellen Modus (Komfort)" in md_yesterday
    assert "Effektiver Offset im aktuellen Modus (Komfort)" in md_yesterday

    # 3. Today morning scenario: hk1_status == 81 (Normal), hk1_betriebsart_aktuell == 6 (Zeitprogramm 1), raum_soll == 21.0
    telem_morning = dict(base_telem, hk1_status=81, hk1_betriebsart_aktuell=6, hk1_raum_soll=21.0)
    md_morning, _ = generate_telemetry_markdown(telem_morning)
    assert "Effektive Steilheit im aktuellen Modus (Normal)" in md_morning
    assert "Effektiver Offset im aktuellen Modus (Normal)" in md_morning

    # 4. Absenk mode: hk1_status == 82
    telem_absenk = dict(base_telem, hk1_status=82, hk1_betriebsart_aktuell=6)
    md_absenk, _ = generate_telemetry_markdown(telem_absenk)
    assert "Effektive Steilheit im aktuellen Modus (Absenk)" in md_absenk
    assert "Effektiver Offset im aktuellen Modus (Absenk)" in md_absenk

    # 5. Fallback via active room setpoint when status and aktuell are unmapped
    telem_fallback = dict(base_telem, hk1_status=0, hk1_betriebsart_aktuell=6, hk1_raumsoll_aktuell=22.5)
    md_fallback, _ = generate_telemetry_markdown(telem_fallback)
    assert "Effektive Steilheit im aktuellen Modus (Komfort)" in md_fallback


def test_section7_enhanced_pressure_analysis_and_outlier_filtering():
    """Verify Section 7 detailed 24h min/max timestamps, outlier-cleaned row, and 8h night window."""
    hist_ctx = {
        # Raw 24h
        "pressure_24h_min": 0.99,
        "pressure_24h_min_ts": 1793126949,  # 2026-10-27 19:49:09 Europe/Berlin
        "pressure_24h_min_temp": 67.5,
        "pressure_24h_max": 1.73,
        "pressure_24h_max_ts": 1793158200,  # 2026-10-28 04:30:00 Europe/Berlin
        "pressure_24h_max_temp": 32.5,
        "pressure_24h_delta": 0.74,
        # Detected single-sample drop
        "pressure_drops_24h": [{"timestamp": 1793126949, "pressure": 0.99, "temp": 67.5}],
        # Cleaned 24h (3P rolling median)
        "pressure_clean_24h_min": 1.41,
        "pressure_clean_24h_min_ts": 1793158740,  # 2026-10-28 04:39:00 Europe/Berlin
        "pressure_clean_24h_min_temp": 70.3,
        "pressure_clean_24h_max": 1.63,
        "pressure_clean_24h_max_ts": 1793119985,  # 2026-10-27 17:53:05 Europe/Berlin
        "pressure_clean_24h_max_temp": 30.2,
        "pressure_clean_24h_delta": 0.22,
        # Dedicated 8h window
        "pressure_8h_min": 1.36,
        "pressure_8h_min_ts": 1793184549,  # 2026-10-28 11:49:09 Europe/Berlin
        "pressure_8h_min_temp": 46.0,
        "pressure_8h_max": 1.63,
        "pressure_8h_max_ts": 1793173680,  # 2026-10-28 08:48:00 Europe/Berlin
        "pressure_8h_max_temp": 36.9,
        "pressure_8h_delta": 0.27,
        # 7d
        "pressure_7d_min": 1.05,
        "pressure_7d_max": 1.77,
        "pressure_7d_delta": 0.72,
    }

    md, _ = generate_telemetry_markdown({"timestamp": 1793201896}, historical_context=hist_ctx)

    # 1. 24h raw row with timestamps and boiler temperatures
    assert "Anlagendruck-Schwankung (24h)" in md
    assert "0.99 bar (19:49 Uhr @ 67.5 °C) – 1.73 bar (04:30 Uhr @ 32.5 °C) • Δ 0.74 bar" in md
    assert "Rohwert-Schwankung (inkl. 1x Schalt-Drop auf 0.99 bar um 19:49 Uhr)" in md

    # 2. Outlier-cleaned 24h row with sustained delta and evaluation <= 0.35 bar
    assert "Anlagendruck (bereinigt 24h)" in md
    assert "1.41 bar (04:39 Uhr @ 70.3 °C) – 1.63 bar (17:53 Uhr @ 30.2 °C) • Δ 0.22 bar" in md
    assert "Normalbereich (Δ ≤ 0.35 bar) • Hinweis: 1x Schalt-Drop auf 0.99 bar um 19:49 Uhr" in md

    # 3. 8h night window
    assert "Anlagendruck (letzte 8h)" in md
    assert "1.36 bar (11:49 Uhr @ 46.0 °C) – 1.63 bar (08:48 Uhr @ 36.9 °C) • Δ 0.27 bar" in md
    assert "Stabiler Ruhedruck (Normalbereich)" in md


def test_maj08_and_min09_dynamic_bus_count_and_none_metric_labels():
    """MAJ-08 & MIN-09: never hardcode 45/45 on partial/empty snapshot; None metrics evaluate to '–'."""
    partial_snap = {
        "wtc_istleistung": {"decoded": 18.0, "raw_hex": "0708", "cm": 2, "vs": 2},
        "wtc_anlagendruck": {"decoded": 1.62, "raw_hex": "00a2", "cm": 2, "vs": 2},
    }
    md_partial, _ = generate_telemetry_markdown(
        {"timestamp": 1793201896},
        raw_snapshot=partial_snap,
        historical_context={
            "avg_run_24h_min": None,
            "grad_kessel_15m": None,
            "grad_hk1_15m": None,
        },
    )
    assert "45/45 Register bestätigt" not in md_partial
    assert "2/45 Register bestätigt" in md_partial
    assert "Erhöhte Taktung" not in md_partial
    assert "Abkühlphase" not in md_partial
    assert "HK1 Vorlauf sinkend" not in md_partial

    md_empty, _ = generate_telemetry_markdown({})
    assert "45/45 Register bestätigt" not in md_empty
    assert "CAPI Bus Status:** Nominal" not in md_empty
    assert "Degraded / Keine Telemetrie" in md_empty


def test_w1_maintenance_metadata_protocol_and_export_polishing(sample_telemetry: dict[str, Any]):
    """Verify W1 maintenance metadata, physical/chemical protocol, Section 3 rename, and CAPI latency formatting."""
    # PLANT_MASTER_DATA must be immutable
    with pytest.raises(TypeError):
        PLANT_MASTER_DATA["serial_number"] = "mutated"  # type: ignore[index]

    # Full 45/45 confirmed register snapshot with >= 1000 ms latency (13650 ms -> 13.7 s, Ø 303 ms/Reg)
    full_snap = {
        param.key: {"decoded": 1, "raw_hex": "0001", "cm": 2, "vs": param.vs}
        for param in PARAMETERS
    }
    md_full, _ = generate_telemetry_markdown(
        sample_telemetry,
        raw_snapshot=full_snap,
        latency_ms=13650,
    )

    # 1. Plant identity & topology in header
    assert "Weishaupt WTC-GW 15-B (Ausführung W)" in md_full
    assert "`00000000`" in md_full
    assert "`2022`" in md_full
    assert "**Topologie:** Weishaupt WTC-GW 15-B • Hydraulische Weiche" in md_full
    assert "Grundfos UPM3 AUTO" in md_full

    # 2. W1 maintenance summary & work performed
    assert "01.01.2026" in md_full
    assert "10.000 h" in md_full
    assert "12.000 Starts" in md_full
    assert "48301100422" in md_full
    assert (
        "SCOT-Ionisationselektrode, Zündelektrode & Dichtungen neu, "
        "Wärmetauscher & Schlamm-/Luftabscheider gespült"
    ) in md_full

    # 3. Physical & chemical protocol measurements in Section 5 subsection
    assert "### Wartungsprotokoll (01.01.2026)" in md_full
    assert "180 µS/cm" in md_full
    assert "pH 7.5" in md_full
    assert "10 µS/cm" in md_full
    assert "salzarm, korrosionssicher" in md_full
    assert "25.0 mbar" in md_full
    assert "Gasarmatur dicht, i.O." in md_full
    assert "> 0.3 mA" in md_full
    assert "Schutzanode i.O." in md_full

    # 4. Section 3 rename
    assert "Warmwasser-Ladepumpe / Anforderung" in md_full
    assert "Status Trinkwasser-Ladepumpe (03/00/2551/02)" in md_full
    assert "Warmwasser-Zirkulationspumpe" not in md_full

    # 5. Latency formatting: >= 1000 ms with 45 confirmed regs
    assert "Nominal (Latenz: 13.7 s gesamt • Ø 303 ms/Reg, 45/45 Register bestätigt)" in md_full

    # 6. Latency formatting: < 1000 ms with 2 confirmed regs and with 0 confirmed regs (cache fallback)
    partial_snap = {
        "wtc_istleistung": {"decoded": 18.0, "raw_hex": "0708", "cm": 2, "vs": 2},
        "wtc_anlagendruck": {"decoded": 1.62, "raw_hex": "00a2", "cm": 2, "vs": 2},
    }
    md_sub_sec, _ = generate_telemetry_markdown(
        sample_telemetry,
        raw_snapshot=partial_snap,
        latency_ms=420,
    )
    assert "Eingeschränkt (Latenz: 420 ms gesamt • Ø 210 ms/Reg, 2/45 Register bestätigt)" in md_sub_sec

    md_cache, _ = generate_telemetry_markdown(sample_telemetry, latency_ms=145)
    assert "Cache / DB-Snapshot (Latenz: 145 ms gesamt, 0/45 Live-CAPI-Register bestätigt)" in md_cache
    assert "ms/Reg" not in md_cache


def test_section7_cleaned_8h_and_7d_windows_with_drop_hints_and_legacy_fallback():
    """Verify Section 7 prefers 3P-median cleaned 8h/7d metrics with WW impulse hints and preserves legacy fallback."""
    hist_clean = {
        "pressure_clean_8h_min": 1.43,
        "pressure_clean_8h_min_ts": 1793201000,
        "pressure_clean_8h_min_temp": 34.7,
        "pressure_clean_8h_max": 1.65,
        "pressure_clean_8h_max_ts": 1793195000,
        "pressure_clean_8h_max_temp": 41.2,
        "pressure_clean_8h_delta": 0.22,
        "pressure_drops_8h": [
            {"timestamp": 1793200940, "pressure": 1.02, "temp": 66.9, "is_ww_switch": True}
        ],
        "pressure_clean_7d_min": 1.39,
        "pressure_clean_7d_max": 1.69,
        "pressure_clean_7d_delta": 0.30,
        "pressure_drops_7d": [
            {"timestamp": 1793100000 + i * 3600, "pressure": p_val, "temp": 67.0, "is_ww_switch": True}
            for i, p_val in enumerate((0.94, 0.97, 1.02, 1.05, 1.01, 0.99, 1.03, 1.04))
        ],
    }

    md_clean, _ = generate_telemetry_markdown({"timestamp": 1793201896}, historical_context=hist_clean)
    assert "1.43 bar" in md_clean
    assert "1.65 bar" in md_clean
    assert "Stabiler Betrieb • Δ 0.22 bar bereinigt (1x WW-Schaltimpuls auf 1.02 bar um" in md_clean
    assert "gefiltert)" in md_clean
    assert "1.39 – 1.69 bar (Δ 0.30 bar bereinigt)" in md_clean
    assert "Stabiler Betrieb (7-Tage-Bandbreite • Δ ≤ 0.35 bar) (8x WW-Schaltimpulse gefiltert, Roh-Min 0.94 bar)" in md_clean

    # High-delta (> 0.35 bar) cleaned 8h & 7d branch
    hist_high = {
        "pressure_clean_8h_min": 1.30,
        "pressure_clean_8h_max": 1.72,
        "pressure_clean_8h_delta": 0.42,
        "pressure_clean_7d_min": 1.25,
        "pressure_clean_7d_max": 1.72,
        "pressure_clean_7d_delta": 0.47,
    }
    md_high, _ = generate_telemetry_markdown({"timestamp": 1793201896}, historical_context=hist_high)
    assert "Erhöhte Schwankung im 8h-Fenster (Δ 0.42 bar bereinigt)" in md_high
    assert "Erhöhte 7-Tage-Bandbreite (Δ > 0.35 bar)" in md_high

    # Legacy fallback when only raw pressure_8h_* / pressure_7d_* are passed
    hist_legacy = {
        "pressure_8h_min": 1.38,
        "pressure_8h_max": 1.62,
        "pressure_8h_delta": 0.24,
        "pressure_7d_min": 1.05,
        "pressure_7d_max": 1.77,
        "pressure_7d_delta": 0.72,
    }
    md_legacy, _ = generate_telemetry_markdown({"timestamp": 1793201896}, historical_context=hist_legacy)
    assert "1.38 – 1.62 bar (Δ 0.24 bar)" in md_legacy
    assert "Stabiler Ruhedruck (Normalbereich)" in md_legacy
    assert "1.05 – 1.77 bar (Δ 0.72 bar)" in md_legacy
    assert "| 7-Tage-Bandbreite |" in md_legacy


def test_export_header_ww_pressure_context_and_switching_impulse():
    """Verify export header evaluates WW mode optimal range (1.30-1.85 bar) and cooldown switching impulses."""
    ts_now = 1793201900
    # 1. Active WW charging at 1.43 bar -> optimal in WW mode
    md_ww, _ = generate_telemetry_markdown({
        "timestamp": ts_now,
        "wasserdruck_bar": 1.43,
        "vorlauf_temp": 67.3,
        "hk1_vorlauf_temp": 31.1,
        "hk1_status": 51,
        "ww_status": 3,
        "ww_pumpe": 1,
        "ww_push_aktiv": 0,
    })
    assert "Anlagendruck optimal (WW-Betrieb) (1.43 bar • Sollbereich: 1.30–1.85 bar (WW) • WW-Ladebetrieb aktiv)" in md_ww

    # 2. Valve switching impulse at 1.02 bar within 5-min WW cooldown via recent_pressure_samples
    recent = [
        {
            "timestamp": ts_now - 60,
            "wasserdruck_bar": 1.43,
            "vorlauf_temp": 67.3,
            "hk1_vorlauf_temp": 31.1,
            "hk1_status": 51,
            "ww_status": 3,
            "ww_pumpe": 1,
            "ww_push_aktiv": 0,
        }
    ]
    md_impulse, _ = generate_telemetry_markdown(
        {
            "timestamp": ts_now,
            "wasserdruck_bar": 1.02,
            "vorlauf_temp": 42.0,
            "hk1_vorlauf_temp": 36.0,
            "hk1_status": 80,
            "ww_status": 1,
            "ww_pumpe": 0,
            "ww_push_aktiv": 0,
        },
        recent_pressure_samples=recent,
    )
    assert "3-Wege-Ventil Schalt-Impuls (WW-Umschaltung) (1.02 bar • Sollbereich: 1.30–1.85 bar (WW) • WW-Umschalt-Cooldown)" in md_impulse


def _extract_management_summary_lines(md: str) -> list[str]:
    """Extract lines between '## Management Summary' and '## 1. System- & Betriebsmodi'."""
    marker_start = "## Management Summary"
    marker_end = "## 1. System- & Betriebsmodi"
    assert marker_start in md, "Missing ## Management Summary heading"
    assert marker_end in md, "Missing ## 1. System- & Betriebsmodi heading"
    start_idx = md.index(marker_start) + len(marker_start)
    end_idx = md.index(marker_end)
    assert start_idx < end_idx
    block = md[start_idx:end_idx].strip()
    return [line for line in block.splitlines() if line.strip()]


def test_management_summary_position_count_brevity_no_hex_and_datapoint_counts(
    sample_telemetry: dict[str, Any],
):
    """Verify Summary placement, 4 bullets <= 220 chars, zero CAPI hex, and exact data_points_count."""
    import re

    fault_info = {
        "title": "W1 Wartung fällig",
        "description": "Wartungsintervall überschritten",
        "raw_hex": "ffff010300010700",
    }
    md_no_hist, count_no_hist = generate_telemetry_markdown(
        sample_telemetry,
        fault_info=fault_info,
    )

    assert md_no_hist.index("- **Letzte Wartung:**") < md_no_hist.index("## Management Summary")
    assert md_no_hist.index("## Management Summary") < md_no_hist.index("## 1. System- & Betriebsmodi")

    bullets = _extract_management_summary_lines(md_no_hist)
    assert len(bullets) == 4
    for bullet in bullets:
        assert bullet.startswith("- **")
        assert len(bullet) <= 220, f"Bullet exceeds 220 chars ({len(bullet)}): {bullet}"
        assert not re.search(r"0x[0-9a-fA-F]+", bullet), f"Hex 0x found in summary: {bullet}"
        assert not re.search(r"[0-9a-fA-F]{2}/[0-9a-fA-F]{2}/[0-9a-fA-F]{4}/[0-9a-fA-F]{2}", bullet), (
            f"CAPI address found in summary: {bullet}"
        )
        assert not re.search(r"\b[0-9a-fA-F]{16}\b", bullet), f"16-char fault hex found in summary: {bullet}"
        assert "MI/MX/OX/OS" not in bullet

    # Sections 1..6 contain exactly 108 rows; Management Summary must NOT increment data_points_count.
    assert count_no_hist == 108

    # Partial historical_context without pressure_clean_24h adds 9 legacy + 3 weather + 4 WW rows = +16.
    hist_basic = {
        "current_flamme": 1,
        "flame_duration_min": 42.0,
        "starts_24h": 10,
        "hours_24h": 12.0,
        "avg_run_24h_min": 50.0,
        "avg_run_lifetime_min": 45.0,
        "pressure_24h_min": 1.48,
        "pressure_24h_max": 1.66,
        "pressure_24h_delta": 0.18,
        "pressure_7d_min": 1.45,
        "pressure_7d_max": 1.70,
        "pressure_7d_delta": 0.25,
        "grad_kessel_15m": 0.1,
        "grad_hk1_15m": 0.0,
    }
    _, count_basic_hist = generate_telemetry_markdown(sample_telemetry, historical_context=hist_basic)
    assert count_basic_hist == count_no_hist + 16

    # With pressure_clean_24h (+1 row), total Section 7 rows = 17.
    hist_with_clean = dict(
        hist_basic,
        pressure_clean_24h_min=1.50,
        pressure_clean_24h_max=1.64,
        pressure_clean_24h_delta=0.14,
    )
    _, count_clean_hist = generate_telemetry_markdown(sample_telemetry, historical_context=hist_with_clean)
    assert count_clean_hist == count_no_hist + 17


def test_management_summary_bullet1_modes_faults_and_maintenance():
    """Verify Bullet 1 renders plain-German modes, fault normalization, and maintenance status."""
    md_auto, _ = generate_telemetry_markdown(
        {
            "sg_systembetriebsart": 3,
            "hk1_status": 81,
            "wtc_zeit_bis_wartung": 3500,
        },
        fault_info={"title": "Nominal (Keine Fehler)"},
    )
    b1_auto = _extract_management_summary_lines(md_auto)[0]
    assert len(b1_auto) <= 220
    assert "Anlagenstatus & Wartung:" in b1_auto
    assert "Automatik (Normalbetrieb)" in b1_auto
    assert "Keine Störungen" in b1_auto
    assert "3500 h bis zur nächsten Wartung" in b1_auto

    md_komf, _ = generate_telemetry_markdown(
        {
            "sg_systembetriebsart": 3,
            "hk1_status": 80,
            "wtc_zeit_bis_wartung": 0,
        },
        fault_info={"title": "W1 Wartung fällig", "raw_hex": "ffff010300010700"},
    )
    b1_komf = _extract_management_summary_lines(md_komf)[0]
    assert len(b1_komf) <= 220
    assert "Komfortbetrieb" in b1_komf
    assert "W1 Wartung fällig" in b1_komf
    assert "Wartung fällig" in b1_komf
    assert "ffff010300010700" not in b1_komf

    for mode_telem, expected in [
        ({"hk1_status": 82}, "Absenkbetrieb"),
        ({"sg_systembetriebsart": 2}, "Sommerbetrieb"),
        ({"sg_systembetriebsart": 1}, "Standby"),
        ({"hk1_status": 51, "ww_status": 3}, "Warmwasservorrang"),
    ]:
        md_m, _ = generate_telemetry_markdown(mode_telem, fault_info={"title": "Keine Störung"})
        b1_m = _extract_management_summary_lines(md_m)[0]
        assert len(b1_m) <= 220
        assert expected in b1_m
        assert "Keine Störungen" in b1_m
        assert "Wartungsrestzeit –" in b1_m


def test_management_summary_bullet2_efficiency_and_dhw_contexts():
    """Verify Bullet 2 distinguishes firing/condensing, idle condensing band, >=56 C, and DHW charging."""
    # 1. Active burner + condensing
    md_fire, _ = generate_telemetry_markdown(
        {
            "flamme": 1,
            "modulation": 18.0,
            "waermeleistung_kw": 2.53,
            "ruecklauf_temp": 31.8,
            "hk1_vorlauf_temp": 34.7,
            "hk1_vorlauf_soll": 34.2,
        }
    )
    b2_fire = _extract_management_summary_lines(md_fire)[1]
    assert len(b2_fire) <= 220
    assert "Brenner 18.0 % / 2.53 kW" in b2_fire
    assert "Kondensation aktiv (Rücklauf 31.8 °C < 56 °C)" in b2_fire
    assert "HK1 Vorlauf 34.7 °C vs. Soll 34.2 °C, +0.5 K" in b2_fire
    assert "WW-Ladung aktiv" not in b2_fire

    # 2. Idle burner (flamme == 0) inside condensing band
    md_idle, _ = generate_telemetry_markdown(
        {
            "flamme": 0,
            "modulation": 0.0,
            "waermeleistung_kw": 0.0,
            "ruecklauf_temp": 31.8,
            "hk1_vorlauf_temp": 34.7,
            "hk1_vorlauf_soll": 34.2,
        }
    )
    b2_idle = _extract_management_summary_lines(md_idle)[1]
    assert len(b2_idle) <= 220
    assert "Brenner aus (0.0 % / 0.00 kW)" in b2_idle
    assert "Rücklauf 31.8 °C (< 56 °C, Brennwertbereich)" in b2_idle
    assert "Kondensation aktiv" not in b2_idle

    # 3. High return >= 56.0 C + active DHW charging
    md_dhw, _ = generate_telemetry_markdown(
        {
            "flamme": 1,
            "modulation": 62.5,
            "waermeleistung_kw": 9.40,
            "ruecklauf_temp": 56.0,
            "vorlauf_temp": 68.5,
            "hk1_vorlauf_temp": 34.7,
            "hk1_vorlauf_soll": 34.2,
            "hk1_status": 51,
            "ww_status": 3,
            "ww_pumpe": 1,
        }
    )
    b2_dhw = _extract_management_summary_lines(md_dhw)[1]
    assert len(b2_dhw) <= 220
    assert "Keine Kondensation (Rücklauf 56.0 °C >= 56 °C)" in b2_dhw
    assert "WW-Ladung aktiv" in b2_dhw


def test_management_summary_bullet3_and_section7_weather_and_index_bands():
    """Verify Bullet 3 and Section 7 weather rows across deviation bands, 0.0 kWh, clamping, and partial days."""
    base_hist = {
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
    }

    # 1. Normal range (<= +-10%) + Aufwärmphase
    md_norm, _ = generate_telemetry_markdown({"timestamp": 1794990000}, historical_context=base_hist)
    b3_norm = _extract_management_summary_lines(md_norm)[2]
    assert len(b3_norm) <= 220
    assert "58.96 kWh" in b3_norm
    assert "11.2 °C" in b3_norm
    assert "6.02 kWh/K" in b3_norm
    assert "+6.5 %" in b3_norm
    assert "im Normalbereich" in b3_norm

    assert "| Außentemperatur Vortag | Vortag 2026-11-17 (00:00–24:00 Uhr) | Ø 11.2 °C (Min 8.7 °C / Max 14.4 °C) | Referenz zu Vortags-Wärmemenge (ΔT zu 21.0 °C: 9.8 K) |" in md_norm
    assert "| Außentemperatur Trend (24h & 7 Tage) | Rollierend 24h vs. 7 Tage | 24h: Ø 12.3 °C (10.2–14.1 °C) • 7d: Ø 7.7 °C (0.0–14.4 °C) | Aufwärmphase (+4.6 K vs. 7d) |" in md_norm
    assert "| Heiz-Effizienz-Index Vortag | Vortag vs. 7-Tage-Schnitt | 6.02 kWh/K (7d-Schnitt: 5.65 kWh/K) | +6.5 % vs. 7d-Schnitt • Normalbereich (≤ ±10 %) |" in md_norm

    # 2. >10% (leicht erhöht), >15% (erhöht), <-10% (leicht sparsamer), <-15% (deutlich sparsamer)
    for idx_y, b3_expect, s7_expect in [
        (6.35, "leicht erhöht", "Leicht erhöht (+10–15 %)"),
        (6.80, "erhöht", "Erhöht (> +15 %)"),
        (4.95, "leicht sparsamer", "Leicht sparsamer (-10–15 %)"),
        (4.50, "deutlich sparsamer", "Deutlich sparsamer (< -15 %)"),
    ]:
        h_var = dict(base_hist, heating_index_yesterday=idx_y)
        md_v, _ = generate_telemetry_markdown({"timestamp": 1794990000}, historical_context=h_var)
        b3_v = _extract_management_summary_lines(md_v)[2]
        assert len(b3_v) <= 220
        assert b3_expect in b3_v
        assert s7_expect in md_v

    # 3. Zero-heating day (0.0 kWh) must NEVER be overridden by telemetry waermemenge_heizen_kwh!
    h_zero = dict(
        base_hist,
        heating_kwh_yesterday=0.0,
        heating_index_yesterday=0.0,
        aussen_temp_24h_avg=5.0,
        aussen_temp_7d_avg=8.2,
    )
    md_zero, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "waermemenge_heizen_kwh": 24.50},
        historical_context=h_zero,
    )
    b3_zero = _extract_management_summary_lines(md_zero)[2]
    assert len(b3_zero) <= 220
    assert "0.00 kWh" in b3_zero
    assert "24.50 kWh" not in b3_zero
    assert "0.00 kWh/K (kein Heizbetrieb)" in b3_zero
    assert "Auskühlphase (-3.2 K vs. 7d)" in md_zero
    assert "Kein Heizbetrieb am Vortag" in md_zero

    # 4. Fallback to telemetry.waermemenge_heizen_kwh ONLY when heating_kwh_yesterday is None
    h_fallback = dict(base_hist)
    h_fallback["heating_kwh_yesterday"] = None
    h_fallback["heating_index_yesterday"] = None
    md_fb, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "waermemenge_heizen_kwh": 58.96},
        historical_context=h_fallback,
    )
    b3_fb = _extract_management_summary_lines(md_fb)[2]
    assert "58.96 kWh" in b3_fb
    assert "6.02 kWh/K" in b3_fb

    # 5. Mild-day clamped delta + < 7 days label + stable weather
    h_clamped = dict(
        base_hist,
        aussen_temp_yesterday_avg=19.8,
        aussen_temp_24h_avg=8.0,
        aussen_temp_7d_avg=7.7,
        heating_kwh_yesterday=4.20,
        heating_index_yesterday=2.10,
        heating_index_yesterday_dt=2.0,
        heating_index_yesterday_clamped=True,
        heating_index_7d_days=5,
    )
    md_clamp, _ = generate_telemetry_markdown({"timestamp": 1794990000}, historical_context=h_clamped)
    assert "Witterung stabil (+0.3 K vs. 7d)" in md_clamp
    assert "Vortag vs. 7-Tage-Schnitt (5 Tage)" in md_clamp
    assert "2.10 kWh/K (7d-Schnitt (5 Tage): 5.65 kWh/K)" in md_clamp
    assert "ΔT auf 2.0 K begrenzt" in md_clamp

    # 6. Single day (1 day) -> Einzeltag (noch kein 7d-Vergleich)
    h_single = dict(base_hist, heating_index_7d_days=1)
    md_single, _ = generate_telemetry_markdown({"timestamp": 1794990000}, historical_context=h_single)
    assert "Einzeltag (noch kein 7d-Vergleich)" in md_single

    # 7. Non-finite inputs (nan / inf) and empty dicts emit no None/NaN/undefined
    h_nan = {
        "aussen_temp_yesterday_avg": float("nan"),
        "aussen_temp_24h_avg": float("inf"),
        "aussen_temp_7d_avg": float("-inf"),
        "heating_kwh_yesterday": float("nan"),
        "heating_index_yesterday": float("nan"),
        "heating_index_7d_avg": float("nan"),
    }
    md_nan, _ = generate_telemetry_markdown({"aussen_temp": float("nan")}, historical_context=h_nan)
    assert not any(bad in md_nan for bad in ("None", "NaN", "undefined", "inf"))


def test_management_summary_bullet4_hydraulics_ww_filter_vs_real_anomalies():
    """Verify Bullet 4 suppresses WW switching impulses while surfacing genuine hydraulic anomalies."""
    # 1. Clean 24h corridor + 3 filtered WW switching impulses
    md_clean_ww, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "wasserdruck_bar": 1.62},
        historical_context={
            "pressure_clean_24h_min": 1.43,
            "pressure_clean_24h_max": 1.65,
            "pressure_clean_24h_delta": 0.22,
            "pressure_24h_anomaly_count": 0,
            "pressure_drops_24h": [
                {"timestamp": 1794950000, "pressure": 1.02, "is_ww_switch": True},
                {"timestamp": 1794960000, "pressure": 0.99, "is_ww_switch": True},
                {"timestamp": 1794970000, "pressure": 1.05, "is_ww_switch": True},
            ],
        },
    )
    b4_clean = _extract_management_summary_lines(md_clean_ww)[3]
    assert len(b4_clean) <= 220
    assert "1.43–1.65 bar" in b4_clean
    assert "Δ 0.22 bar" in b4_clean
    assert "Keine Auffälligkeiten (3 WW-Schaltimpulse ausgefiltert)" in b4_clean

    # 2. Genuine pressure_24h_anomaly_count > 0
    md_anom, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "wasserdruck_bar": 1.15},
        historical_context={
            "pressure_clean_24h_min": 1.11,
            "pressure_clean_24h_max": 1.64,
            "pressure_clean_24h_delta": 0.53,
            "pressure_24h_anomaly_count": 4,
            "pressure_24h_crit_low_count": 3,
            "pressure_24h_low_count": 1,
            "pressure_24h_high_count": 0,
            "pressure_24h_anomaly_min_bar": 1.11,
        },
    )
    b4_anom = _extract_management_summary_lines(md_anom)[3]
    assert len(b4_anom) <= 220
    assert "Keine Auffälligkeiten" not in b4_anom
    assert "krit. Unterdruck" in b4_anom
    assert "1.11 bar" in b4_anom

    # 3. Non-WW drop in pressure_drops_24h
    md_non_ww, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "wasserdruck_bar": 1.60},
        historical_context={
            "pressure_clean_24h_min": 1.48,
            "pressure_clean_24h_max": 1.65,
            "pressure_clean_24h_delta": 0.17,
            "pressure_24h_anomaly_count": 0,
            "pressure_drops_24h": [
                {"timestamp": 1794950000, "pressure": 0.99, "is_ww_switch": False},
            ],
        },
    )
    b4_non_ww = _extract_management_summary_lines(md_non_ww)[3]
    assert len(b4_non_ww) <= 220
    assert "Keine Auffälligkeiten" not in b4_non_ww

    # 4. Cleaned delta > 0.35 bar
    md_delta, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "wasserdruck_bar": 1.60},
        historical_context={
            "pressure_clean_24h_min": 1.30,
            "pressure_clean_24h_max": 1.72,
            "pressure_clean_24h_delta": 0.42,
            "pressure_24h_anomaly_count": 0,
        },
    )
    b4_delta = _extract_management_summary_lines(md_delta)[3]
    assert len(b4_delta) <= 220
    assert "Keine Auffälligkeiten" not in b4_delta
    assert "0.35 bar" in b4_delta

    # 5. Absent historical_context + anomalous live pressure_eval
    md_live_low, _ = generate_telemetry_markdown(
        {"timestamp": 1794990000, "wasserdruck_bar": 1.10},
    )
    b4_live_low = _extract_management_summary_lines(md_live_low)[3]
    assert len(b4_live_low) <= 220
    assert "Keine Auffälligkeiten" not in b4_live_low
    assert "1.10 bar" in b4_live_low


def test_section7_ww_rows_normal_bands_and_fallbacks():
    """Verify the 4 new Section 7 WW rows across normal, threshold bands, disturbed night, and null/NaN fallbacks."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    ts_min = int(datetime(2026, 11, 23, 22, 15, tzinfo=tz).timestamp())
    ts_max = int(datetime(2026, 11, 24, 4, 42, tzinfo=tz).timestamp())
    ts_n_start = int(datetime(2026, 11, 23, 23, 0, tzinfo=tz).timestamp())
    ts_n_end = int(datetime(2026, 11, 24, 4, 0, tzinfo=tz).timestamp())
    ts_c1 = int(datetime(2026, 11, 24, 4, 15, tzinfo=tz).timestamp())
    ts_c2 = int(datetime(2026, 11, 24, 5, 32, tzinfo=tz).timestamp())
    ts_now = int(datetime(2026, 11, 24, 14, 0, tzinfo=tz).timestamp())

    # 1. Normal case matching spec examples
    hist_normal = {
        "ww_temp_24h_min": 46.8,
        "ww_temp_24h_min_ts": ts_min,
        "ww_temp_24h_max": 59.8,
        "ww_temp_24h_max_ts": ts_max,
        "ww_temp_24h_delta": 13.0,
        "ww_night_loss_status": "ok",
        "ww_night_loss_is_fallback": False,
        "ww_night_loss_delta_k": -2.1,
        "ww_night_loss_rate_k_h": -0.42,
        "ww_night_loss_start_temp": 51.8,
        "ww_night_loss_end_temp": 49.7,
        "ww_night_loss_start_ts": ts_n_start,
        "ww_night_loss_end_ts": ts_n_end,
        "ww_cycles_24h_count": 2,
        "ww_cycles_24h_duration_min": 48.0,
        "ww_cycles_24h_starts": [ts_c1, ts_c2],
        "ww_kwh_yesterday": 7.52,
        "ww_kwh_7d_avg": 10.85,
        "ww_kwh_7d_days": 7,
    }
    md_norm, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_normal)

    assert (
        "| WW-Temperatur-Bandbreite (24h) | Min / Max / Delta (24h) | "
        "46.8 °C (22:15 Uhr) – 59.8 °C (04:42 Uhr) • Δ 13.0 K | "
        "Komfortbereich gehalten (Min ≥ 45 °C) |"
    ) in md_norm
    assert (
        "| WW-Nachtverlust (Standby-Rate) | Nacht 23./24.11. (23:00–04:00 Uhr) | "
        "-2.1 K (-0.42 K/h • 51.8 → 49.7 °C, 23:00–04:00 Uhr) | "
        "Gute Speicherhaltung (kein Schwerkraftverlust) |"
    ) in md_norm
    assert (
        "| WW-Ladezyklen (24h) | Letzte 24 Stunden | "
        "2 Zyklen • ~48 Min gesamt (Starts: 04:15, 05:32 Uhr) | "
        "Normal (1–2 Ladungen/Tag) |"
    ) in md_norm
    assert (
        "| WW-Wärmemenge (Vortag vs. 7d-Schnitt) | Vortag vs. 7-Tage-Schnitt | "
        "7.52 kWh (7d-Schnitt: 10.85 kWh) | "
        "-30.7 % vs. 7d-Schnitt • Deutlich sparsamer (< -15 %) |"
    ) in md_norm

    # 2. Threshold bands: low temp < 45 / < 40, moderate & high standby loss, >= 3 cycles, 0 cycles, disturbed night
    hist_warn = {
        "ww_temp_24h_min": 42.3,
        "ww_temp_24h_min_ts": ts_min,
        "ww_temp_24h_max": 58.1,
        "ww_temp_24h_max_ts": ts_max,
        "ww_temp_24h_delta": 15.8,
        "ww_night_loss_status": "fallback",
        "ww_night_loss_is_fallback": True,
        "ww_night_loss_delta_k": -2.8,
        "ww_night_loss_rate_k_h": -0.80,
        "ww_night_loss_start_temp": 58.0,
        "ww_night_loss_end_temp": 55.2,
        "ww_night_loss_start_ts": int(datetime(2026, 11, 24, 1, 0, tzinfo=tz).timestamp()),
        "ww_night_loss_end_ts": int(datetime(2026, 11, 24, 4, 30, tzinfo=tz).timestamp()),
        "ww_cycles_24h_count": 3,
        "ww_cycles_24h_duration_min": 62.0,
        "ww_cycles_24h_starts": [ts_c1, ts_c2, int(datetime(2026, 11, 24, 11, 5, tzinfo=tz).timestamp())],
        "ww_kwh_yesterday": 13.0,
        "ww_kwh_7d_avg": 10.0,
        "ww_kwh_7d_days": 5,
    }
    md_warn, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_warn)
    assert "Unter Komfortbereich abgefallen (Min < 45 °C)" in md_warn
    assert "| Nacht 23./24.11. (Teilintervall 22:30–04:30 Uhr) | -2.8 K (-0.80 K/h • 58.0 → 55.2 °C, 01:00–04:30 Uhr) | Leicht erhöhter Standby-Verlust |" in md_warn
    assert "3 Zyklen • ~62 Min gesamt (Starts: 04:15, 05:32, 11:05 Uhr) | Häufige Nachladungen (≥ 3/Tag) |" in md_warn
    assert "Vortag vs. 7-Tage-Schnitt (5 Tage) | 13.00 kWh (7d-Schnitt (5 Tage): 10.00 kWh) | +30.0 % vs. 7d-Schnitt • Erhöht (> +15 %) |" in md_warn

    # High standby loss (> 1.0 K/h), strong temp drop (< 40 C), 0 cycles, single-day WW energy
    hist_high = {
        "ww_temp_24h_min": 38.5,
        "ww_temp_24h_min_ts": ts_min,
        "ww_temp_24h_max": 55.0,
        "ww_temp_24h_max_ts": ts_max,
        "ww_temp_24h_delta": 16.5,
        "ww_night_loss_status": "ok",
        "ww_night_loss_is_fallback": False,
        "ww_night_loss_delta_k": -6.0,
        "ww_night_loss_rate_k_h": -1.20,
        "ww_night_loss_start_temp": 55.0,
        "ww_night_loss_end_temp": 49.0,
        "ww_night_loss_start_ts": ts_n_start,
        "ww_night_loss_end_ts": ts_n_end,
        "ww_cycles_24h_count": 0,
        "ww_cycles_24h_duration_min": 0.0,
        "ww_cycles_24h_starts": [],
        "ww_kwh_yesterday": 8.20,
        "ww_kwh_7d_avg": 8.20,
        "ww_kwh_7d_days": 1,
    }
    md_high, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_high)
    assert "Stark abgefallen (Min < 40 °C" in md_high
    assert "Auffällig hoch (Zirkulation / Rückschlagklappe prüfen)" in md_high
    assert "| WW-Ladezyklen (24h) | Letzte 24 Stunden | 0 Zyklen | Keine Ladung im 24h-Fenster |" in md_high
    assert "Einzeltag (noch kein 7d-Vergleich)" in md_high

    # 3. Disturbed night + Null/NaN resilience
    hist_sparse = {
        "ww_temp_24h_min": float("nan"),
        "ww_temp_24h_max": float("inf"),
        "ww_night_loss_status": "disturbed",
        "ww_cycles_24h_count": None,
        "ww_kwh_yesterday": None,
        "ww_kwh_7d_avg": float("nan"),
        "ww_kwh_7d_days": 0,
    }
    md_sparse, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_sparse)
    assert "| WW-Temperatur-Bandbreite (24h) | Min / Max / Delta (24h) | – | Datenbasis unzureichend |" in md_sparse
    assert "| WW-Nachtverlust (Standby-Rate) | Nachtfenster 23:00–04:00 Uhr | – | Keine ungestörte Standby-Phase |" in md_sparse
    assert "| WW-Ladezyklen (24h) | Letzte 24 Stunden | – | Datenbasis unzureichend |" in md_sparse
    assert "| WW-Wärmemenge (Vortag vs. 7d-Schnitt) | Vortag vs. 7-Tage-Schnitt | – | Datenbasis unzureichend |" in md_sparse
    assert not any(bad in md_sparse for bad in ("None", "NaN", "undefined", "inf"))


def test_section7_ww_end_to_end_sqlite_to_markdown(sample_telemetry: dict[str, Any]):
    """End-to-end test: in-memory SQLite -> get_historical_context() -> generate_telemetry_markdown()."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from pwa_heizung.db import TelemetryDB

    tz = ZoneInfo("Europe/Berlin")
    db = TelemetryDB(":memory:")
    db.init_schema()
    try:
        now_ts = int(datetime(2026, 11, 24, 14, 0, tzinfo=tz).timestamp())
        # 6 prior completed days + yesterday (7.52 kWh vs 10.85 kWh 7d avg)
        for day_num, ww_val in (
            (18, 11.00),
            (19, 12.00),
            (20, 10.50),
            (21, 11.50),
            (22, 12.50),
            (23, 10.93),
        ):
            db.insert_telemetry({
                "timestamp": int(datetime(2026, 11, day_num, 10, 0, tzinfo=tz).timestamp()),
                "warmwasser_temp": 52.0,
                "ww_pumpe": 0,
                "sg_waermeanforderung_ww": 0.0,
                "waermemenge_ww_kwh": ww_val,
                "waermemenge_heizen_kwh": 30.0,
                "waermemenge_kwh": round(30.0 + ww_val, 2),
            })

        # Min at 22:15 (46.8 C), clean night 23:00 (51.8 C) -> 04:00 (49.7 C)
        db.insert_telemetry({
            "timestamp": int(datetime(2026, 11, 23, 22, 15, tzinfo=tz).timestamp()),
            "warmwasser_temp": 46.8,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
        })
        night_t0 = datetime(2026, 11, 23, 23, 0, tzinfo=tz)
        for step in range(11):
            db.insert_telemetry({
                "timestamp": int((night_t0 + timedelta(minutes=step * 30)).timestamp()),
                "warmwasser_temp": round(51.8 - (2.1 * step / 10.0), 2),
                "ww_pumpe": 0,
                "sg_waermeanforderung_ww": 0.0,
            })

        # 2 charging cycles: 04:15..04:38 (24 min) & 05:32..05:55 (24 min), max at 04:42 (59.8 C)
        for h_s, m_s in ((4, 15), (5, 32)):
            c_t0 = datetime(2026, 11, 24, h_s, m_s, tzinfo=tz)
            for m in range(24):
                db.insert_telemetry({
                    "timestamp": int((c_t0 + timedelta(minutes=m)).timestamp()),
                    "warmwasser_temp": 55.0,
                    "ww_pumpe": 1,
                    "sg_waermeanforderung_ww": 62.0,
                    "waermemenge_ww_kwh": 7.52,
                    "waermemenge_heizen_kwh": 28.0,
                    "waermemenge_kwh": 35.52,
                })
            db.insert_telemetry({
                "timestamp": int((c_t0 + timedelta(minutes=24)).timestamp()),
                "warmwasser_temp": 58.0,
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
        db.insert_telemetry({
            "timestamp": now_ts,
            "warmwasser_temp": 52.4,
            "ww_pumpe": 0,
            "sg_waermeanforderung_ww": 0.0,
            "waermemenge_ww_kwh": 7.52,
            "waermemenge_heizen_kwh": 28.0,
            "waermemenge_kwh": 35.52,
        })

        ctx = db.get_historical_context(now_ts=now_ts)
        telem = dict(sample_telemetry, timestamp=now_ts, waermemenge_ww_kwh=7.52)
        md, _ = generate_telemetry_markdown(telem, historical_context=ctx)

        assert (
            "| WW-Temperatur-Bandbreite (24h) | Min / Max / Delta (24h) | "
            "46.8 °C (22:15 Uhr) – 59.8 °C (04:42 Uhr) • Δ 13.0 K | "
            "Komfortbereich gehalten (Min ≥ 45 °C) |"
        ) in md
        assert (
            "| WW-Nachtverlust (Standby-Rate) | Nacht 23./24.11. (23:00–04:00 Uhr) | "
            "-2.1 K (-0.42 K/h • 51.8 → 49.7 °C, 23:00–04:00 Uhr) | "
            "Gute Speicherhaltung (kein Schwerkraftverlust) |"
        ) in md
        assert (
            "| WW-Ladezyklen (24h) | Letzte 24 Stunden | "
            "2 Zyklen • ~48 Min gesamt (Starts: 04:15, 05:32 Uhr) | "
            "Normal (1–2 Ladungen/Tag) |"
        ) in md
        assert (
            "| WW-Wärmemenge (Vortag vs. 7d-Schnitt) | Vortag vs. 7-Tage-Schnitt | "
            "7.52 kWh (7d-Schnitt: 10.85 kWh) | "
            "-30.7 % vs. 7d-Schnitt • Deutlich sparsamer (< -15 %) |"
        ) in md
        # Verify Management Summary remains untouched (4 bullets)
        assert len(_extract_management_summary_lines(md)) == 4
    finally:
        db.close()


def test_section7_ww_night_scope_explicit_dates_and_month_rollover():
    """Verify evaluated night dates render in 'Zeitfenster / Bezug' incl. month rollover and disturbed state."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    ts_now = int(datetime(2026, 12, 1, 6, 28, tzinfo=tz).timestamp())

    # 1. Month rollover: 30.11./01.12.
    hist_rollover = {
        "ww_night_loss_status": "ok",
        "ww_night_loss_is_fallback": False,
        "ww_night_loss_start_date": "2026-11-30",
        "ww_night_loss_end_date": "2026-12-01",
        "ww_night_loss_delta_k": -2.5,
        "ww_night_loss_rate_k_h": -0.50,
        "ww_night_loss_start_temp": 51.5,
        "ww_night_loss_end_temp": 49.0,
        "ww_night_loss_start_ts": int(datetime(2026, 11, 30, 23, 0, tzinfo=tz).timestamp()),
        "ww_night_loss_end_ts": int(datetime(2026, 12, 1, 4, 0, tzinfo=tz).timestamp()),
    }
    md_rollover, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_rollover)
    assert (
        "| WW-Nachtverlust (Standby-Rate) | Nacht 30.11./01.12. (23:00–04:00 Uhr) | "
        "-2.5 K (-0.50 K/h • 51.5 → 49.0 °C, 23:00–04:00 Uhr) | "
        "Gute Speicherhaltung (kein Schwerkraftverlust) |"
    ) in md_rollover

    # 2. Disturbed night with explicit dates still shows which night was evaluated
    hist_dist = {
        "ww_night_loss_status": "disturbed",
        "ww_night_loss_is_fallback": False,
        "ww_night_loss_start_date": "2026-11-24",
        "ww_night_loss_end_date": "2026-11-25",
    }
    md_dist, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_dist)
    assert (
        "| WW-Nachtverlust (Standby-Rate) | Nacht 24./25.11. (23:00–04:00 Uhr) | – | Keine ungestörte Standby-Phase |"
    ) in md_dist

    # 3. Tuesday Legionella fallback (22:30-02:45 on 24./25.11.)
    hist_leg = {
        "ww_night_loss_status": "fallback",
        "ww_night_loss_is_fallback": True,
        "ww_night_loss_start_date": "2026-11-24",
        "ww_night_loss_end_date": "2026-11-25",
        "ww_night_loss_delta_k": -1.7,
        "ww_night_loss_rate_k_h": -0.40,
        "ww_night_loss_start_temp": 52.0,
        "ww_night_loss_end_temp": 50.3,
        "ww_night_loss_start_ts": int(datetime(2026, 11, 24, 22, 30, tzinfo=tz).timestamp()),
        "ww_night_loss_end_ts": int(datetime(2026, 11, 25, 2, 45, tzinfo=tz).timestamp()),
    }
    md_leg, _ = generate_telemetry_markdown({"timestamp": ts_now}, historical_context=hist_leg)
    assert (
        "| WW-Nachtverlust (Standby-Rate) | Nacht 24./25.11. (Teilintervall 22:30–04:30 Uhr) | "
        "-1.7 K (-0.40 K/h • 52.0 → 50.3 °C, 22:30–02:45 Uhr) | "
        "Gute Speicherhaltung (kein Schwerkraftverlust) |"
    ) in md_leg


def test_markdown_export_section5_consistent_with_summary_and_section7(sample_telemetry: dict[str, Any]):
    """Verify Management Summary, Section 5, and Section 7 use the same deduplicated Vortag energy SSOT."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Berlin")
    ts_now = int(datetime(2026, 12, 1, 12, 0, tzinfo=tz).timestamp())
    # Raw telemetry carries stale/post-reboot values while historical_context carries SSOT Vortag values
    telem = dict(
        sample_telemetry,
        timestamp=ts_now,
        waermemenge_kwh=106.12,
        waermemenge_heizen_kwh=96.33,
        waermemenge_ww_kwh=9.79,
    )
    hist = {
        "yesterday_date": "2026-11-30",
        "aussen_temp_yesterday_avg": 3.7,
        "aussen_temp_yesterday_min": 2.8,
        "aussen_temp_yesterday_max": 4.7,
        "heating_kwh_yesterday": 96.24,
        "ww_kwh_yesterday": 7.03,
        "gesamt_kwh_yesterday": 103.27,
        "heating_index_yesterday": 5.56,
        "heating_index_7d_avg": 5.48,
        "heating_index_7d_days": 7,
        "ww_kwh_7d_avg": 8.45,
        "ww_kwh_7d_days": 7,
    }
    md, _ = generate_telemetry_markdown(telem, historical_context=hist)
    assert "Heizen 96.24 kWh" in md
    assert "| Tageswärmemenge Vortag Gesamt | Abgeschlossener Wärmeertrag Vortag (00:00–24:00 Uhr) | 103.27 kWh | kWh |" in md
    assert "| Tageswärmemenge Vortag Heizen | Abgeschlossener Wärmeertrag Vortag (Heizkreis) | 96.24 kWh | kWh |" in md
    assert "| Tageswärmemenge Vortag Warmwasser | Abgeschlossener Wärmeertrag Vortag (Trinkwasser) | 7.03 kWh | kWh |" in md
    assert "| WW-Wärmemenge (Vortag vs. 7d-Schnitt) | Vortag vs. 7-Tage-Schnitt | 7.03 kWh (7d-Schnitt: 8.45 kWh) |" in md


@pytest.mark.parametrize(
    ("temp_val", "raw_hex", "sec2_val", "sec6_val"),
    [
        (-0.1, "ffff", "-0.1 °C", "-0.1"),
        (0.0, "0000", "0.0 °C", "0.0"),
        (-0.0, "0000", "0.0 °C", "0.0"),
    ],
)
def test_markdown_export_renders_zero_and_minus_point_one_outdoor_temp(
    sample_telemetry: dict[str, Any],
    temp_val: float,
    raw_hex: str,
    sec2_val: str,
    sec6_val: str,
):
    """Regression: 0.0 °C and -0.1 °C must render cleanly in Sections 2 and 6 (never as '–')."""
    telem = dict(sample_telemetry, aussen_temp=temp_val)
    raw_snap = {
        "sg_aussentemperatur": {"decoded": temp_val, "raw_hex": raw_hex, "cm": 2, "vs": 2},
    }
    md_live, _ = generate_telemetry_markdown(telem, raw_snapshot=raw_snap)
    assert f"| Außentemperatur | Witterungsfühler Nordfassade | {sec2_val} | °C |" in md_live
    assert (
        f"| `sg_aussentemperatur` | `01/00/26b1/02` | Außentemperatur | `{raw_hex}` | {sec6_val} | °C |"
        in md_live
    )

    # DB-only fallback (no live raw_snapshot) must also preserve 0.0 and -0.1 in Sections 2 and 6
    md_cached, _ = generate_telemetry_markdown(telem, raw_snapshot={})
    assert f"| Außentemperatur | Witterungsfühler Nordfassade | {sec2_val} | °C |" in md_cached
    assert (
        f"| `sg_aussentemperatur` | `01/00/26b1/02` | Außentemperatur | `–` | {sec6_val} | °C |"
        in md_cached
    )


def test_markdown_export_renders_true_signed_sentinel_as_dash(sample_telemetry: dict[str, Any]):
    """True missing sensor sentinel (0x8000 -> decoded=None) must render as '–' in Sections 2 and 6."""
    telem = dict(sample_telemetry, aussen_temp=None)
    raw_snap = {
        "sg_aussentemperatur": {"decoded": None, "raw_hex": "8000", "cm": 2, "vs": 2},
    }
    md, _ = generate_telemetry_markdown(telem, raw_snapshot=raw_snap)
    assert "| Außentemperatur | Witterungsfühler Nordfassade | – | °C |" in md
    assert "| `sg_aussentemperatur` | `01/00/26b1/02` | Außentemperatur | `8000` | – | °C |" in md







