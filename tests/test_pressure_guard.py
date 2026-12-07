"""Unit tests for hydraulic pressure guard, context check and fault catalog."""
from __future__ import annotations

import pytest

from pwa_heizung.fault_codes import (
    F_CODES,
    MODULE_NAMES,
    W_CODES,
    format_fault_code,
    get_module_name,
    resolve_fault_details,
)
from pwa_heizung.pressure_guard import (
    DHW_COOLDOWN_SECONDS,
    PRESSURE_CRITICAL_HIGH_THRESHOLD,
    PRESSURE_CRITICAL_LOW_THRESHOLD,
    PRESSURE_DHW_OPTIMAL_MIN,
    PRESSURE_OPTIMAL_MAX,
    PRESSURE_OPTIMAL_MIN,
    PRESSURE_SWITCHING_IMPULSE_MIN,
    evaluate_water_pressure,
    is_dhw_context,
)


def test_hydraulic_pressure_guard_thresholds():
    """Verify multi-tier pressure thresholds for Modus A (regular heating / idle):
    - Optimal (ok / Grün): 1.50 .. 1.85 bar
    - Toleranzbereich (ok / Grün-Neutral): 1.86 .. 2.10 bar
    - Warnung (warning / Gelb): 1.20 .. 1.49 bar (Nachfüllbereich) or > 2.10 bar (up to 2.35)
    - Kritisch (error / Rot): < 1.20 bar (stateless / >= 3 samples / < 0.85 bar) or > 2.35 bar
    """
    # 1. Critical low (< 1.20 bar, stateless point call)
    for p in (0.5, 0.84, 0.95, 1.0, 1.15, 1.19):
        res = evaluate_water_pressure(p)
        assert res["status"] == "critical_low", f"Failed on {p} bar"
        assert res["severity"] == "error"
        assert res["label"] == "Kritisch"
        assert "kritisch niedrig" in res["title"].lower()
        assert "automatikentlüfter im dg" in res["hint"].lower()

    # 2. Nachfüllbereich (1.20 .. 1.49 bar)
    for p in (1.20, 1.24, 1.25, 1.30, 1.39, 1.40, 1.45, 1.49):
        res = evaluate_water_pressure(p)
        assert res["status"] == "low", f"Failed on {p} bar"
        assert res["severity"] == "warning"
        assert res["label"] == "Nachfüllbereich"
        assert "nachfüllbereich" in res["title"].lower()
        assert "nachfüllen" in res["hint"].lower()
        if p < 1.25:
            assert "1,20 bar" in res["hint"]

    # 3. Optimal band (1.50 .. 1.85 bar)
    for p in (1.50, 1.55, 1.64, 1.70, 1.80, 1.85):
        res = evaluate_water_pressure(p)
        assert res["status"] == "optimal", f"Failed on {p} bar"
        assert res["severity"] == "ok"
        assert res["label"] == "Optimal"
        assert res["optimal_range"] == "1.50–1.85 bar"
        assert "optimal" in res["title"].lower()
        assert "4 ebenen" in res["hint"].lower()

    # 4. Upper tolerance band (1.86 .. 2.10 bar)
    for p in (1.86, 1.95, 2.00, 2.10):
        res = evaluate_water_pressure(p)
        assert res["status"] == "tolerance", f"Failed on {p} bar"
        assert res["severity"] == "ok"
        assert res["label"] == "Toleranz (OK)"
        assert "toleranzbereich" in res["title"].lower()

    # 5. Warning elevated (2.11 .. 2.35 bar)
    for p in (2.11, 2.20, 2.30, 2.35):
        res = evaluate_water_pressure(p)
        assert res["status"] == "elevated", f"Failed on {p} bar"
        assert res["severity"] == "warning"
        assert res["label"] == "Erhöht"
        assert "erhöht" in res["title"].lower()
        assert "ausdehnung prüfen" in res["hint"].lower()

    # 6. Critical high (> 2.35 bar)
    for p in (2.36, 2.50, 3.0):
        res = evaluate_water_pressure(p)
        assert res["status"] == "critical_high", f"Failed on {p} bar"
        assert res["severity"] == "error"
        assert res["label"] == "Kritisch"
        assert "überdruck kritisch" in res["title"].lower()
        assert "sicherheitsventil" in res["hint"].lower()

    # 7. Missing / None value
    res_none = evaluate_water_pressure(None)
    assert res_none["status"] == "unknown"
    assert res_none["label"] == "Unbekannt"
    assert res_none["pressure_bar"] is None
    assert res_none["optimal_range"] == "1.50–1.85 bar"


def test_pressure_context_check():
    """Verify context detection: active heating vs. idle state."""
    # Heating active via HK1 status 81 (Normal)
    r1 = evaluate_water_pressure(1.64, hk1_status=81, hk1_vorlauf_temp=25.0)
    assert r1["heating_active"] is True
    assert "Heizbetrieb" in r1["context_label"]

    # Heating active via HK1 status 80 (Komfort)
    r1_komfort = evaluate_water_pressure(1.64, hk1_status=80, hk1_vorlauf_temp=24.0)
    assert r1_komfort["heating_active"] is True
    assert "Heizbetrieb" in r1_komfort["context_label"]

    # Heating active via flow temp > 30.0 °C
    r2 = evaluate_water_pressure(1.64, hk1_status=64, hk1_vorlauf_temp=33.5)
    assert r2["heating_active"] is True
    assert "Heizbetrieb" in r2["context_label"]

    # Idle / Ruhezustand (status not in 80/81 and flow temp <= 30.0 °C)
    r3 = evaluate_water_pressure(1.64, hk1_status=1, hk1_vorlauf_temp=22.0)
    assert r3["heating_active"] is False
    assert "Ruhezustand" in r3["context_label"]


def test_fault_codes_catalog():
    """Verify Weishaupt fault code lookups, module mapping and safe fallback."""
    # Module IDs
    assert get_module_name(0x01) == "Systemgerät"
    assert get_module_name(0x02) == "Heizkreis 1 (HK1)"
    assert get_module_name(0x03) == "Warmwasser"
    assert get_module_name(0x07) == "WTC Feuerungsmanager"
    assert get_module_name(0x09) == "Gateway / VPT"
    assert get_module_name(0x42) == "CAN-Node 0x42"

    # F-Codes
    assert 11 in F_CODES
    assert 21 in F_CODES
    assert 38 in F_CODES
    title, desc = resolve_fault_details("error", 21)
    assert "F21" in title and "Übertemperatur" in title
    assert "STB ausgelöst" in desc

    # W-Codes
    assert 1 in W_CODES
    assert 38 in W_CODES
    assert 40 in W_CODES
    title_w, desc_w = resolve_fault_details("warning", 1)
    assert "W1" in title_w and "Wartung fällig" in title_w

    # Safe fallbacks without KeyError
    title_unk, desc_unk = resolve_fault_details("warning", 999)
    assert "W?? (Code 999)" in title_unk
    assert "Unbekannte Warnung" in desc_unk

    title_unk_f, desc_unk_f = resolve_fault_details("error", 777)
    assert "F?? (Code 777)" in title_unk_f

    # Format helpers
    assert format_fault_code("ok", 0) == "OK"
    assert format_fault_code("warning", 1) == "W1"
    assert format_fault_code("error", 21) == "F21"


def test_min09_non_finite_pressure_and_flow_temp_handled_safely():
    """MIN-09 regression: NaN/Inf pressure must return 'unknown', never fall into 'critical_high'."""
    for bad_p in (float("nan"), float("inf"), float("-inf")):
        res = evaluate_water_pressure(bad_p, hk1_status=81, hk1_vorlauf_temp=float("nan"))
        assert res["status"] == "unknown"
        assert res["severity"] == "ok"
        assert res["pressure_bar"] is None
        assert res["heating_active"] is True


def test_is_dhw_context_signals_and_type_guards():
    """Verify DHW context detection across all register combinations and non-finite inputs."""
    assert is_dhw_context(ww_status=3) is True
    assert is_dhw_context(ww_pumpe=1) is True
    assert is_dhw_context(hk1_status=51) is True
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=60.0, hk1_vorlauf_temp=35.0) is True
    assert is_dhw_context(ww_push_aktiv=True, vorlauf_temp=58.0, hk1_vorlauf_temp=46.0) is True

    # Insufficient push delta or boiler temp
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=57.9, hk1_vorlauf_temp=30.0) is False
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=60.0, hk1_vorlauf_temp=50.0) is False
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=60.0, hk1_vorlauf_temp=None) is False

    # Non-finite / boolean safety
    assert is_dhw_context(ww_status=True, hk1_status=True) is False
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=float("nan"), hk1_vorlauf_temp=30.0) is False
    assert is_dhw_context(ww_push_aktiv=1, vorlauf_temp=60.0, hk1_vorlauf_temp=float("inf")) is False


def test_modus_a_three_sample_debouncing_and_severe_drop():
    """Modus A: 1-2 transient samples 0.85..1.19 -> warning; >=3 samples or <0.85 -> critical_low."""
    assert PRESSURE_OPTIMAL_MIN == 1.50
    assert PRESSURE_OPTIMAL_MAX == 1.85
    assert PRESSURE_DHW_OPTIMAL_MIN == 1.30
    assert PRESSURE_CRITICAL_LOW_THRESHOLD == 1.20
    assert PRESSURE_SWITCHING_IMPULSE_MIN == 0.85
    assert PRESSURE_CRITICAL_HIGH_THRESHOLD == 2.35
    assert DHW_COOLDOWN_SECONDS == 300

    t0 = 10_000
    # 1st sample at 1.05 bar -> Nachfüllbereich (Prüfung)
    r1 = evaluate_water_pressure(
        1.05,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[{"timestamp": t0 - 60, "wasserdruck_bar": 1.55}],
        now_ts=t0,
    )
    assert r1["status"] == "low"
    assert r1["severity"] == "warning"
    assert r1["label"] == "Nachfüllbereich (Prüfung)"
    assert r1["ww_mode_active"] is False

    # 2nd consecutive sample at 1.08 bar (including when current ref_ts is already in recent_samples!)
    r2 = evaluate_water_pressure(
        1.08,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[
            {"timestamp": t0 - 60, "wasserdruck_bar": 1.55},
            {"timestamp": t0, "wasserdruck_bar": 1.05},
            {"timestamp": t0 + 60, "wasserdruck_bar": 1.08},
        ],
        now_ts=t0 + 60,
    )
    assert r2["status"] == "low"
    assert r2["severity"] == "warning"
    assert r2["label"] == "Nachfüllbereich (Prüfung)"

    # 3rd consecutive sample at 1.12 bar -> confirmed critical_low
    r3 = evaluate_water_pressure(
        1.12,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[
            {"timestamp": t0 - 60, "wasserdruck_bar": 1.55},
            {"timestamp": t0, "wasserdruck_bar": 1.05},
            {"timestamp": t0 + 60, "wasserdruck_bar": 1.08},
            {"timestamp": t0 + 120, "wasserdruck_bar": 1.12},
        ],
        now_ts=t0 + 120,
    )
    assert r3["status"] == "critical_low"
    assert r3["severity"] == "error"
    assert r3["label"] == "Kritisch"

    # Gap > 180s breaks contiguous streak -> resets back to Prüfung
    r_gap = evaluate_water_pressure(
        1.10,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[
            {"timestamp": t0, "wasserdruck_bar": 1.05},
            {"timestamp": t0 + 60, "wasserdruck_bar": 1.08},
        ],
        now_ts=t0 + 260,
    )
    assert r_gap["status"] == "low"
    assert r_gap["label"] == "Nachfüllbereich (Prüfung)"

    # Immediate severe drop < 0.85 bar -> critical_low even on 1st sample
    r_severe = evaluate_water_pressure(
        0.84,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[{"timestamp": t0 - 60, "wasserdruck_bar": 1.60}],
        now_ts=t0,
    )
    assert r_severe["status"] == "critical_low"
    assert r_severe["severity"] == "error"


def test_modus_b_dhw_cooldown_and_switching_impulse():
    """Modus B: WW-Betrieb 1.30-1.85 optimal, 5-min cooldown, 0.85-1.29 <=2 samples switching_impulse."""
    t_ww = 20_000
    # 1. Active WW charging at 1.43 bar -> Optimal (WW-Betrieb)
    r_ww = evaluate_water_pressure(
        1.43,
        hk1_status=51,
        hk1_vorlauf_temp=31.1,
        vorlauf_temp=67.3,
        ww_status=3,
        ww_pumpe=1,
        recent_samples=[],
        now_ts=t_ww,
    )
    assert r_ww["status"] == "optimal"
    assert r_ww["severity"] == "ok"
    assert r_ww["label"] == "Optimal (WW-Betrieb)"
    assert r_ww["optimal_range"] == "1.30–1.85 bar (WW)"
    assert r_ww["ww_mode_active"] is True

    # 2. Switch-over moment 60s later: flags already back to HK1=80/WW=1/pump=0, Tk=66.9, p=1.02 bar
    r_switch = evaluate_water_pressure(
        1.02,
        hk1_status=80,
        hk1_vorlauf_temp=31.1,
        vorlauf_temp=66.9,
        ww_status=1,
        ww_pumpe=0,
        recent_samples=[
            {
                "timestamp": t_ww,
                "wasserdruck_bar": 1.43,
                "vorlauf_temp": 67.3,
                "hk1_vorlauf_temp": 31.1,
                "hk1_status": 51,
                "ww_status": 3,
                "ww_pumpe": 1,
                "ww_push_aktiv": 0,
            }
        ],
        now_ts=t_ww + 60,
    )
    assert r_switch["status"] == "switching_impulse"
    assert r_switch["severity"] == "ok"
    assert r_switch["label"] == "3-Wege-Ventil Schalt-Impuls"
    assert r_switch["title"] == "3-Wege-Ventil Schalt-Impuls (WW-Umschaltung)"
    assert r_switch["ww_mode_active"] is True
    assert r_switch["ww_cooldown_active"] is True

    # 3. 120s after WW end: Tk dropped to 34.7 C, pressure at 1.46 bar -> still in 5-min cooldown -> Optimal (WW)
    r_cool = evaluate_water_pressure(
        1.46,
        hk1_status=80,
        hk1_vorlauf_temp=39.0,
        vorlauf_temp=34.7,
        ww_status=1,
        ww_pumpe=0,
        recent_samples=[
            {
                "timestamp": t_ww,
                "wasserdruck_bar": 1.43,
                "vorlauf_temp": 67.3,
                "hk1_vorlauf_temp": 31.1,
                "hk1_status": 51,
                "ww_status": 3,
                "ww_pumpe": 1,
                "ww_push_aktiv": 0,
            },
            {
                "timestamp": t_ww + 60,
                "wasserdruck_bar": 1.02,
                "vorlauf_temp": 66.9,
                "hk1_vorlauf_temp": 31.1,
                "hk1_status": 80,
                "ww_status": 1,
                "ww_pumpe": 0,
                "ww_push_aktiv": 0,
            },
        ],
        now_ts=t_ww + 120,
    )
    assert r_cool["ww_cooldown_active"] is True
    assert r_cool["ww_mode_active"] is True
    assert r_cool["status"] == "optimal"
    assert r_cool["label"] == "Optimal (WW-Betrieb)"

    # 4. After 301s cooldown expired and Tk < 55 C -> back to Modus A (1.46 -> low)
    r_expired = evaluate_water_pressure(
        1.46,
        hk1_status=80,
        hk1_vorlauf_temp=35.0,
        vorlauf_temp=36.0,
        ww_status=1,
        ww_pumpe=0,
        recent_samples=[
            {
                "timestamp": t_ww,
                "wasserdruck_bar": 1.43,
                "hk1_status": 51,
                "ww_status": 3,
                "ww_pumpe": 1,
            }
        ],
        now_ts=t_ww + 301,
    )
    assert r_expired["ww_cooldown_active"] is False
    assert r_expired["ww_mode_active"] is False
    assert r_expired["status"] == "low"
    assert r_expired["optimal_range"] == "1.50–1.85 bar"

    # 5. Sustained low during WW (>= 3 samples or > 120s):
    #    1.20-1.29 -> low, < 1.20 -> critical_low
    samples_sustained = [
        {"timestamp": t_ww + 60, "wasserdruck_bar": 1.24, "ww_status": 3},
        {"timestamp": t_ww + 120, "wasserdruck_bar": 1.23, "ww_status": 3},
    ]
    r_ww_low = evaluate_water_pressure(
        1.22, ww_status=3, recent_samples=samples_sustained, now_ts=t_ww + 180
    )
    assert r_ww_low["status"] == "low"
    assert r_ww_low["severity"] == "warning"

    r_ww_crit = evaluate_water_pressure(
        1.10, ww_status=3, recent_samples=samples_sustained, now_ts=t_ww + 180
    )
    assert r_ww_crit["status"] == "critical_low"
    assert r_ww_crit["severity"] == "error"

    # 6. < 0.85 bar even during WW -> immediate critical_low
    r_ww_severe = evaluate_water_pressure(
        0.80, ww_status=3, recent_samples=[], now_ts=t_ww
    )
    assert r_ww_severe["status"] == "critical_low"
    assert r_ww_severe["severity"] == "error"


