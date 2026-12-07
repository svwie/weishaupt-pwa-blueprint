"""Hydraulic pressure monitoring and context guard for Weishaupt WTC heating system."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import statistics
import time
from typing import Any

# Calibrated operating ranges for 4 building levels (Keller -> EG -> OG -> DG, ~10m static head)
PRESSURE_OPTIMAL_MIN = 1.50
PRESSURE_OPTIMAL_MAX = 1.85
PRESSURE_DHW_OPTIMAL_MIN = 1.30
PRESSURE_TOLERANCE_LOW_MIN = 1.50
PRESSURE_TOLERANCE_HIGH_MAX = 2.10
PRESSURE_CRITICAL_LOW_THRESHOLD = 1.20
PRESSURE_SWITCHING_IMPULSE_MIN = 0.85
PRESSURE_CRITICAL_HIGH_THRESHOLD = 2.35
DHW_COOLDOWN_SECONDS = 300

_DEBOUNCE_GAP_SECONDS = 180
_SWITCHING_IMPULSE_MAX_SAMPLES = 2
_SWITCHING_IMPULSE_MAX_SPAN_S = 120
_DHW_BOILER_TEMP_THRESHOLD_C = 55.0


def _to_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def is_dhw_context(
    hk1_status: int | None = None,
    ww_status: int | None = None,
    ww_pumpe: int | None = None,
    ww_push_aktiv: int | bool | None = None,
    vorlauf_temp: float | None = None,
    hk1_vorlauf_temp: float | None = None,
) -> bool:
    """Return True when DHW (Warmwasser) charging or bypass is actively running."""
    if _to_int(ww_status) == 3:
        return True
    if ww_pumpe is True or _to_int(ww_pumpe) == 1:
        return True
    if _to_int(hk1_status) == 51:
        return True

    push_active = ww_push_aktiv is True or _to_int(ww_push_aktiv) == 1
    if push_active:
        vl = _to_finite_float(vorlauf_temp)
        hk1_vl = _to_finite_float(hk1_vorlauf_temp)
        if vl is not None and hk1_vl is not None and vl >= 58.0 and (vl - hk1_vl) >= 12.0:
            return True

    return False


def _resolve_ref_ts(
    now_ts: int | None,
    recent_samples: Sequence[Mapping[str, Any]] | None,
) -> int:
    parsed_now = _to_int(now_ts)
    if parsed_now is not None:
        return parsed_now
    if recent_samples:
        max_ts = 0
        for sample in recent_samples:
            s_ts = _to_int(sample.get("timestamp"))
            if s_ts is not None and s_ts > max_ts:
                max_ts = s_ts
        if max_ts > 0:
            return max_ts
    return int(time.time())


def _has_dhw_cooldown(
    recent_samples: Sequence[Mapping[str, Any]] | None,
    ref_ts: int,
) -> bool:
    if not recent_samples:
        return False
    for sample in recent_samples:
        s_ts = _to_int(sample.get("timestamp"))
        if s_ts is None:
            continue
        age_s = ref_ts - s_ts
        if 0 <= age_s <= DHW_COOLDOWN_SECONDS and is_dhw_context(
            hk1_status=sample.get("hk1_status"),
            ww_status=sample.get("ww_status"),
            ww_pumpe=sample.get("ww_pumpe"),
            ww_push_aktiv=sample.get("ww_push_aktiv"),
            vorlauf_temp=sample.get("vorlauf_temp"),
            hk1_vorlauf_temp=sample.get("hk1_vorlauf_temp"),
        ):
            return True
    return False


def _build_contiguous_series(
    recent_samples: Sequence[Mapping[str, Any]],
    ref_ts: int,
    current_p: float,
) -> list[tuple[int, float]]:
    """Normalize recent valid pressure samples up to ref_ts without double-counting ref_ts."""
    by_ts: dict[int, float] = {}
    for sample in recent_samples:
        s_ts = _to_int(sample.get("timestamp"))
        if s_ts is None or s_ts <= 0 or s_ts > ref_ts:
            continue
        s_p = _to_finite_float(sample.get("wasserdruck_bar"))
        if s_p is None or s_p <= 0.1:
            continue
        by_ts[s_ts] = round(s_p, 2)

    if current_p > 0.1:
        by_ts[ref_ts] = current_p

    ordered = sorted(by_ts.items(), key=lambda item: item[0])
    if not ordered:
        return []

    contiguous: list[tuple[int, float]] = [ordered[-1]]
    for idx in range(len(ordered) - 2, -1, -1):
        prev_ts, prev_p = ordered[idx]
        next_ts, _ = contiguous[-1]
        if next_ts - prev_ts <= _DEBOUNCE_GAP_SECONDS:
            contiguous.append((prev_ts, prev_p))
        else:
            break
    contiguous.reverse()
    return contiguous


def evaluate_water_pressure(
    pressure_bar: float | None,
    hk1_status: int | None = None,
    hk1_vorlauf_temp: float | None = None,
    *,
    vorlauf_temp: float | None = None,
    ww_status: int | None = None,
    ww_pumpe: int | None = None,
    ww_push_aktiv: int | bool | None = None,
    recent_samples: Sequence[Mapping[str, Any]] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Evaluate system water pressure with mode-aware thresholds and transient debouncing.

    Modus A (Regular heating / idle):
    - Optimal (ok): 1.50 .. 1.85 bar
    - Toleranz (ok): 1.86 .. 2.10 bar
    - Nachfüllbereich (warning): 1.20 .. 1.49 bar (or 1-2 transient samples 0.85 .. 1.19 bar)
    - Erhöht (warning): 2.11 .. 2.35 bar
    - Kritisch (error): < 0.85 bar, >= 3 consecutive samples < 1.20 bar (or stateless < 1.20 bar), or > 2.35 bar

    Modus B (DHW charging or 5-min switching cooldown / boiler temp >= 55 C):
    - Optimal (WW-Betrieb) (ok): 1.30 .. 1.85 bar
    - 3-Wege-Ventil Schalt-Impuls (ok): 0.85 .. 1.29 bar for <= 2 consecutive samples (<= 120 s)
    - Sustained >= 3 samples (> 120 s): 1.20 .. 1.29 bar -> low, < 1.20 bar -> critical_low
    """
    hk1_st = _to_int(hk1_status)
    hk1_vl = _to_finite_float(hk1_vorlauf_temp)
    vl_boiler = _to_finite_float(vorlauf_temp)

    heating_active = bool(
        (hk1_st is not None and hk1_st in (80, 81))
        or (hk1_vl is not None and hk1_vl > 30.0)
    )

    ref_ts = _resolve_ref_ts(now_ts, recent_samples)
    current_dhw_active = is_dhw_context(
        hk1_status=hk1_st,
        ww_status=ww_status,
        ww_pumpe=ww_pumpe,
        ww_push_aktiv=ww_push_aktiv,
        vorlauf_temp=vl_boiler,
        hk1_vorlauf_temp=hk1_vl,
    )
    ww_cooldown_active = _has_dhw_cooldown(recent_samples, ref_ts)
    ww_mode_active = bool(
        current_dhw_active
        or (vl_boiler is not None and vl_boiler >= _DHW_BOILER_TEMP_THRESHOLD_C)
        or ww_cooldown_active
    )

    if current_dhw_active:
        context_label = "WW-Ladebetrieb aktiv"
    elif ww_mode_active:
        context_label = "WW-Umschalt-Cooldown"
    elif heating_active:
        context_label = "Heizbetrieb aktiv"
    else:
        context_label = "Ruhezustand"

    optimal_range = "1.30–1.85 bar (WW)" if ww_mode_active else "1.50–1.85 bar"

    raw_pressure = _to_finite_float(pressure_bar)
    if raw_pressure is None:
        return {
            "pressure_bar": None,
            "status": "unknown",
            "severity": "ok",
            "label": "Unbekannt",
            "title": "Anlagendruck unbekannt",
            "hint": "Kein Druckmesswert verfügbar",
            "heating_active": heating_active,
            "ww_mode_active": ww_mode_active,
            "ww_cooldown_active": ww_cooldown_active,
            "context_label": context_label,
            "optimal_range": optimal_range,
            "source_module": "Hydraulik / WTC Anlagendruck",
        }

    p = round(raw_pressure, 2)

    if p > PRESSURE_CRITICAL_HIGH_THRESHOLD:
        status = "critical_high"
        severity = "error"
        label = "Kritisch"
        title = "Überdruck kritisch"
        hint = "Überdruck kritisch – Sicherheitsventil / MAG prüfen!"
    elif p > PRESSURE_TOLERANCE_HIGH_MAX:
        status = "elevated"
        severity = "warning"
        label = "Erhöht"
        title = "Anlagendruck erhöht"
        hint = "Anlagendruck erhöht – Ausdehnung prüfen"
    elif p > PRESSURE_OPTIMAL_MAX:
        status = "tolerance"
        severity = "ok"
        label = "Toleranz (OK)"
        title = "Anlagendruck im Toleranzbereich (erhöht)"
        hint = f"Toleranzbereich ({p:.2f} bar – Optimal: {optimal_range})"
    elif p < PRESSURE_SWITCHING_IMPULSE_MIN:
        status = "critical_low"
        severity = "error"
        label = "Kritisch"
        title = "Anlagendruck kritisch niedrig"
        hint = (
            "Anlagendruck kritisch niedrig (< 0,85 bar) – Gefahr von Luftziehen am "
            "Automatikentlüfter im DG!"
        )
    elif ww_mode_active:
        if p >= PRESSURE_DHW_OPTIMAL_MIN:
            status = "optimal"
            severity = "ok"
            label = "Optimal (WW-Betrieb)"
            title = "Anlagendruck optimal (WW-Betrieb)"
            hint = f"Optimaler Betriebsdruck im WW-Betrieb ({p:.2f} bar – Sollbereich: 1.30–1.85 bar)"
        else:
            # 0.85 <= p < 1.30 in Modus B
            if recent_samples is None:
                impulse_tail = [(ref_ts, p)]
            else:
                contiguous = _build_contiguous_series(recent_samples, ref_ts, p)
                impulse_tail = []
                for s_ts, s_p in reversed(contiguous):
                    if PRESSURE_SWITCHING_IMPULSE_MIN <= s_p < PRESSURE_DHW_OPTIMAL_MIN:
                        impulse_tail.append((s_ts, s_p))
                    else:
                        break
                impulse_tail.reverse()
                if not impulse_tail:
                    impulse_tail = [(ref_ts, p)]

            impulse_count = len(impulse_tail)
            impulse_span_s = ref_ts - impulse_tail[0][0]
            if (
                impulse_count <= _SWITCHING_IMPULSE_MAX_SAMPLES
                and impulse_span_s <= _SWITCHING_IMPULSE_MAX_SPAN_S
            ):
                status = "switching_impulse"
                severity = "ok"
                label = "3-Wege-Ventil Schalt-Impuls"
                title = "3-Wege-Ventil Schalt-Impuls (WW-Umschaltung)"
                hint = (
                    f"Normaler Umschalt-Saugimpuls bei WW-Betrieb ({p:.2f} bar, "
                    f"{impulse_count} Messung{'en' if impulse_count > 1 else ''}) – "
                    "Ziel im WW-Betrieb: 1.30–1.85 bar"
                )
            elif p >= PRESSURE_CRITICAL_LOW_THRESHOLD:
                status = "low"
                severity = "warning"
                label = "Nachfüllbereich"
                title = "Anlagendruck im Nachfüllbereich"
                hint = (
                    f"Anhaltend niedriger Druck im WW-Betrieb ({p:.2f} bar – "
                    "Ziel WW: 1.30–1.85 bar, demnächst nachfüllen)"
                )
            else:
                status = "critical_low"
                severity = "error"
                label = "Kritisch"
                title = "Anlagendruck kritisch niedrig"
                hint = (
                    "Anlagendruck kritisch niedrig (< 1,20 bar) – Gefahr von Luftziehen am "
                    "Automatikentlüfter im DG!"
                )
    else:
        # Modus A: regular heating / idle
        if p >= PRESSURE_OPTIMAL_MIN:
            status = "optimal"
            severity = "ok"
            label = "Optimal"
            title = "Anlagendruck optimal"
            hint = f"Optimaler Betriebsdruck ({p:.2f} bar für 4 Ebenen / 10m Wassersäule)"
        elif p >= PRESSURE_CRITICAL_LOW_THRESHOLD:
            status = "low"
            severity = "warning"
            label = "Nachfüllbereich"
            title = "Anlagendruck im Nachfüllbereich"
            if p < 1.25:
                hint = (
                    f"Stark erniedrigter Druck nahe 1,20 bar ({p:.2f} bar – "
                    "Ziel: 1.50–1.85 bar, zeitnah nachfüllen)"
                )
            else:
                hint = (
                    f"Nachfüllbereich ({p:.2f} bar – Ziel: 1.50–1.85 bar, demnächst nachfüllen)"
                )
        else:
            # 0.85 <= p < 1.20 in Modus A
            if recent_samples is None:
                confirmed_crit = True
                consec_count = 1
            else:
                contiguous = _build_contiguous_series(recent_samples, ref_ts, p)
                consec_count = 0
                for _, s_p in reversed(contiguous):
                    if s_p < PRESSURE_CRITICAL_LOW_THRESHOLD:
                        consec_count += 1
                    else:
                        break
                last3_median = (
                    statistics.median(s_p for _, s_p in contiguous[-3:])
                    if len(contiguous) >= 3
                    else None
                )
                confirmed_crit = (
                    consec_count >= 3
                    and last3_median is not None
                    and last3_median < PRESSURE_CRITICAL_LOW_THRESHOLD
                )

            if confirmed_crit:
                status = "critical_low"
                severity = "error"
                label = "Kritisch"
                title = "Anlagendruck kritisch niedrig"
                hint = (
                    "Anlagendruck kritisch niedrig (< 1,20 bar) – Gefahr von Luftziehen am "
                    "Automatikentlüfter im DG!"
                )
            else:
                status = "low"
                severity = "warning"
                label = "Nachfüllbereich (Prüfung)"
                title = "Anlagendruck niedrig (Prüfung)"
                hint = (
                    f"Kurzzeitiger Druckabfall auf {p:.2f} bar ({consec_count}/3 Messungen < 1,20 bar – "
                    "Ziel: 1.50–1.85 bar, Verlauf wird geprüft)"
                )

    return {
        "pressure_bar": p,
        "status": status,
        "severity": severity,
        "label": label,
        "title": title,
        "hint": hint,
        "heating_active": heating_active,
        "ww_mode_active": ww_mode_active,
        "ww_cooldown_active": ww_cooldown_active,
        "context_label": context_label,
        "optimal_range": optimal_range,
        "source_module": "Hydraulik / WTC Anlagendruck",
    }

