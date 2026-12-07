"""Full Telemetry Markdown Export Engine for Weishaupt WTC-GW heating system."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
import io
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

from .catalog import (
    BETRIEBSART_AKTUELL_MAP,
    BETRIEBSART_VORGABE_MAP,
    BETRIEBSPHASE_BRENNER_MAP,
    BETRIEBSPHASE_WTC_MAP,
    PARAMETERS,
    PLANT_MASTER_DATA,
    STATUS_HK_MAP,
    STATUS_WW_MAP,
    SYSTEMBETRIEBSART_MAP,
    compute_curve_from_flow_setpoints,
)
from .pressure_guard import evaluate_water_pressure, is_dhw_context

BERLIN_TZ = ZoneInfo("Europe/Berlin")
NATURAL_GAS_DEW_POINT_C = 56.0
_SUMMARY_BULLET_MAX_LEN = 220
_CAPI_HEX_PATTERNS = (
    re.compile(r"\b0x[0-9a-fA-F]+\b"),
    re.compile(r"\b[0-9a-fA-F]{2}/[0-9a-fA-F]{2}/[0-9a-fA-F]{4}/[0-9a-fA-F]{2}\b"),
    re.compile(r"\b[0-9a-fA-F]{16}\b"),
    re.compile(r"MI/MX/OX/OS"),
)


def _finite_float(val: Any) -> float | None:
    """Parse val as a finite float, rejecting None, bool, NaN, and Infinity."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _finite_int(val: Any) -> int | None:
    """Parse val as a rounded int via finite float check."""
    num = _finite_float(val)
    return int(round(num)) if num is not None else None


def _cap_summary_bullet(line: str, max_len: int = _SUMMARY_BULLET_MAX_LEN) -> str:
    """Enforce strict maximum bullet length for Management Summary."""
    if len(line) <= max_len:
        return line
    return f"{line[: max_len - 1].rstrip()}…"


def _sanitize_summary_text(text: str) -> str:
    """Strip any raw CAPI hex tokens or address markers from plain-German summary text."""
    cleaned = text
    for pat in _CAPI_HEX_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ()-–•")
    return cleaned or "Störung aktiv"


def _classify_index_deviation(
    index_yesterday: float,
    index_7d_avg: float,
) -> tuple[float, str, str]:
    """Return (pct_diff, summary_band, section7_band) comparing yesterday's index to 7d mean."""
    pct_diff = round(((index_yesterday - index_7d_avg) / index_7d_avg) * 100.0, 1)
    if pct_diff == 0.0:
        pct_diff = 0.0
    if abs(pct_diff) <= 10.0:
        return pct_diff, "im Normalbereich", "Normalbereich (≤ ±10 %)"
    if pct_diff > 15.0:
        return pct_diff, "erhöht", "Erhöht (> +15 %)"
    if pct_diff > 10.0:
        return pct_diff, "leicht erhöht", "Leicht erhöht (+10–15 %)"
    if pct_diff < -15.0:
        return pct_diff, "deutlich sparsamer", "Deutlich sparsamer (< -15 %)"
    return pct_diff, "leicht sparsamer", "Leicht sparsamer (-10–15 %)"


def _resolve_yesterday_energy_and_index(
    telemetry: Mapping[str, Any],
    historical_context: Mapping[str, Any],
) -> tuple[float | None, float | None, float | None, bool, float]:
    """Resolve yesterday's heating kWh, weather index, ΔT, clamp flag, and indoor ref."""
    raum_ref = _finite_float(historical_context.get("heating_index_yesterday_raum_ref"))
    if raum_ref is None:
        raum_ref = _finite_float(telemetry.get("hk1_raumsoll_normal"))
    if raum_ref is None:
        raum_ref = 21.0

    raw_kwh_hist = historical_context.get("heating_kwh_yesterday")
    if raw_kwh_hist is not None:
        kwh_yesterday = _finite_float(raw_kwh_hist)
    else:
        kwh_yesterday = _finite_float(telemetry.get("waermemenge_heizen_kwh"))

    if kwh_yesterday is not None and kwh_yesterday < 0.0:
        kwh_yesterday = None

    out_avg = _finite_float(historical_context.get("aussen_temp_yesterday_avg"))
    dt_yesterday = _finite_float(historical_context.get("heating_index_yesterday_dt"))
    clamped = bool(historical_context.get("heating_index_yesterday_clamped"))
    if dt_yesterday is None and out_avg is not None:
        raw_dt = raum_ref - out_avg
        if raw_dt < 2.0:
            clamped = True
            dt_yesterday = 2.0
        else:
            dt_yesterday = round(raw_dt, 2)

    index_yesterday = _finite_float(historical_context.get("heating_index_yesterday"))
    if kwh_yesterday is not None and kwh_yesterday == 0.0:
        index_yesterday = 0.0
    elif (
        index_yesterday is None
        and kwh_yesterday is not None
        and dt_yesterday is not None
        and dt_yesterday > 0.0
    ):
        index_yesterday = round(kwh_yesterday / dt_yesterday, 2)

    return kwh_yesterday, index_yesterday, dt_yesterday, clamped, raum_ref


def _resolve_plain_mode_label(telemetry: Mapping[str, Any], dhw_active: bool) -> str:
    """Resolve a jargon-free German operating mode description for Management Summary."""
    sys_code = _finite_int(telemetry.get("sg_systembetriebsart"))
    vorgabe_code = _finite_int(telemetry.get("betriebsmodus"))
    aktuell_code = _finite_int(telemetry.get("hk1_betriebsart_aktuell"))
    hk1_status_code = _finite_int(telemetry.get("hk1_status"))
    sowi_active = _finite_int(telemetry.get("hk1_sowi_umschaltung")) == 1

    if (
        sys_code is None
        and vorgabe_code is None
        and aktuell_code is None
        and hk1_status_code is None
        and not dhw_active
        and not sowi_active
    ):
        return "–"

    if sys_code == 1 or aktuell_code in (1, 13) or vorgabe_code == 1:
        return "Warmwasservorrang" if dhw_active else "Standby"

    if (
        sys_code == 2
        or aktuell_code in (2, 9)
        or vorgabe_code == 5
        or hk1_status_code == 64
        or sowi_active
    ):
        return "Sommerbetrieb (Warmwasservorrang)" if dhw_active else "Sommerbetrieb"

    if dhw_active or hk1_status_code == 51:
        return "Automatik (Warmwasservorrang)" if sys_code == 3 else "Warmwasservorrang"

    sub_label: str | None = None
    if hk1_status_code == 80:
        sub_label = "Komfortbetrieb"
    elif hk1_status_code == 81:
        sub_label = "Normalbetrieb"
    elif hk1_status_code == 82:
        sub_label = "Absenkbetrieb"
    elif hk1_status_code in (1, 2, 24, 32, 33, 65, 66, 67, 83, 84):
        sub_label = "Partybetrieb" if hk1_status_code == 24 else STATUS_HK_MAP[hk1_status_code]

    if sub_label is None:
        if aktuell_code == 12:
            sub_label = "Komfortbetrieb"
        elif aktuell_code == 11:
            sub_label = "Normalbetrieb"
        elif aktuell_code == 10:
            sub_label = "Absenkbetrieb"
        elif aktuell_code == 5:
            sub_label = "Urlaubsbetrieb"
        elif aktuell_code in (3, 4):
            sub_label = BETRIEBSART_AKTUELL_MAP[aktuell_code]

    if sub_label is None:
        r_act = _finite_float(telemetry.get("hk1_raumsoll_aktuell"))
        if r_act is None:
            r_act = _finite_float(telemetry.get("hk1_raum_soll"))
        r_komf = _finite_float(telemetry.get("hk1_raumsoll_komfort"))
        r_abs = _finite_float(telemetry.get("hk1_raumsoll_absenk"))
        r_norm = _finite_float(telemetry.get("hk1_raumsoll_normal"))
        if r_act is not None:
            if r_komf is not None and math.isclose(r_act, r_komf, abs_tol=0.1):
                sub_label = "Komfortbetrieb"
            elif r_abs is not None and math.isclose(r_act, r_abs, abs_tol=0.1):
                sub_label = "Absenkbetrieb"
            elif r_norm is not None and math.isclose(r_act, r_norm, abs_tol=0.1):
                sub_label = "Normalbetrieb"

    if sub_label is None:
        if vorgabe_code == 6:
            sub_label = "Komfortbetrieb"
        elif vorgabe_code == 7:
            sub_label = "Normalbetrieb"
        elif vorgabe_code == 8:
            sub_label = "Absenkbetrieb"

    if sys_code == 3:
        if sub_label:
            return f"Automatik ({sub_label})"
        if vorgabe_code in (2, 3, 4) or aktuell_code in (6, 7, 8):
            return "Automatik (Zeitprogramm)"
        return "Automatik"
    if sub_label:
        return sub_label
    if vorgabe_code in (2, 3, 4) or aktuell_code in (6, 7, 8):
        return "Automatik (Zeitprogramm)"
    return "–"


def _build_management_summary(
    telemetry: Mapping[str, Any],
    fault_title: str,
    pressure_eval: Mapping[str, Any],
    historical_context: Mapping[str, Any],
) -> list[str]:
    """Build the 4 jargon-free Management Summary bullets (each <= 220 chars)."""
    kessel_temp = _finite_float(telemetry.get("vorlauf_temp"))
    hk1_vl = _finite_float(telemetry.get("hk1_vorlauf_temp"))
    hk1_soll = _finite_float(telemetry.get("hk1_vorlauf_soll"))
    ruecklauf = _finite_float(telemetry.get("ruecklauf_temp"))
    dhw_active = is_dhw_context(
        hk1_status=_finite_int(telemetry.get("hk1_status")),
        ww_status=_finite_int(telemetry.get("ww_status")),
        ww_pumpe=_finite_int(telemetry.get("ww_pumpe")),
        ww_push_aktiv=telemetry.get("ww_push_aktiv"),
        vorlauf_temp=kessel_temp,
        hk1_vorlauf_temp=hk1_vl,
    )

    # Bullet 1: Anlagenstatus & Wartung
    mode_label = _resolve_plain_mode_label(telemetry, dhw_active)
    nominal_faults = {"Nominal (Keine Fehler)", "Keine Störung", "Keine Störungen", "Nominal", "Keine Fehler"}
    if fault_title in nominal_faults or not fault_title.strip():
        fault_label = "Keine Störungen"
    else:
        fault_label = _sanitize_summary_text(fault_title)

    zbw = _finite_float(telemetry.get("wtc_zeit_bis_wartung"))
    if zbw is None:
        maint_label = "Wartungsrestzeit –"
    elif zbw <= 0.0:
        maint_label = "Wartung fällig"
    else:
        maint_label = f"{int(round(zbw))} h bis zur nächsten Wartung"

    bullet1 = f"- **Anlagenstatus & Wartung:** {mode_label} • {fault_label} • {maint_label}"

    # Bullet 2: Aktuelle Effizienz
    flamme_raw = telemetry.get("flamme")
    mod_val = _finite_float(telemetry.get("modulation"))
    pwr_val = _finite_float(telemetry.get("waermeleistung_kw"))
    is_firing = flamme_raw in (1, True)

    if is_firing:
        burner_str = f"Brenner {_fmt_val(mod_val, '%', 1)} / {_fmt_val(pwr_val, 'kW', 2)}"
    elif flamme_raw in (0, False):
        mod_disp = 0.0 if mod_val is None else mod_val
        pwr_disp = 0.0 if pwr_val is None else pwr_val
        burner_str = f"Brenner aus ({_fmt_val(mod_disp, '%', 1)} / {_fmt_val(pwr_disp, 'kW', 2)})"
    elif mod_val is not None or pwr_val is not None:
        burner_str = f"Brenner {_fmt_val(mod_val, '%', 1)} / {_fmt_val(pwr_val, 'kW', 2)}"
    else:
        burner_str = "Brenner –"

    if ruecklauf is None:
        cond_str = "Rücklauf –"
    elif ruecklauf < NATURAL_GAS_DEW_POINT_C:
        if is_firing:
            cond_str = f"Kondensation aktiv (Rücklauf {ruecklauf:.1f} °C < 56 °C)"
        else:
            cond_str = f"Rücklauf {ruecklauf:.1f} °C (< 56 °C, Brennwertbereich)"
    else:
        cond_str = f"Keine Kondensation (Rücklauf {ruecklauf:.1f} °C >= 56 °C)"

    if hk1_vl is not None and hk1_soll is not None:
        diff_r = round(hk1_vl - hk1_soll, 1)
        if diff_r == 0.0:
            diff_r = 0.0
        flow_str = f"HK1 Vorlauf {hk1_vl:.1f} °C vs. Soll {hk1_soll:.1f} °C, {diff_r:+.1f} K"
    elif hk1_vl is not None:
        flow_str = f"HK1 Vorlauf {hk1_vl:.1f} °C (Soll –)"
    else:
        flow_str = "HK1 Vorlauf –"

    if dhw_active:
        flow_str += " (WW-Ladung aktiv)"

    bullet2 = f"- **Aktuelle Effizienz:** {burner_str} • {cond_str} • {flow_str}"

    # Bullet 3: Vortags-Bilanz (Witterungsbereinigt)
    kwh_y, idx_y, _dt_y, clamped, _raum_ref = _resolve_yesterday_energy_and_index(
        telemetry, historical_context
    )
    out_y_avg = _finite_float(historical_context.get("aussen_temp_yesterday_avg"))
    idx_7d = _finite_float(historical_context.get("heating_index_7d_avg"))
    days_7d = _finite_int(historical_context.get("heating_index_7d_days"))

    kwh_str = f"{kwh_y:.2f} kWh" if kwh_y is not None else "–"
    out_str = f"Ø {out_y_avg:.1f} °C außen" if out_y_avg is not None else "Außen Ø –"

    if kwh_y is not None and kwh_y == 0.0:
        b3_left = f"Heizen {kwh_str} bei {out_str}" if out_y_avg is not None else f"Heizen {kwh_str} ({out_str})"
        b3_right = "0.00 kWh/K (kein Heizbetrieb)"
    elif idx_y is not None:
        b3_left = f"Heizen {kwh_str} bei {out_str}"
        clamp_note = "ΔT ≥ 2.0 K, " if clamped else ""
        if idx_7d is not None and idx_7d > 0.0 and (days_7d is None or days_7d >= 2):
            pct_diff, summary_band, _ = _classify_index_deviation(idx_y, idx_7d)
            schnitt_lbl = (
                f"7d-Schnitt ({days_7d} Tage)" if days_7d is not None and days_7d < 7 else "7d-Schnitt"
            )
            b3_right = f"{idx_y:.2f} kWh/K ({clamp_note}{pct_diff:+.1f} % vs. {schnitt_lbl}, {summary_band})"
        else:
            b3_right = f"{idx_y:.2f} kWh/K ({clamp_note}Einzeltag, noch kein 7d-Vergleich)"
    else:
        if kwh_y is not None:
            b3_left = f"Heizen {kwh_str} • {out_str}"
            b3_right = "Index – (keine Vortags-Wetterdaten)"
        elif out_y_avg is not None:
            b3_left = f"Heizen – bei {out_str}"
            b3_right = "Index –"
        else:
            b3_left = "Heizen – • Außen Ø –"
            b3_right = "Index – (keine Vortagsdaten)"

    bullet3 = f"- **Vortags-Bilanz (Witterungsbereinigt):** {b3_left} • {b3_right}"

    # Bullet 4: Hydraulik & Druck
    p_c_min = _finite_float(historical_context.get("pressure_clean_24h_min"))
    p_c_max = _finite_float(historical_context.get("pressure_clean_24h_max"))
    p_c_delta = _finite_float(historical_context.get("pressure_clean_24h_delta"))
    p_r_min = _finite_float(historical_context.get("pressure_24h_min"))
    p_r_max = _finite_float(historical_context.get("pressure_24h_max"))
    p_r_delta = _finite_float(historical_context.get("pressure_24h_delta"))
    p_now = _finite_float(telemetry.get("wasserdruck_bar"))

    c_delta_val: float | None = p_c_delta
    if p_c_min is not None and p_c_max is not None:
        if c_delta_val is None:
            c_delta_val = round(p_c_max - p_c_min, 2)
        corridor_str = f"24h {p_c_min:.2f}–{p_c_max:.2f} bar (Δ {c_delta_val:.2f} bar)"
    elif p_r_min is not None and p_r_max is not None:
        r_delta_val = p_r_delta if p_r_delta is not None else round(p_r_max - p_r_min, 2)
        corridor_str = f"24h {p_r_min:.2f}–{p_r_max:.2f} bar (Δ {r_delta_val:.2f} bar)"
    elif p_now is not None:
        corridor_str = f"Aktuell {p_now:.2f} bar"
    else:
        corridor_str = "Druck –"

    anom_total = _finite_int(historical_context.get("pressure_24h_anomaly_count")) or 0
    crit_low_cnt = _finite_int(historical_context.get("pressure_24h_crit_low_count")) or 0
    low_cnt = _finite_int(historical_context.get("pressure_24h_low_count")) or 0
    high_cnt = _finite_int(historical_context.get("pressure_24h_high_count")) or 0
    anom_min = _finite_float(historical_context.get("pressure_24h_anomaly_min_bar"))
    anom_max = _finite_float(historical_context.get("pressure_24h_anomaly_max_bar"))

    drops_24h = historical_context.get("pressure_drops_24h")
    drop_list = (
        [d for d in drops_24h if isinstance(d, Mapping)]
        if isinstance(drops_24h, Sequence) and not isinstance(drops_24h, (str, bytes))
        else []
    )
    non_ww_drops = [d for d in drop_list if not d.get("is_ww_switch")]
    ww_drops = [d for d in drop_list if d.get("is_ww_switch")]

    has_hist_pressure = any(
        k in historical_context
        for k in (
            "pressure_24h_anomaly_count",
            "pressure_clean_24h_delta",
            "pressure_24h_delta",
            "pressure_drops_24h",
        )
    )
    live_eval_anomaly = (not has_hist_pressure) and pressure_eval.get("status") in (
        "low",
        "critical_low",
        "elevated",
        "critical_high",
    )

    anom_parts: list[str] = []
    if anom_total > 0:
        sub_parts: list[str] = []
        if crit_low_cnt > 0:
            min_hint = f" (Min {anom_min:.2f} bar)" if anom_min is not None else ""
            sub_parts.append(f"{crit_low_cnt}x krit. Unterdruck{min_hint}")
        if low_cnt > 0:
            min_hint = f" (Min {anom_min:.2f} bar)" if crit_low_cnt == 0 and anom_min is not None else ""
            sub_parts.append(f"{low_cnt}x Nachfüllbereich{min_hint}")
        if high_cnt > 0:
            max_hint = f" (Max {anom_max:.2f} bar)" if anom_max is not None else ""
            sub_parts.append(f"{high_cnt}x Überdruck{max_hint}")
        if not sub_parts:
            word = "Druckanomalie" if anom_total == 1 else "Druckanomalien"
            sub_parts.append(f"{anom_total} {word}")
        anom_parts.extend(sub_parts)

    if non_ww_drops:
        valid_ps = [p for p in (_finite_float(d.get("pressure")) for d in non_ww_drops) if p is not None]
        p_hint = f" (Min {min(valid_ps):.2f} bar)" if valid_ps else ""
        drop_lbl = "nicht-WW Druckabfall" if len(non_ww_drops) == 1 else "nicht-WW Druckabfälle"
        anom_parts.append(f"{len(non_ww_drops)} {drop_lbl}{p_hint}")

    if c_delta_val is not None and c_delta_val > 0.35:
        anom_parts.append("erhöhte Amplitude (> 0.35 bar)")

    if live_eval_anomaly:
        eval_title = pressure_eval.get("title") or pressure_eval.get("label") or "Druckanomalie"
        anom_parts.append(str(eval_title))

    if anom_parts:
        hyd_status = ", ".join(anom_parts)
    elif p_c_min is None and p_r_min is None and p_now is None:
        hyd_status = "Keine Messwerte"
    elif ww_drops:
        imp_word = "WW-Schaltimpuls" if len(ww_drops) == 1 else "WW-Schaltimpulse"
        hyd_status = f"Keine Auffälligkeiten ({len(ww_drops)} {imp_word} ausgefiltert)"
    else:
        hyd_status = "Keine Auffälligkeiten"

    bullet4 = f"- **Hydraulik & Druck:** {corridor_str} • {hyd_status}"

    return [
        _cap_summary_bullet(bullet1),
        _cap_summary_bullet(bullet2),
        _cap_summary_bullet(bullet3),
        _cap_summary_bullet(bullet4),
    ]


def _fmt_outdoor_window(
    prefix: str,
    avg_v: float | None,
    min_v: float | None,
    max_v: float | None,
) -> str | None:
    """Format rolling outdoor temperature window summary."""
    if avg_v is None:
        return None
    if min_v is not None and max_v is not None:
        return f"{prefix}: Ø {avg_v:.1f} °C ({min_v:.1f}–{max_v:.1f} °C)"
    return f"{prefix}: Ø {avg_v:.1f} °C"


def _write_section7_weather_rows(
    buf: io.StringIO,
    telemetry: Mapping[str, Any],
    historical_context: Mapping[str, Any],
) -> int:
    """Append the 3 weather & weather-normalized heating index rows to Section 7."""
    y_date_raw = historical_context.get("yesterday_date")
    if (
        isinstance(y_date_raw, str)
        and y_date_raw.strip()
        and y_date_raw.strip().lower() not in ("none", "nan", "undefined")
    ):
        y_date_label = f"Vortag {y_date_raw.strip()} (00:00–24:00 Uhr)"
    else:
        y_date_label = "Vortag (00:00–24:00 Uhr)"

    out_y_avg = _finite_float(historical_context.get("aussen_temp_yesterday_avg"))
    out_y_min = _finite_float(historical_context.get("aussen_temp_yesterday_min"))
    out_y_max = _finite_float(historical_context.get("aussen_temp_yesterday_max"))
    kwh_y, idx_y, _dt_y, clamped_y, raum_ref = _resolve_yesterday_energy_and_index(
        telemetry, historical_context
    )

    if out_y_avg is not None:
        if out_y_min is not None and out_y_max is not None:
            out_y_val = f"Ø {out_y_avg:.1f} °C (Min {out_y_min:.1f} °C / Max {out_y_max:.1f} °C)"
        else:
            out_y_val = f"Ø {out_y_avg:.1f} °C"
        raw_dt_display = round(raum_ref - out_y_avg, 1)
        if raw_dt_display == 0.0:
            raw_dt_display = 0.0
        out_y_eval = f"Referenz zu Vortags-Wärmemenge (ΔT zu {raum_ref:.1f} °C: {raw_dt_display:.1f} K)"
    else:
        out_y_val = "–"
        out_y_eval = "–"

    buf.write(f"| Außentemperatur Vortag | {y_date_label} | {out_y_val} | {out_y_eval} |\n")

    out_24h_avg = _finite_float(historical_context.get("aussen_temp_24h_avg"))
    out_24h_min = _finite_float(historical_context.get("aussen_temp_24h_min"))
    out_24h_max = _finite_float(historical_context.get("aussen_temp_24h_max"))
    out_7d_avg = _finite_float(historical_context.get("aussen_temp_7d_avg"))
    out_7d_min = _finite_float(historical_context.get("aussen_temp_7d_min"))
    out_7d_max = _finite_float(historical_context.get("aussen_temp_7d_max"))

    win_parts = [
        p
        for p in (
            _fmt_outdoor_window("24h", out_24h_avg, out_24h_min, out_24h_max),
            _fmt_outdoor_window("7d", out_7d_avg, out_7d_min, out_7d_max),
        )
        if p is not None
    ]
    out_trend_val = " • ".join(win_parts) if win_parts else "–"
    if out_24h_avg is not None and out_7d_avg is not None:
        trend_diff = round(out_24h_avg - out_7d_avg, 1)
        if trend_diff == 0.0:
            trend_diff = 0.0
        if trend_diff > 1.0:
            out_trend_eval = f"Aufwärmphase ({trend_diff:+.1f} K vs. 7d)"
        elif trend_diff < -1.0:
            out_trend_eval = f"Auskühlphase ({trend_diff:+.1f} K vs. 7d)"
        else:
            out_trend_eval = f"Witterung stabil ({trend_diff:+.1f} K vs. 7d)"
    else:
        out_trend_eval = "–"

    buf.write(
        f"| Außentemperatur Trend (24h & 7 Tage) | Rollierend 24h vs. 7 Tage | {out_trend_val} | {out_trend_eval} |\n"
    )

    days_7d = _finite_int(historical_context.get("heating_index_7d_days"))
    idx_7d = _finite_float(historical_context.get("heating_index_7d_avg"))

    if days_7d is not None and 0 < days_7d < 7:
        day_unit = "Tag" if days_7d == 1 else "Tage"
        idx_scope = f"Vortag vs. 7-Tage-Schnitt ({days_7d} {day_unit})"
        avg_7d_lbl = f"7d-Schnitt ({days_7d} {day_unit}): {idx_7d:.2f} kWh/K" if idx_7d is not None else ""
    else:
        idx_scope = "Vortag vs. 7-Tage-Schnitt"
        avg_7d_lbl = f"7d-Schnitt: {idx_7d:.2f} kWh/K" if idx_7d is not None else ""

    has_7d_comp = idx_7d is not None and idx_7d > 0.0 and (days_7d is None or days_7d >= 2)
    if kwh_y is not None and kwh_y == 0.0:
        if has_7d_comp:
            idx_val = f"0.00 kWh/K (kein Heizbetrieb • {avg_7d_lbl})"
        else:
            idx_val = "0.00 kWh/K (kein Heizbetrieb am Vortag)"
        idx_eval = "Kein Heizbetrieb am Vortag"
    elif idx_y is not None:
        if has_7d_comp:
            idx_val = f"{idx_y:.2f} kWh/K ({avg_7d_lbl})"
            pct_diff, _, band_s7 = _classify_index_deviation(idx_y, idx_7d)
            idx_eval = f"{pct_diff:+.1f} % vs. 7d-Schnitt • {band_s7}"
        else:
            idx_val = f"{idx_y:.2f} kWh/K"
            idx_eval = "Einzeltag (noch kein 7d-Vergleich)"
        if clamped_y:
            idx_eval += " • ΔT auf 2.0 K begrenzt"
    else:
        idx_val = f"– ({avg_7d_lbl})" if has_7d_comp else "–"
        idx_eval = "–"

    buf.write(f"| Heiz-Effizienz-Index Vortag | {idx_scope} | {idx_val} | {idx_eval} |\n")
    return 3


def _write_section7_ww_rows(
    buf: io.StringIO,
    telemetry: Mapping[str, Any],
    historical_context: Mapping[str, Any],
) -> int:
    """Append the 4 warm-water (WW) history & standby analysis rows to Section 7."""
    # 1. WW-Temperatur-Bandbreite (24h)
    ww_t_min = _finite_float(historical_context.get("ww_temp_24h_min"))
    ww_t_max = _finite_float(historical_context.get("ww_temp_24h_max"))
    ww_t_delta = _finite_float(historical_context.get("ww_temp_24h_delta"))
    ww_t_min_ts = _finite_int(historical_context.get("ww_temp_24h_min_ts"))
    ww_t_max_ts = _finite_int(historical_context.get("ww_temp_24h_max_ts"))

    if ww_t_min is not None and ww_t_max is not None:
        if ww_t_delta is None:
            ww_t_delta = round(ww_t_max - ww_t_min, 1)
        if ww_t_delta == 0.0:
            ww_t_delta = 0.0
        min_hm = _fmt_ts_hm(ww_t_min_ts)
        max_hm = _fmt_ts_hm(ww_t_max_ts)
        if min_hm != "–" and max_hm != "–":
            ww_temp_val = (
                f"{ww_t_min:.1f} °C ({min_hm} Uhr) – "
                f"{ww_t_max:.1f} °C ({max_hm} Uhr) • Δ {ww_t_delta:.1f} K"
            )
        else:
            ww_temp_val = f"{ww_t_min:.1f} – {ww_t_max:.1f} °C • Δ {ww_t_delta:.1f} K"

        if ww_t_min >= 45.0:
            ww_temp_eval = "Komfortbereich gehalten (Min ≥ 45 °C)"
        elif ww_t_min >= 40.0:
            ww_temp_eval = "Unter Komfortbereich abgefallen (Min < 45 °C)"
        else:
            ww_temp_eval = "Stark abgefallen (Min < 40 °C • Nachladung/Zirkulation prüfen)"
    else:
        ww_temp_val = "–"
        ww_temp_eval = "Datenbasis unzureichend"

    buf.write(
        f"| WW-Temperatur-Bandbreite (24h) | Min / Max / Delta (24h) | {ww_temp_val} | {ww_temp_eval} |\n"
    )

    # 2. WW-Nachtverlust (Standby-Rate)
    nl_status = str(historical_context.get("ww_night_loss_status") or "").strip().lower()
    nl_delta = _finite_float(historical_context.get("ww_night_loss_delta_k"))
    nl_rate = _finite_float(historical_context.get("ww_night_loss_rate_k_h"))
    nl_start_t = _finite_float(historical_context.get("ww_night_loss_start_temp"))
    nl_end_t = _finite_float(historical_context.get("ww_night_loss_end_temp"))
    nl_start_ts = _finite_int(historical_context.get("ww_night_loss_start_ts"))
    nl_end_ts = _finite_int(historical_context.get("ww_night_loss_end_ts"))
    nl_is_fallback = bool(historical_context.get("ww_night_loss_is_fallback"))

    nl_scope = _format_ww_night_scope(
        historical_context.get("ww_night_loss_start_date"),
        historical_context.get("ww_night_loss_end_date"),
        nl_start_ts,
        nl_end_ts,
        nl_is_fallback,
    )
    if nl_delta is not None and nl_rate is not None and nl_start_t is not None and nl_end_t is not None:
        if nl_delta == 0.0:
            nl_delta = 0.0
        if nl_rate == 0.0:
            nl_rate = 0.0
        delta_str = f"{nl_delta:+.1f} K" if nl_delta != 0.0 else "0.0 K"
        rate_str = f"{nl_rate:+.2f} K/h" if nl_rate != 0.0 else "0.00 K/h"
        s_hm = _fmt_ts_hm(nl_start_ts)
        e_hm = _fmt_ts_hm(nl_end_ts)
        if s_hm != "–" and e_hm != "–":
            nl_val = f"{delta_str} ({rate_str} • {nl_start_t:.1f} → {nl_end_t:.1f} °C, {s_hm}–{e_hm} Uhr)"
        else:
            nl_val = f"{delta_str} ({rate_str} • {nl_start_t:.1f} → {nl_end_t:.1f} °C)"

        loss_rate = max(0.0, -nl_rate)
        if loss_rate <= 0.6:
            nl_eval = "Gute Speicherhaltung (kein Schwerkraftverlust)"
        elif loss_rate <= 1.0:
            nl_eval = "Leicht erhöhter Standby-Verlust"
        else:
            nl_eval = "Auffällig hoch (Zirkulation / Rückschlagklappe prüfen)"
    elif nl_status == "disturbed":
        nl_val = "–"
        nl_eval = "Keine ungestörte Standby-Phase"
    else:
        nl_val = "–"
        nl_eval = "Datenbasis unzureichend"

    buf.write(f"| WW-Nachtverlust (Standby-Rate) | {nl_scope} | {nl_val} | {nl_eval} |\n")

    # 3. WW-Ladezyklen (24h)
    cyc_count = _finite_int(historical_context.get("ww_cycles_24h_count"))
    cyc_dur = _finite_float(historical_context.get("ww_cycles_24h_duration_min"))
    raw_starts = historical_context.get("ww_cycles_24h_starts")
    valid_starts = (
        [
            ts_val
            for ts_val in (_finite_int(s) for s in raw_starts)
            if ts_val is not None and ts_val > 0
        ]
        if isinstance(raw_starts, Sequence) and not isinstance(raw_starts, (str, bytes))
        else []
    )

    if cyc_count is None or cyc_count < 0:
        cyc_val = "–"
        cyc_eval = "Datenbasis unzureichend"
    elif cyc_count == 0:
        cyc_val = "0 Zyklen"
        cyc_eval = "Keine Ladung im 24h-Fenster"
    else:
        cyc_word = "Zyklus" if cyc_count == 1 else "Zyklen"
        dur_part = f" • ~{int(round(cyc_dur))} Min gesamt" if cyc_dur is not None and cyc_dur >= 0.0 else ""
        hm_list = [_fmt_ts_hm(s) for s in valid_starts]
        hm_list = [hm for hm in hm_list if hm != "–"]
        if hm_list:
            shown = hm_list[:8]
            suffix = ", …" if len(hm_list) > 8 else ""
            start_lbl = "Start" if len(hm_list) == 1 else "Starts"
            starts_part = f" ({start_lbl}: {', '.join(shown)}{suffix} Uhr)"
        else:
            starts_part = ""
        cyc_val = f"{cyc_count} {cyc_word}{dur_part}{starts_part}"
        cyc_eval = "Normal (1–2 Ladungen/Tag)" if cyc_count <= 2 else "Häufige Nachladungen (≥ 3/Tag)"

    buf.write(f"| WW-Ladezyklen (24h) | Letzte 24 Stunden | {cyc_val} | {cyc_eval} |\n")

    # 4. WW-Wärmemenge (Vortag vs. 7d-Schnitt)
    if "ww_kwh_yesterday" in historical_context:
        ww_y = _finite_float(historical_context.get("ww_kwh_yesterday"))
    else:
        ww_y = _finite_float(telemetry.get("waermemenge_ww_kwh"))
    if ww_y is not None and ww_y < 0.0:
        ww_y = None

    ww_7d_avg = _finite_float(historical_context.get("ww_kwh_7d_avg"))
    ww_7d_days = _finite_int(historical_context.get("ww_kwh_7d_days"))

    if ww_7d_days is not None and 0 < ww_7d_days < 7:
        day_unit = "Tag" if ww_7d_days == 1 else "Tage"
        ww_scope = f"Vortag vs. 7-Tage-Schnitt ({ww_7d_days} {day_unit})"
        avg_7d_lbl = f"7d-Schnitt ({ww_7d_days} {day_unit}): {ww_7d_avg:.2f} kWh" if ww_7d_avg is not None else ""
    else:
        ww_scope = "Vortag vs. 7-Tage-Schnitt"
        avg_7d_lbl = f"7d-Schnitt: {ww_7d_avg:.2f} kWh" if ww_7d_avg is not None else ""

    has_7d_comp = ww_7d_avg is not None and ww_7d_avg > 0.0 and (ww_7d_days is None or ww_7d_days >= 2)
    if ww_y is not None and ww_y == 0.0:
        ww_val = f"0.00 kWh ({avg_7d_lbl})" if has_7d_comp else "0.00 kWh"
        ww_eval = "Kein WW-Verbrauch am Vortag"
    elif ww_y is not None:
        if has_7d_comp:
            ww_val = f"{ww_y:.2f} kWh ({avg_7d_lbl})"
            pct_diff, _, band_s7 = _classify_index_deviation(ww_y, ww_7d_avg)
            ww_eval = f"{pct_diff:+.1f} % vs. 7d-Schnitt • {band_s7}"
        else:
            ww_val = f"{ww_y:.2f} kWh"
            ww_eval = "Einzeltag (noch kein 7d-Vergleich)"
    else:
        ww_val = f"– ({avg_7d_lbl})" if has_7d_comp else "–"
        ww_eval = "Datenbasis unzureichend"

    buf.write(f"| WW-Wärmemenge (Vortag vs. 7d-Schnitt) | {ww_scope} | {ww_val} | {ww_eval} |\n")
    return 4


_PARAM_TELEMETRY_FALLBACK_KEYS: dict[str, str] = {
    "sg_aussentemperatur": "aussen_temp",
    "hk1_betriebsart_vorgabe": "betriebsmodus",
    "hk1_raumsoll_aktuell": "hk1_raum_soll",
    "hk1_vorlaufsoll_aktuell": "hk1_vorlauf_soll",
    "hk1_vorlaufisttemperatur": "hk1_vorlauf_temp",
    "ww_push": "ww_push_aktiv",
    "ww_soll_aktuell": "warmwasser_soll",
    "ww_isttemperatur": "warmwasser_temp",
    "wtc_istleistung": "modulation",
    "wtc_kesseltemperatur": "vorlauf_temp",
    "wtc_abgastemperatur": "abgas_temp",
    "wtc_ruecklauftemperatur": "ruecklauf_temp",
    "wtc_geblaese_rpm": "geblaese_rpm",
    "wtc_volumenstrom_vpt": "volumenstrom_lh",
    "wtc_anlagendruck": "wasserdruck_bar",
    "wtc_pumpe_modulation": "pumpe_leistung",
    "wtc_waermeleistung": "waermeleistung_kw",
    "wtc_tageswaerme_gesamt": "waermemenge_kwh",
    "wtc_tageswaerme_heizen": "waermemenge_heizen_kwh",
    "wtc_tageswaerme_ww": "waermemenge_ww_kwh",
    "wtc_brennerstarts": "starts",
    "wtc_betriebsstunden": "betriebsstunden",
}


def _fmt_val(val: Any, unit: str = "", decimals: int = 1, strip_zeros: bool = False) -> str:
    """Format a telemetry value with unit, handling None gracefully."""
    if val is None or isinstance(val, bool):
        return "–"
    if isinstance(val, (int, float)):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return "–"
        if decimals <= 0:
            formatted = f"{int(round(val))}"
        else:
            rounded = round(float(val), decimals)
            if rounded == 0.0:
                rounded = 0.0
            formatted = f"{rounded:.{decimals}f}"
            if strip_zeros:
                formatted = formatted.rstrip("0").rstrip(".")
        return f"{formatted} {unit}".strip()
    return f"{val} {unit}".strip()


def _fmt_ts_hm(ts: int | None) -> str:
    """Format a unix timestamp as 'HH:MM' in Berlin local time."""
    if ts is None or ts <= 0:
        return "–"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BERLIN_TZ)
    return dt.strftime("%H:%M")


def _format_ww_night_scope(
    start_date_raw: Any,
    end_date_raw: Any,
    start_ts: int | None,
    end_ts: int | None,
    is_fallback: bool,
) -> str:
    """Format the Section 7 WW night-loss scope label including concrete evaluated night dates."""
    start_d: date | None = None
    end_d: date | None = None
    if isinstance(start_date_raw, str) and isinstance(end_date_raw, str):
        try:
            start_d = date.fromisoformat(start_date_raw.strip())
            end_d = date.fromisoformat(end_date_raw.strip())
        except ValueError:
            start_d = None
            end_d = None

    if start_d is None or end_d is None:
        ref_ts = end_ts if (end_ts is not None and end_ts > 0) else start_ts
        if ref_ts is not None and ref_ts > 0:
            dt = datetime.fromtimestamp(ref_ts, tz=timezone.utc).astimezone(BERLIN_TZ)
            if dt.hour >= 12:
                start_d = dt.date()
                end_d = start_d + timedelta(days=1)
            else:
                end_d = dt.date()
                start_d = end_d - timedelta(days=1)

    if start_d is not None and end_d is not None:
        if start_d.month == end_d.month and start_d.year == end_d.year:
            night_label = f"Nacht {start_d.day:02d}./{end_d.day:02d}.{end_d.month:02d}."
        else:
            night_label = (
                f"Nacht {start_d.day:02d}.{start_d.month:02d}./"
                f"{end_d.day:02d}.{end_d.month:02d}."
            )
        if is_fallback:
            return f"{night_label} (Teilintervall 22:30–04:30 Uhr)"
        return f"{night_label} (23:00–04:00 Uhr)"

    return "Teilintervall (22:30–04:30 Uhr)" if is_fallback else "Nachtfenster 23:00–04:00 Uhr"


def _fmt_curve_label(name: str, vl: Any, r: Any, fallback: str) -> str:
    """Format a heating curve steepness label dynamically from register setpoints."""
    if vl is not None and r is not None:
        try:
            vl_num = float(vl)
            r_num = float(r)
            vl_s = f"{int(round(vl_num))}" if vl_num.is_integer() else f"{vl_num:.1f}"
            r_s = f"{int(round(r_num))}" if r_num.is_integer() else f"{r_num:.1f}"
            return f"Steilheit {name} ({vl_s}/{r_s})"
        except (ValueError, TypeError):
            pass
    return f"Steilheit {name} ({fallback})"


def _format_capi_latency(latency_ms: int | None, reg_count: int) -> str:
    """Format total CAPI poll latency and average latency per confirmed register."""
    if latency_ms is None:
        return "–"
    total_part = (
        f"{latency_ms / 1000:.1f} s gesamt"
        if latency_ms >= 1000
        else f"{latency_ms} ms gesamt"
    )
    if reg_count > 0:
        avg_ms = round(latency_ms / reg_count)
        return f"{total_part} • Ø {avg_ms} ms/Reg"
    return total_part


def _format_filtered_drops_hint(drops: Sequence[Mapping[str, Any]] | None) -> str:
    """Format a compact informational hint summarizing filtered switching pressure drops."""
    if not drops:
        return ""
    is_ww = any(bool(d.get("is_ww_switch")) for d in drops)
    singular = "WW-Schaltimpuls" if is_ww else "Schalt-Drop"
    plural = "WW-Schaltimpulse" if is_ww else "Schalt-Drops"
    if len(drops) == 1:
        d0 = drops[0]
        d0_bar = _fmt_val(d0.get("pressure"), "bar", 2)
        d0_time = _fmt_ts_hm(d0.get("timestamp"))
        if d0_time != "–":
            return f"1x {singular} auf {d0_bar} um {d0_time} Uhr gefiltert"
        return f"1x {singular} auf {d0_bar} gefiltert"
    pressures = [float(d["pressure"]) for d in drops if d.get("pressure") is not None]
    if pressures:
        min_bar = _fmt_val(min(pressures), "bar", 2)
        return f"{len(drops)}x {plural} gefiltert, Roh-Min {min_bar}"
    return f"{len(drops)}x {plural} gefiltert"


def generate_telemetry_markdown(
    telemetry: dict[str, Any],
    raw_snapshot: dict[str, Any] | None = None,
    latency_ms: int | None = None,
    fault_info: dict[str, Any] | None = None,
    historical_context: dict[str, Any] | None = None,
    recent_pressure_samples: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, int]:
    """Generate a comprehensive, structured GitHub Flavored Markdown export of a telemetry poll.

    Returns:
        (markdown_string, data_points_count)
    """
    ts = int(telemetry.get("timestamp") or 0)
    if ts > 0:
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        dt_berlin = dt_utc.astimezone(BERLIN_TZ)
        dt_local_str = dt_berlin.strftime("%Y-%m-%d %H:%M:%S %Z")
        dt_utc_str = dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
    else:
        dt_local_str = "–"
        dt_utc_str = "–"

    raw_snapshot = raw_snapshot or {}
    historical_context = historical_context or {}
    data_points_count = 0

    # Derive pressure analysis
    pressure_bar = telemetry.get("wasserdruck_bar")
    hk1_status = telemetry.get("hk1_status")
    hk1_vl_temp = telemetry.get("hk1_vorlauf_temp")
    pressure_eval = evaluate_water_pressure(
        pressure_bar,
        hk1_status=hk1_status,
        hk1_vorlauf_temp=hk1_vl_temp,
        vorlauf_temp=telemetry.get("vorlauf_temp"),
        ww_status=telemetry.get("ww_status"),
        ww_pumpe=telemetry.get("ww_pumpe"),
        ww_push_aktiv=telemetry.get("ww_push_aktiv"),
        recent_samples=recent_pressure_samples,
        now_ts=ts if ts > 0 else None,
    )

    # Derive temperature differentials
    kessel_temp = telemetry.get("vorlauf_temp")
    ruecklauf_temp = telemetry.get("ruecklauf_temp")
    delta_t = None
    if kessel_temp is not None and ruecklauf_temp is not None:
        delta_t = round(float(kessel_temp) - float(ruecklauf_temp), 1)

    delta_weiche = None
    if kessel_temp is not None and hk1_vl_temp is not None:
        delta_weiche = round(float(kessel_temp) - float(hk1_vl_temp), 1)

    # Status interpretations
    sys_mode_code = telemetry.get("sg_systembetriebsart")
    sys_mode_str = SYSTEMBETRIEBSART_MAP.get(int(sys_mode_code), f"Code {sys_mode_code}") if sys_mode_code is not None else "–"

    hk1_vorgabe_code = telemetry.get("betriebsmodus")
    hk1_vorgabe_str = BETRIEBSART_VORGABE_MAP.get(int(hk1_vorgabe_code), f"Code {hk1_vorgabe_code}") if hk1_vorgabe_code is not None else "–"

    hk1_aktuell_code = telemetry.get("hk1_betriebsart_aktuell")
    hk1_aktuell_str = BETRIEBSART_AKTUELL_MAP.get(int(hk1_aktuell_code), f"Code {hk1_aktuell_code}") if hk1_aktuell_code is not None else "–"

    hk1_status_code = telemetry.get("hk1_status")
    hk1_status_str = STATUS_HK_MAP.get(int(hk1_status_code), f"Status {hk1_status_code}") if hk1_status_code is not None else "–"

    ww_status_code = telemetry.get("ww_status")
    ww_status_str = STATUS_WW_MAP.get(int(ww_status_code), f"Status {ww_status_code}") if ww_status_code is not None else "–"

    brennerphase_code = telemetry.get("wtc_brennerphase")
    brennerphase_str = BETRIEBSPHASE_BRENNER_MAP.get(int(brennerphase_code), f"Phase {brennerphase_code}") if brennerphase_code is not None else "–"

    betriebsphase_code = telemetry.get("wtc_betriebsphase")
    betriebsphase_str = BETRIEBSPHASE_WTC_MAP.get(int(betriebsphase_code), f"Phase {betriebsphase_code}") if betriebsphase_code is not None else "–"

    flamme_code = telemetry.get("flamme")
    flamme_str = "Aktiv (Flamme erkannt)" if flamme_code in (1, True) else "Aus (Keine Flamme)"

    ww_push_code = telemetry.get("ww_push_aktiv")
    ww_push_str = "Aktiv (Einmal-Ladung läuft)" if ww_push_code in (1, True) else "Inaktiv"

    # CANopen fault block interpretation
    fault_title = "Nominal (Keine Fehler)"
    fault_desc = "CANopen Bus fehlerfrei"
    fault_hex = telemetry.get("sg_fehlerblock_hex") or "–"
    if fault_info:
        fault_title = fault_info.get("title") or fault_title
        fault_desc = fault_info.get("description") or fault_desc
        if fault_info.get("raw_hex"):
            fault_hex = fault_info["raw_hex"]
    elif telemetry.get("fehlercode"):
        fault_title = f"Fehlercode {telemetry['fehlercode']}"
        fault_desc = f"Aktiver Störcode {telemetry['fehlercode']}"

    total_regs = len(PARAMETERS)
    confirmed_regs = (
        sum(
            1
            for v in raw_snapshot.values()
            if isinstance(v, dict) and v.get("cm", 2) == 2 and v.get("vs", 1) > 0
        )
        if raw_snapshot
        else 0
    )
    if raw_snapshot and telemetry and confirmed_regs >= total_regs:
        latency_str = _format_capi_latency(latency_ms, confirmed_regs)
        bus_status_str = (
            f"Nominal (Latenz: {latency_str}, {confirmed_regs}/{total_regs} Register bestätigt)"
        )
    elif raw_snapshot and confirmed_regs > 0:
        latency_str = _format_capi_latency(latency_ms, confirmed_regs)
        bus_status_str = (
            f"Eingeschränkt (Latenz: {latency_str}, {confirmed_regs}/{total_regs} Register bestätigt)"
        )
    elif telemetry:
        latency_str = _format_capi_latency(latency_ms, 0)
        bus_status_str = (
            f"Cache / DB-Snapshot (Latenz: {latency_str}, 0/{total_regs} Live-CAPI-Register bestätigt)"
        )
    else:
        latency_str = _format_capi_latency(latency_ms, 0)
        bus_status_str = (
            f"Degraded / Keine Telemetrie (Latenz: {latency_str}, 0/{total_regs} Register bestätigt)"
        )

    maint = PLANT_MASTER_DATA["last_maintenance"]
    buf = io.StringIO()
    buf.write("# Weishaupt WTC Telemetrie — Voll-Export (Fresh Poll)\n\n")
    buf.write(f"- **Erfassungszeitpunkt:** {dt_local_str} ({dt_utc_str})\n")
    buf.write(f"- **CAPI Bus Status:** {bus_status_str}\n")
    buf.write(f"- **Fehlerstatus:** {fault_title} (`{fault_hex}`) — {fault_desc}\n")
    buf.write(
        f"- **Anlagendruck:** {pressure_eval.get('title', 'Anlagendruck')} ({_fmt_val(pressure_bar, 'bar', 2)} • "
        f"Sollbereich: {pressure_eval.get('optimal_range', '1.50–1.85 bar')} • {pressure_eval.get('context_label', '–')})\n"
    )
    buf.write(
        f"- **Modell:** {PLANT_MASTER_DATA['model']} • "
        f"**Serial-Nr.:** `{PLANT_MASTER_DATA['serial_number']}` • "
        f"**Baujahr:** `{PLANT_MASTER_DATA['manufacture_year']}`\n"
    )
    buf.write(f"- **Topologie:** {PLANT_MASTER_DATA['topology']}\n")
    buf.write(
        f"- **Letzte Wartung:** {maint['date']} bei {maint['operating_hours']} / {maint['starts']} "
        f"(Weishaupt Wartungsset WTC-G 15-B `{maint['kit_article']}` verbaut: {maint['work_performed']})\n\n"
    )

    buf.write("## Management Summary\n\n")
    for summary_bullet in _build_management_summary(
        telemetry=telemetry,
        fault_title=fault_title,
        pressure_eval=pressure_eval,
        historical_context=historical_context,
    ):
        buf.write(f"{summary_bullet}\n")
    buf.write("\n")

    def write_table(
        title: str,
        rows: list[tuple[str, str, str, str]],
        heading_prefix: str = "##",
    ) -> None:
        nonlocal data_points_count
        buf.write(f"{heading_prefix} {title}\n\n")
        buf.write("| Messgröße | Beschreibung | Wert | Einheit |\n")
        buf.write("|---|---|---|---|\n")
        for metric, desc, val_str, unit in rows:
            data_points_count += 1
            buf.write(f"| {metric} | {desc} | {val_str} | {unit} |\n")
        buf.write("\n")

    # 1. System & Betriebsmodi
    write_table(
        "1. System- & Betriebsmodi",
        [
            ("Systembetriebsart", "Zentraler WEM-Systemstatus", sys_mode_str, "Modus"),
            ("HK1 Betriebsart Vorgabe", "Eingestellte Vorgabe Heizkreis 1", hk1_vorgabe_str, "Programm"),
            ("HK1 Betriebsart Aktuell", "Effektive Betriebsart HK1", hk1_aktuell_str, "Status"),
            ("HK1 Status", "Detaillierter Betriebszustand HK1", hk1_status_str, "Code"),
            ("Sommer/Winter-Umschaltung", "Aktive Sommerabschaltung HK1", "Aktiv" if telemetry.get("hk1_sowi_umschaltung") == 1 else "Inaktiv", "Schalter"),
            ("WTC Betriebsphase", "Gesamtbetriebszustand Kessel", betriebsphase_str, "Phase"),
            ("WTC Brennerphase", "Feuerungsmanager Betriebsphase", brennerphase_str, "Phase"),
            ("Flammenstatus", "Flammensignal Ionisationselektrode", flamme_str, "Zustand"),
            ("Warmwasser Status", "Zustand Trinkwassererwärmung", ww_status_str, "Status"),
            ("Warmwasser-Push", "Einmalige Komfort-Speicherladung", ww_push_str, "Schalter"),
        ],
    )

    # 2. Temperaturen & Hydraulik
    hk1_vl_soll = telemetry.get("hk1_vorlauf_soll")
    hk1_dev = None
    if hk1_vl_temp is not None and hk1_vl_soll is not None:
        hk1_dev = round(float(hk1_vl_temp) - float(hk1_vl_soll), 1)

    abgas_temp = telemetry.get("abgas_temp")
    brennwert_reserve = None
    if ruecklauf_temp is not None:
        brennwert_reserve = round(NATURAL_GAS_DEW_POINT_C - float(ruecklauf_temp), 1)

    taupunktabstand_abgas = None
    if abgas_temp is not None:
        taupunktabstand_abgas = round(NATURAL_GAS_DEW_POINT_C - float(abgas_temp), 1)

    brennwert_reserve_str = (
        f"{brennwert_reserve:+.1f} K (Kondensation aktiv)"
        if brennwert_reserve is not None and brennwert_reserve > 0
        else (_fmt_val(brennwert_reserve, "K", 1) if brennwert_reserve is not None else "–")
    )

    write_table(
        "2. Temperaturen & Hydraulik",
        [
            ("Kesseltemperatur (Ist)", "Aktuelle Kesselvorlauftemperatur", _fmt_val(telemetry.get("vorlauf_temp"), "°C"), "°C"),
            ("Kesselrücklauf (Ist)", "Kesselrücklauftemperatur", _fmt_val(ruecklauf_temp, "°C"), "°C"),
            ("Kessel-Spreizung (ΔT)", "Differenz Kesselvorlauf zu Rücklauf", _fmt_val(delta_t, "K"), "K"),
            ("Kesselvorlauf (Soll)", "Modulations-Solltemperatur WTC", _fmt_val(telemetry.get("wtc_vorlaufsoll"), "°C"), "°C"),
            ("HK1 Vorlauf (Ist)", "Temperatur nach hydraulischer Weiche", _fmt_val(hk1_vl_temp, "°C"), "°C"),
            ("HK1 Vorlauf (Soll)", "Geforderte Heizkreis-Vorlauftemperatur", _fmt_val(hk1_vl_soll, "°C"), "°C"),
            ("Regelabweichung HK1 Vorlauf", "HK1 Vorlauf Ist minus Vorlauf Soll", f"{hk1_dev:+.1f} K" if hk1_dev is not None else "–", "K"),
            ("Weichen-Offset (ΔT Weiche)", "Kesseltemperatur minus HK1 Vorlauftemperatur", _fmt_val(delta_weiche, "K"), "K"),
            ("Brennwert-Reserve Rücklauf", "Erdgas-Taupunkt (~56 °C) minus Rücklauf Ist", brennwert_reserve_str, "K"),
            ("Taupunktabstand Abgas", "Erdgas-Taupunkt (~56 °C) minus Abgastemperatur", f"{taupunktabstand_abgas:+.1f} K" if taupunktabstand_abgas is not None else "–", "K"),
            ("HK1 Raumtemperatur (Soll)", "Aktive Raumsolltemperatur HK1", _fmt_val(telemetry.get("hk1_raum_soll"), "°C"), "°C"),
            ("HK1 Raumtemperatur (Ist)", "Gemessene Raumtemperatur (Raumgerät)", _fmt_val(telemetry.get("hk1_raum_ist"), "°C"), "°C"),
            ("Warmwasser (Ist)", "Trinkwasserspeichertemperatur", _fmt_val(telemetry.get("warmwasser_temp"), "°C"), "°C"),
            ("Warmwasser (Soll)", "Aktuelle Trinkwassersolltemperatur", _fmt_val(telemetry.get("warmwasser_soll"), "°C"), "°C"),
            ("Außentemperatur", "Witterungsfühler Nordfassade", _fmt_val(telemetry.get("aussen_temp"), "°C"), "°C"),
            ("Abgastemperatur", "Abgasfühler im Abgasstutzen", _fmt_val(abgas_temp, "°C"), "°C"),
            ("Anlagendruck", "Hydraulischer Anlagendruck (WTC Fühler)", _fmt_val(pressure_bar, "bar", 2), "bar"),
        ],
    )

    # 3. Leistung, Modulation & Aktoren
    volumenstrom = telemetry.get("volumenstrom_lh")
    q_calc = None
    if volumenstrom is not None and delta_t is not None:
        q_calc = round((float(volumenstrom) * 1.163 * float(delta_t)) / 1000.0, 2)

    write_table(
        "3. Leistung, Modulation & Aktoren",
        [
            ("Brennerleistung / Modulation", "Aktuelle Brennerauslastung", _fmt_val(telemetry.get("modulation"), "%", 2), "%"),
            ("Momentane Wärmeleistung VPT", "Thermische Leistung aus VPT Sensor", _fmt_val(telemetry.get("waermeleistung_kw"), "kW", 2), "kW"),
            ("Berechnete Wärmeabgabe (Q̇_calc)", "Volumenstrom × 1.163 × ΔT_Kessel / 1000", _fmt_val(q_calc, "kW", 2), "kW"),
            ("Gebläsedrehzahl", "Drehzahl Verbrennungsluftgebläse", _fmt_val(telemetry.get("geblaese_rpm"), "RPM", 0), "RPM"),
            ("Kesselpumpe Modulation", "Drehzahlregelung Umwälzpumpe WTC", _fmt_val(telemetry.get("pumpe_leistung"), "%", 0), "%"),
            ("Volumenstrom VPT", "Durchflussmenge Kesselkreis (VPT)", _fmt_val(volumenstrom, "l/h", 0), "l/h"),
            ("Warmwasser-Ladepumpe / Anforderung", "Status Trinkwasser-Ladepumpe (03/00/2551/02)", "Aktiv" if telemetry.get("ww_pumpe") == 1 else "Aus", "Schalter"),
        ],
    )

    # 4. Heizkennlinie & Solltemperaturen (Transparent setpoint pairs for Normal, Komfort, Absenk)
    vl_norm = telemetry.get("hk1_vorlaufsoll_normal")
    r_norm = telemetry.get("hk1_raumsoll_normal")
    st_norm, vs_norm = compute_curve_from_flow_setpoints(vl_norm, r_norm)

    vl_komf = telemetry.get("hk1_vorlaufsoll_komfort")
    r_komf = telemetry.get("hk1_raumsoll_komfort")
    st_komf, vs_komf = compute_curve_from_flow_setpoints(vl_komf, r_komf)

    vl_abs = telemetry.get("hk1_vorlaufsoll_absenk")
    r_abs = telemetry.get("hk1_raumsoll_absenk")
    st_abs, vs_abs = compute_curve_from_flow_setpoints(vl_abs, r_abs)

    # Active mode interpretation:
    # Priority 1: hk1_status (80 = Komfort, 81 = Normal, 82 = Absenk)
    # Priority 2: hk1_betriebsart_aktuell (12 = Komfort, 11 = Normal, 10 = Absenk)
    # Priority 3: hk1_raumsoll_aktuell / hk1_raum_soll matched against r_komf, r_abs, r_norm
    # Priority 4: betriebsmodus / hk1_betriebsart_vorgabe (6 = Komfort, 7 = Normal, 8 = Absenk)
    # Fallback: Normal

    raumsoll_active = telemetry.get("hk1_raumsoll_aktuell")
    if raumsoll_active is None:
        raumsoll_active = telemetry.get("hk1_raum_soll")

    mode_resolved: str | None = None

    if hk1_status_code == 80:
        mode_resolved = "Komfort"
    elif hk1_status_code == 81:
        mode_resolved = "Normal"
    elif hk1_status_code == 82:
        mode_resolved = "Absenk"
    elif hk1_aktuell_code == 12:
        mode_resolved = "Komfort"
    elif hk1_aktuell_code == 11:
        mode_resolved = "Normal"
    elif hk1_aktuell_code == 10:
        mode_resolved = "Absenk"
    elif raumsoll_active is not None:
        try:
            r_act = float(raumsoll_active)
            if r_komf is not None and math.isclose(r_act, float(r_komf), abs_tol=0.1):
                mode_resolved = "Komfort"
            elif r_abs is not None and math.isclose(r_act, float(r_abs), abs_tol=0.1):
                mode_resolved = "Absenk"
            elif r_norm is not None and math.isclose(r_act, float(r_norm), abs_tol=0.1):
                mode_resolved = "Normal"
        except (ValueError, TypeError):
            pass

    if mode_resolved is None:
        if hk1_vorgabe_code == 6:
            mode_resolved = "Komfort"
        elif hk1_vorgabe_code == 8:
            mode_resolved = "Absenk"
        elif hk1_vorgabe_code == 7:
            mode_resolved = "Normal"

    if mode_resolved == "Komfort":
        active_mode_label = "Komfort"
        active_st = st_komf
        active_vs = vs_komf
    elif mode_resolved == "Absenk":
        active_mode_label = "Absenk"
        active_st = st_abs
        active_vs = vs_abs
    else:
        active_mode_label = "Normal"
        active_st = st_norm
        active_vs = vs_norm

    lbl_norm = _fmt_curve_label("Normal", vl_norm, r_norm, "60/21")
    lbl_komf = _fmt_curve_label("Komfort", vl_komf, r_komf, "64/22.5")
    lbl_abs = _fmt_curve_label("Absenk", vl_abs, r_abs, "45/18.5")

    write_table(
        "4. Heizkennlinie & Solltemperaturen",
        [
            (lbl_norm, "Heizkurven-Steilheit Basis Normalprogramm (Auslegungspunkt -14 °C)", _fmt_val(st_norm, "", 2), "–"),
            (lbl_komf, "Heizkurven-Steilheit Komfort-Zeitfenster (Auslegungspunkt -14 °C)", _fmt_val(st_komf, "", 2), "–"),
            (lbl_abs, "Heizkurven-Steilheit Nachtabsenkung (Auslegungspunkt -14 °C)", _fmt_val(st_abs, "", 2), "–"),
            ("Aktive Steilheit", f"Effektive Steilheit im aktuellen Modus ({active_mode_label})", _fmt_val(active_st, "", 2), "–"),
            ("Parallelverschiebung (Normal)", "Basis-Offset (Raumsoll Normal minus 21.0 °C)", _fmt_val(vs_norm, "°C", 1), "°C"),
            ("Parallelverschiebung (Komfort)", "Offset im Komfort-Fenster (Raumsoll Komfort minus 21.0 °C)", _fmt_val(vs_komf, "°C", 1), "°C"),
            ("Parallelverschiebung (Absenk)", "Offset im Absenkbetrieb (Raumsoll Absenk minus 21.0 °C)", _fmt_val(vs_abs, "°C", 1), "°C"),
            ("Aktive Parallelverschiebung", f"Effektiver Offset im aktuellen Modus ({active_mode_label})", _fmt_val(active_vs, "°C", 1), "°C"),
            ("HK1 Raumsoll Komfort", "Solltemperatur Betriebsart Komfort", _fmt_val(r_komf, "°C"), "°C"),
            ("HK1 Raumsoll Normal", "Solltemperatur Betriebsart Normal", _fmt_val(r_norm, "°C"), "°C"),
            ("HK1 Raumsoll Absenk", "Solltemperatur Absenkbetrieb (Nacht)", _fmt_val(r_abs, "°C"), "°C"),
            ("HK1 Vorlaufsoll Komfort", "Vorlaufsolltemperatur Komfort", _fmt_val(vl_komf, "°C"), "°C"),
            ("HK1 Vorlaufsoll Normal", "Vorlaufsolltemperatur Normal", _fmt_val(vl_norm, "°C"), "°C"),
            ("HK1 Vorlaufsoll Absenk", "Vorlaufsolltemperatur Absenk", _fmt_val(vl_abs, "°C"), "°C"),
            ("Warmwassersoll Normal", "Nenn-Solltemperatur Trinkwasser", _fmt_val(telemetry.get("ww_soll_normal"), "°C"), "°C"),
            ("Warmwassersoll Absenk", "Absenk-Solltemperatur Trinkwasser", _fmt_val(telemetry.get("ww_soll_absenk"), "°C"), "°C"),
        ],
    )

    # 5. Zähler, Wärmemengen & Wartung (Unified: Vortag specifies closed 24h cycle)
    zeit_bis_wartung = telemetry.get("wtc_zeit_bis_wartung")
    wartungsintervall = telemetry.get("wtc_wartungsintervall")
    wartung_faellig = False
    if zeit_bis_wartung is not None and float(zeit_bis_wartung) <= 0:
        wartung_faellig = True
    wartung_status_str = "Wartung fällig (0 h verbleibend)" if wartung_faellig else f"Nominal ({_fmt_val(zeit_bis_wartung, 'h', 0)} verbleibend)"

    sec5_gesamt = (
        historical_context.get("gesamt_kwh_yesterday")
        if historical_context and historical_context.get("gesamt_kwh_yesterday") is not None
        else telemetry.get("waermemenge_kwh")
    )
    sec5_heizen = (
        historical_context.get("heating_kwh_yesterday")
        if historical_context and historical_context.get("heating_kwh_yesterday") is not None
        else telemetry.get("waermemenge_heizen_kwh")
    )
    sec5_ww = (
        historical_context.get("ww_kwh_yesterday")
        if historical_context and historical_context.get("ww_kwh_yesterday") is not None
        else telemetry.get("waermemenge_ww_kwh")
    )

    write_table(
        "5. Zähler, Wärmemengen & Wartung",
        [
            ("Brennerstarts", "Gesamtanzahl Brennerzündungen", _fmt_val(telemetry.get("starts"), "", 0), "Starts"),
            ("Brennerbetriebsstunden", "Gesamtlaufzeit Brenner", _fmt_val(telemetry.get("betriebsstunden"), "h", 1), "h"),
            ("Tageswärmemenge Vortag Gesamt", "Abgeschlossener Wärmeertrag Vortag (00:00–24:00 Uhr)", _fmt_val(sec5_gesamt, "kWh", 2), "kWh"),
            ("Tageswärmemenge Vortag Heizen", "Abgeschlossener Wärmeertrag Vortag (Heizkreis)", _fmt_val(sec5_heizen, "kWh", 2), "kWh"),
            ("Tageswärmemenge Vortag Warmwasser", "Abgeschlossener Wärmeertrag Vortag (Trinkwasser)", _fmt_val(sec5_ww, "kWh", 2), "kWh"),
            ("Zeit bis Wartung", "Verbleibende Brennerstunden bis Wartung", _fmt_val(zeit_bis_wartung, "h", 0), "h"),
            ("Wartungsintervall", "Konfiguriertes Wartungsintervall", _fmt_val(wartungsintervall, "h", 0), "h"),
            ("Wartungsstatus", "Status Weishaupt Wartungsintervall", wartung_status_str, "Status"),
        ],
    )

    proto = PLANT_MASTER_DATA["maintenance_protocol"]
    wq = proto["water_quality"]
    gas = proto["gas_pressure"]
    anode = proto["anode_test"]
    write_table(
        f"Wartungsprotokoll ({proto['date']})",
        [
            ("Letzte W1-Wartung", f"Durchgeführt bei {maint['operating_hours']} / {maint['starts']}", maint["date"], "Datum"),
            ("Wartungsset & Arbeiten", maint["kit"], maint["work_performed"], "Protokoll"),
            (wq["label"], f"Aufbereitet über VE-Patrone von {wq['before']} ({wq['status']})", wq["after"], "µS/cm"),
            (gas["label"], gas["status"], gas["value"], "mbar"),
            (anode["label"], anode["status"], anode["value"], "mA"),
        ],
        heading_prefix="###",
    )

    # 6. CAPI Register-Dump (Alle 45 bestätigten Parameter, dynamic decimals and decoded fault text)
    buf.write("## 6. CAPI Register-Dump (45 bestätigte Kesselparameter)\n\n")
    buf.write("| Key | Adresse (MI/MX/OX/OS) | Parameter-Name | Rohwert (Hex) | Decodierter Wert | Einheit |\n")
    buf.write("|---|---|---|---|---|---|\n")

    for param in PARAMETERS:
        data_points_count += 1
        addr = f"{param.mi_hex}/{param.mx_hex}/{param.ox_hex}/{param.os_hex}"
        snap = raw_snapshot.get(param.key) or {}
        raw_hex = snap.get("raw_hex") or "–"
        if param.key in raw_snapshot:
            decoded = snap.get("decoded")
        else:
            decoded = telemetry.get(param.key)
            if decoded is None:
                fallback_col = _PARAM_TELEMETRY_FALLBACK_KEYS.get(param.key)
                if fallback_col is not None:
                    decoded = telemetry.get(fallback_col)

        if param.key == "sg_fehlerblock":
            val_str = fault_title
        else:
            if param.scale <= 0.01:
                decs = 2
            elif param.scale <= 0.1:
                decs = 1
            else:
                decs = 0 if isinstance(decoded, int) or (isinstance(decoded, float) and decoded.is_integer()) else 1
            val_str = _fmt_val(decoded, decimals=decs)

        buf.write(f"| `{param.key}` | `{addr}` | {param.name} | `{raw_hex}` | {val_str} | {param.unit or '–'} |\n")

    buf.write("\n")

    # 7. Historischer Kontext & Taktung (SQLite)
    if historical_context:
        buf.write("## 7. Historischer Kontext & Taktung (SQLite)\n\n")
        buf.write("| Analysekriterium | Zeitfenster / Bezug | Messwert / Trend | Bewertung / Status |\n")
        buf.write("|---|---|---|---|\n")

        flame_dur = historical_context.get("flame_duration_min")
        is_flamme = bool(historical_context.get("current_flamme"))
        flame_val_str = f"~{int(round(flame_dur))} Min" if flame_dur is not None else "–"
        flame_status_str = (
            f"Brenner aktiv (Flamme erkannt) seit ~{int(round(flame_dur))} Min"
            if is_flamme and flame_dur is not None
            else (f"Brenner im Ruhezustand seit ~{int(round(flame_dur))} Min" if flame_dur is not None else "–")
        )
        data_points_count += 1
        buf.write(f"| Zyklus-Status | Aktueller Zustand ununterbrochen | {flame_val_str} | {flame_status_str} |\n")

        starts_24h = historical_context.get("starts_24h")
        starts_val = f"{starts_24h} Starts" if starts_24h is not None else "–"
        data_points_count += 1
        buf.write(f"| Brennerstarts (24h) | Letzte 24 Stunden | {starts_val} | Zähler-Differenz zu T-24h |\n")

        hours_24h = historical_context.get("hours_24h")
        hours_val = f"{hours_24h:.1f} h" if hours_24h is not None else "–"
        data_points_count += 1
        buf.write(f"| Brennerbetriebsstunden (24h) | Letzte 24 Stunden | {hours_val} | Laufzeit-Differenz zu T-24h |\n")

        avg_run_24h = historical_context.get("avg_run_24h_min")
        avg_run_val = f"{avg_run_24h:.1f} Min / Start" if avg_run_24h is not None else "–"
        if avg_run_24h is None:
            avg_run_eval = "–"
        elif avg_run_24h >= 40.0:
            avg_run_eval = "Geringe Taktung • Stabiler Modulationslauf"
        elif avg_run_24h >= 20.0:
            avg_run_eval = "Moderate Taktung"
        else:
            avg_run_eval = "Erhöhte Taktung"
        data_points_count += 1
        buf.write(f"| Ø Brennerlaufzeit pro Start (24h) | Letzte 24 Stunden | {avg_run_val} | {avg_run_eval} |\n")

        avg_run_life = historical_context.get("avg_run_lifetime_min")
        avg_life_val = f"{avg_run_life:.1f} Min / Start" if avg_run_life is not None else "–"
        data_points_count += 1
        buf.write(f"| Ø Brennerlaufzeit pro Start (Gesamt) | Gesamt-Lebensdauer | {avg_life_val} | Historischer Anlagenschnitt |\n")

        p_min_24h = historical_context.get("pressure_24h_min")
        p_max_24h = historical_context.get("pressure_24h_max")
        p_delta_24h = historical_context.get("pressure_24h_delta")
        p_min_24h_ts = historical_context.get("pressure_24h_min_ts")
        p_min_24h_temp = historical_context.get("pressure_24h_min_temp")
        p_max_24h_ts = historical_context.get("pressure_24h_max_ts")
        p_max_24h_temp = historical_context.get("pressure_24h_max_temp")

        if p_delta_24h is not None and p_min_24h is not None and p_max_24h is not None:
            if p_min_24h_ts is not None and p_max_24h_ts is not None:
                p_24h_val = (
                    f"{p_min_24h:.2f} bar ({_fmt_ts_hm(p_min_24h_ts)} Uhr @ {_fmt_val(p_min_24h_temp, '°C')}) – "
                    f"{p_max_24h:.2f} bar ({_fmt_ts_hm(p_max_24h_ts)} Uhr @ {_fmt_val(p_max_24h_temp, '°C')}) • "
                    f"Δ {p_delta_24h:.2f} bar"
                )
            else:
                p_24h_val = f"{p_min_24h:.2f} – {p_max_24h:.2f} bar (Δ {p_delta_24h:.2f} bar)"
        else:
            p_24h_val = "–"

        p_drops_24h = historical_context.get("pressure_drops_24h") or []
        drop_hint_str = ""
        if p_drops_24h:
            d0 = p_drops_24h[0]
            d0_time = _fmt_ts_hm(d0.get("timestamp"))
            d0_bar = _fmt_val(d0.get("pressure"), "bar", 2)
            if len(p_drops_24h) == 1:
                drop_hint_str = f"1x Schalt-Drop auf {d0_bar} um {d0_time} Uhr"
            else:
                drop_hint_str = f"{len(p_drops_24h)}x Schalt-Drops (z. B. {d0_bar} um {d0_time} Uhr)"

        if p_drops_24h:
            p_24h_eval = f"Rohwert-Schwankung (inkl. {drop_hint_str})"
        else:
            p_24h_eval = "Rohwert-Bandbreite (24h)" if p_delta_24h is not None else "–"

        data_points_count += 1
        buf.write(f"| Anlagendruck-Schwankung (24h) | Min / Max / Delta (24h) | {p_24h_val} | {p_24h_eval} |\n")

        # Anlagendruck (bereinigt 24h)
        p_clean_min = historical_context.get("pressure_clean_24h_min")
        p_clean_max = historical_context.get("pressure_clean_24h_max")
        p_clean_delta = historical_context.get("pressure_clean_24h_delta")
        p_clean_min_ts = historical_context.get("pressure_clean_24h_min_ts")
        p_clean_min_temp = historical_context.get("pressure_clean_24h_min_temp")
        p_clean_max_ts = historical_context.get("pressure_clean_24h_max_ts")
        p_clean_max_temp = historical_context.get("pressure_clean_24h_max_temp")

        if p_clean_delta is not None and p_clean_min is not None and p_clean_max is not None:
            if p_clean_min_ts is not None and p_clean_max_ts is not None:
                p_clean_val = (
                    f"{p_clean_min:.2f} bar ({_fmt_ts_hm(p_clean_min_ts)} Uhr @ {_fmt_val(p_clean_min_temp, '°C')}) – "
                    f"{p_clean_max:.2f} bar ({_fmt_ts_hm(p_clean_max_ts)} Uhr @ {_fmt_val(p_clean_max_temp, '°C')}) • "
                    f"Δ {p_clean_delta:.2f} bar"
                )
            else:
                p_clean_val = f"{p_clean_min:.2f} – {p_clean_max:.2f} bar (Δ {p_clean_delta:.2f} bar)"

            if p_clean_delta <= 0.35:
                p_clean_eval = "Normalbereich (Δ ≤ 0.35 bar)"
            else:
                p_clean_eval = "Erhöhte Druckamplitude / MAG prüfen (Δ > 0.35 bar)"

            if drop_hint_str:
                p_clean_eval += f" • Hinweis: {drop_hint_str}"

            data_points_count += 1
            buf.write(f"| Anlagendruck (bereinigt 24h) | Bereinigt (3P-Median / Filter) | {p_clean_val} | {p_clean_eval} |\n")

        # Anlagendruck (letzte 8h) — bevorzugt 3P-Median-bereinigt mit Legacy-Fallback
        has_clean_8h = (
            historical_context.get("pressure_clean_8h_delta") is not None
            and historical_context.get("pressure_clean_8h_min") is not None
            and historical_context.get("pressure_clean_8h_max") is not None
        )
        if has_clean_8h:
            p_8h_min = historical_context.get("pressure_clean_8h_min")
            p_8h_max = historical_context.get("pressure_clean_8h_max")
            p_8h_delta = historical_context.get("pressure_clean_8h_delta")
            p_8h_min_ts = historical_context.get("pressure_clean_8h_min_ts")
            p_8h_min_temp = historical_context.get("pressure_clean_8h_min_temp")
            p_8h_max_ts = historical_context.get("pressure_clean_8h_max_ts")
            p_8h_max_temp = historical_context.get("pressure_clean_8h_max_temp")
        else:
            p_8h_min = historical_context.get("pressure_8h_min")
            p_8h_max = historical_context.get("pressure_8h_max")
            p_8h_delta = historical_context.get("pressure_8h_delta")
            p_8h_min_ts = historical_context.get("pressure_8h_min_ts")
            p_8h_min_temp = historical_context.get("pressure_8h_min_temp")
            p_8h_max_ts = historical_context.get("pressure_8h_max_ts")
            p_8h_max_temp = historical_context.get("pressure_8h_max_temp")

        if p_8h_delta is not None and p_8h_min is not None and p_8h_max is not None:
            if p_8h_min_ts is not None:
                max_str = (
                    f"{p_8h_max:.2f} bar ({_fmt_ts_hm(p_8h_max_ts)} Uhr @ {_fmt_val(p_8h_max_temp, '°C')})"
                    if p_8h_max_ts is not None
                    else f"{p_8h_max:.2f} bar"
                )
                p_8h_val = (
                    f"{p_8h_min:.2f} bar ({_fmt_ts_hm(p_8h_min_ts)} Uhr @ {_fmt_val(p_8h_min_temp, '°C')}) – "
                    f"{max_str} • Δ {p_8h_delta:.2f} bar"
                )
            else:
                p_8h_val = f"{p_8h_min:.2f} – {p_8h_max:.2f} bar (Δ {p_8h_delta:.2f} bar)"

            if has_clean_8h:
                p_8h_eval = (
                    f"Stabiler Betrieb • Δ {p_8h_delta:.2f} bar bereinigt"
                    if p_8h_delta <= 0.35
                    else f"Erhöhte Schwankung im 8h-Fenster (Δ {p_8h_delta:.2f} bar bereinigt)"
                )
            else:
                p_8h_eval = (
                    "Stabiler Ruhedruck (Normalbereich)"
                    if p_8h_delta <= 0.35
                    else "Erhöhte Schwankung im 8h-Fenster"
                )
            hint_8h = _format_filtered_drops_hint(historical_context.get("pressure_drops_8h"))
            if hint_8h:
                p_8h_eval += f" ({hint_8h})"
            data_points_count += 1
            buf.write(f"| Anlagendruck (letzte 8h) | Letzte 8 Stunden (Kurzzeitfenster) | {p_8h_val} | {p_8h_eval} |\n")

        has_clean_7d = (
            historical_context.get("pressure_clean_7d_delta") is not None
            and historical_context.get("pressure_clean_7d_min") is not None
            and historical_context.get("pressure_clean_7d_max") is not None
        )
        hint_7d = _format_filtered_drops_hint(historical_context.get("pressure_drops_7d"))
        if has_clean_7d:
            p_min_7d = historical_context.get("pressure_clean_7d_min")
            p_max_7d = historical_context.get("pressure_clean_7d_max")
            p_delta_7d = historical_context.get("pressure_clean_7d_delta")
            p_7d_val = f"{p_min_7d:.2f} – {p_max_7d:.2f} bar (Δ {p_delta_7d:.2f} bar bereinigt)"
            p_7d_eval = (
                "Stabiler Betrieb (7-Tage-Bandbreite • Δ ≤ 0.35 bar)"
                if p_delta_7d <= 0.35
                else "Erhöhte 7-Tage-Bandbreite (Δ > 0.35 bar)"
            )
            if hint_7d:
                p_7d_eval += f" ({hint_7d})"
        else:
            p_min_7d = historical_context.get("pressure_7d_min")
            p_max_7d = historical_context.get("pressure_7d_max")
            p_delta_7d = historical_context.get("pressure_7d_delta")
            p_7d_val = (
                f"{p_min_7d:.2f} – {p_max_7d:.2f} bar (Δ {p_delta_7d:.2f} bar)"
                if p_delta_7d is not None and p_min_7d is not None and p_max_7d is not None
                else "–"
            )
            p_7d_eval = "7-Tage-Bandbreite"
            if hint_7d:
                p_7d_eval += f" ({hint_7d})"
        data_points_count += 1
        buf.write(f"| Anlagendruck-Schwankung (7 Tage) | Min / Max / Delta (7 Tage) | {p_7d_val} | {p_7d_eval} |\n")

        grad_k = historical_context.get("grad_kessel_15m")
        grad_k_val = f"{grad_k:+.1f} K / 15 Min" if grad_k is not None else "–"
        if grad_k is None:
            grad_k_eval = "–"
        elif abs(grad_k) <= 0.5:
            grad_k_eval = "Thermisch stabil (eingeschwungen)"
        elif grad_k > 0:
            grad_k_eval = "Aufheizphase"
        else:
            grad_k_eval = "Abkühlphase"
        data_points_count += 1
        buf.write(f"| Temperatur-Gradient Kessel | Letzte 15 Minuten | {grad_k_val} | {grad_k_eval} |\n")

        grad_hk = historical_context.get("grad_hk1_15m")
        grad_hk_val = f"{grad_hk:+.1f} K / 15 Min" if grad_hk is not None else "–"
        if grad_hk is None:
            grad_hk_eval = "–"
        elif abs(grad_hk) <= 0.5:
            grad_hk_eval = "Thermisch stabil"
        elif grad_hk > 0:
            grad_hk_eval = "HK1 Vorlauf steigend"
        else:
            grad_hk_eval = "HK1 Vorlauf sinkend"
        data_points_count += 1
        buf.write(f"| Temperatur-Gradient HK1 Vorlauf | Letzte 15 Minuten | {grad_hk_val} | {grad_hk_eval} |\n")

        data_points_count += _write_section7_weather_rows(buf, telemetry, historical_context)
        data_points_count += _write_section7_ww_rows(buf, telemetry, historical_context)
        buf.write("\n")

    buf.write("---\n*Generiert durch Weishaupt WTC PWA Telemetrie Export Engine*\n")

    return buf.getvalue(), data_points_count
