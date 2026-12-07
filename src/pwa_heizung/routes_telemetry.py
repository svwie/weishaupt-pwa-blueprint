"""Read-only telemetry, history, energy, schedule, diagnostics, export, and on-demand poll routes."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from typing import Any

from aiohttp import web

from .alert_manager import build_system_status
from .auth import (
    ALERT_MANAGER_KEY,
    CAPI_KEY,
    COLLECTOR_KEY,
    CONFIG_KEY,
    DB_KEY,
    RATE_LIMITER_KEY,
    SCHEDULE_CACHE_KEY,
    is_lan_pin_allowed,
    resolve_actor_and_admin,
)
from .capi import decode_fault_block
from .catalog import (
    BETRIEBSART_AKTUELL_MAP,
    BETRIEBSART_VORGABE_MAP,
    BETRIEBSPHASE_BRENNER_MAP,
    BETRIEBSPHASE_WTC_MAP,
    CODE_TO_MODE_SLUG,
    PLANT_MASTER_DATA,
    STATUS_HK_MAP,
    STATUS_WW_MAP,
    SYSTEMBETRIEBSART_MAP,
    compute_curve_from_flow_setpoints,
)
from .exporter import generate_telemetry_markdown
from .pressure_guard import evaluate_water_pressure
from .schedule import derive_schedule

logger = logging.getLogger(__name__)

CONDENSING_DEW_POINT_C = 55.0
POLL_COOLDOWN_S = 10.0


def parse_finite_float(val: Any) -> float | None:
    """Parse a finite float while rejecting booleans, None, NaN, and Infinity."""
    if val is None or isinstance(val, bool):
        return None
    if not isinstance(val, (int, float, str)):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _generate_export_markdown(
    *,
    telemetry: dict[str, Any],
    raw_snapshot: dict[str, Any],
    latency_ms: int | None,
    fault_info: dict[str, Any],
    historical_context: dict[str, Any],
    recent_pressure_samples: list[dict[str, Any]] | None = None,
) -> tuple[str, int]:
    kwargs: dict[str, Any] = {
        "telemetry": telemetry,
        "raw_snapshot": raw_snapshot,
        "latency_ms": latency_ms,
        "fault_info": fault_info,
        "historical_context": historical_context,
    }
    if "recent_pressure_samples" in inspect.signature(generate_telemetry_markdown).parameters:
        kwargs["recent_pressure_samples"] = recent_pressure_samples
    return generate_telemetry_markdown(**kwargs)


def _load_recent_pressure_context(database: Any, ref_ts: int | None) -> list[dict[str, Any]] | None:
    if not ref_ts or ref_ts <= 0:
        return None
    get_recent_ctx = getattr(database, "get_recent_pressure_context", None)
    if callable(get_recent_ctx):
        return get_recent_ctx(ref_ts)
    return None


def compute_boiler_online(age_s: int, cfg: Any, capi: Any, active_col: Any) -> bool:
    return (
        0 <= age_s <= cfg.stale_threshold_s
        and getattr(capi, "consecutive_failures", 0) < 3
        and getattr(active_col, "gateway_state", "healthy") == "healthy"
    )


async def build_live_payload(request: web.Request) -> dict[str, Any]:
    """Assemble full live cockpit snapshot for `/api/live` and post-control responses."""
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    capi = request.app[CAPI_KEY]
    active_col = request.app[COLLECTOR_KEY]
    alert_manager = request.app[ALERT_MANAGER_KEY]

    actor, is_admin = resolve_actor_and_admin(request, config)
    now_ts = int(time.time())

    def _load_live_db() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str], list[dict[str, Any]] | None]:
        latest_row = database.get_latest_telemetry() or {}
        ref_ts = int(latest_row.get("timestamp") or now_ts)
        return (
            latest_row,
            database.get_baselines(),
            database.get_24h_cycling_stats(now_ts=now_ts),
            database.get_acknowledged_alerts(),
            _load_recent_pressure_context(database, ref_ts),
        )

    latest, baselines, cycling, ack_codes, recent_samples = await asyncio.to_thread(_load_live_db)
    ts = int(latest.get("timestamp") or 0)
    age_s = (now_ts - ts) if ts > 0 else -1

    vorlauf = latest.get("vorlauf_temp")
    ruecklauf = latest.get("ruecklauf_temp")
    spread_k = (
        round(float(vorlauf) - float(ruecklauf), 1)
        if vorlauf is not None and ruecklauf is not None
        else None
    )
    condensing_active = bool(ruecklauf is not None and float(ruecklauf) < CONDENSING_DEW_POINT_C)
    dew_point_margin_k = (
        round(CONDENSING_DEW_POINT_C - float(ruecklauf), 1)
        if ruecklauf is not None
        else None
    )

    raw_snap = getattr(active_col, "last_raw_snapshot", {})

    def raw_or_baseline(key: str, fallback: Any = None) -> Any:
        if latest.get(key) is not None:
            return latest[key]
        if key in raw_snap and raw_snap[key].get("decoded") is not None:
            return raw_snap[key]["decoded"]
        if key in baselines and baselines[key].get("last_decoded") is not None:
            return baselines[key]["last_decoded"]
        return fallback

    kessel_temp = (
        latest.get("wtc_kesseltemperatur")
        if latest.get("wtc_kesseltemperatur") is not None
        else latest.get("vorlauf_temp")
    )
    hk1_temp = latest.get("hk1_vorlauf_temp")
    brenner_phase_raw = int(latest.get("wtc_brennerphase") or 0)
    brenner_aktiv = brenner_phase_raw in (2, 3)

    mode_code = int(latest.get("betriebsmodus") or raw_or_baseline("hk1_betriebsart_vorgabe", 2))
    akt_mode_code = int(raw_or_baseline("hk1_betriebsart_aktuell", 6))
    hk1_status_code = int(raw_or_baseline("hk1_status", 81))
    ww_status_code = int(raw_or_baseline("ww_status", 1))
    ww_pumpe_code = int(raw_or_baseline("ww_pumpe", 0))
    ww_push_active = bool(latest.get("ww_push_aktiv"))
    brenner_phase_code = int(raw_or_baseline("wtc_brennerphase", 0))
    wtc_phase_code = int(raw_or_baseline("wtc_betriebsphase", 0))
    sys_mode_code = int(raw_or_baseline("sg_systembetriebsart", 3))

    dhw_charging_active = bool(
        ww_status_code == 3
        or ww_pumpe_code == 1
        or hk1_status_code == 51
        or (
            ww_push_active
            and kessel_temp is not None
            and hk1_temp is not None
            and float(kessel_temp) >= 58.0
            and (float(kessel_temp) - float(hk1_temp)) >= 12.0
        )
    )

    delta_weiche_k: float | None = None
    if kessel_temp is not None and hk1_temp is not None:
        delta_weiche_k = round(float(kessel_temp) - float(hk1_temp), 1)

    if dhw_charging_active:
        weiche_status = "dhw_bypass"
        weiche_label = "WW-Ladebetrieb (Weiche im Bypass)"
        condensing_context = "dhw_bypass"
    else:
        condensing_context = "heating" if brenner_aktiv else "idle"
        weiche_status = "idle"
        weiche_label = "Brenner aus (Ruhezustand)"
        if delta_weiche_k is not None:
            if brenner_aktiv:
                if 0.0 <= delta_weiche_k <= 2.0:
                    weiche_status = "optimal"
                    weiche_label = f"Gleichgewicht ({delta_weiche_k:+.1f} K)".replace(".", ",")
                elif delta_weiche_k > 2.0:
                    weiche_status = "warning"
                    weiche_label = f"Mischung ({delta_weiche_k:+.1f} K)".replace(".", ",")
                else:
                    weiche_status = "idle"
                    weiche_label = f"Ausgleich ({delta_weiche_k:+.1f} K)".replace(".", ",")
            else:
                weiche_status = "idle"
                weiche_label = f"Ruhezustand ({delta_weiche_k:+.1f} K)".replace(".", ",")

    raum_komfort = float(raw_or_baseline("hk1_raumsoll_komfort", 22.5))
    raum_normal = float(raw_or_baseline("hk1_raumsoll_normal", 21.0))
    raum_absenk = float(raw_or_baseline("hk1_raumsoll_absenk", 18.5))

    if mode_code == 6:
        effective_raumsoll = raum_komfort
        effective_status_label = "Komfort"
    elif mode_code == 7:
        effective_raumsoll = raum_normal
        effective_status_label = "Normal"
    elif mode_code == 8:
        effective_raumsoll = raum_absenk
        effective_status_label = "Absenken"
    else:
        effective_raumsoll = float(latest.get("hk1_raum_soll") or raum_normal)
        effective_status_label = STATUS_HK_MAP.get(hk1_status_code, "Normal")

    raw_pressure = latest.get("wasserdruck_bar")
    pressure_eval = evaluate_water_pressure(
        raw_pressure,
        hk1_status=latest.get("hk1_status") if latest.get("hk1_status") is not None else hk1_status_code,
        hk1_vorlauf_temp=latest.get("hk1_vorlauf_temp"),
        vorlauf_temp=kessel_temp,
        ww_status=latest.get("ww_status") if latest.get("ww_status") is not None else ww_status_code,
        ww_pumpe=latest.get("ww_pumpe") if latest.get("ww_pumpe") is not None else ww_pumpe_code,
        ww_push_aktiv=latest.get("ww_push_aktiv"),
        recent_samples=recent_samples,
        now_ts=ts or now_ts,
    )
    alert_stat = alert_manager.get_status(now_ts=now_ts)
    recent_auto = alert_stat.get("recent_auto_cleared") or []
    has_auto_p_crit_low = any(
        ev.get("code") == "P_CRIT_LOW" and (now_ts - int(ev.get("cleared_at") or 0)) <= 86400
        for ev in recent_auto
    )
    db_p_crit_count = int(cycling.get("p_crit_low_count_24h") or 0)
    p_crit_low_24h = bool(db_p_crit_count > 0 or has_auto_p_crit_low)
    pressure_eval["p_crit_low_24h"] = p_crit_low_24h
    pressure_eval["p_crit_low_count_24h"] = max(db_p_crit_count, 1 if has_auto_p_crit_low else 0)
    pressure_eval["p_crit_low_min_bar_24h"] = cycling.get("p_crit_low_min_bar_24h")
    water_pressure_status = pressure_eval["status"]

    raw_maint = raw_or_baseline("wtc_zeit_bis_wartung", latest.get("wtc_zeit_bis_wartung"))
    zeit_bis_wartung = float(raw_maint) if raw_maint is not None else None
    wartungsintervall = float(
        raw_or_baseline("wtc_wartungsintervall", latest.get("wtc_wartungsintervall", 3500.0)) or 3500.0
    )
    fault_info = getattr(active_col, "last_fault_info", {"severity": "ok", "raw_code": 0})
    if (fault_info.get("status_word", 0) == 0 or not fault_info.get("raw_hex")) and latest.get("sg_fehlerblock_hex"):
        fault_info = decode_fault_block(latest.get("sg_fehlerblock_hex") or "")
    is_maint_overdue = (zeit_bis_wartung is not None and zeit_bis_wartung <= 0.0) or (
        fault_info.get("message_type") in ("Info", "Warnung")
        and fault_info.get("raw_code") == 1
    )

    boiler_online = compute_boiler_online(age_s, config, capi, active_col)
    system_status = build_system_status(
        fault_info=fault_info,
        pressure_eval=pressure_eval,
        boiler_online=boiler_online,
        ack_codes=ack_codes,
        is_maint_overdue=is_maint_overdue,
        gateway_state=getattr(active_col, "gateway_state", "healthy"),
    )

    v_norm = float(raw_or_baseline("hk1_vorlaufsoll_normal", 60.0))
    st_norm, vs_norm = compute_curve_from_flow_setpoints(v_norm, raum_normal)

    v_komf = float(raw_or_baseline("hk1_vorlaufsoll_komfort", 70.0))
    st_komf, vs_komf = compute_curve_from_flow_setpoints(v_komf, raum_komfort)

    v_absenk = float(raw_or_baseline("hk1_vorlaufsoll_absenk", 45.0))
    st_absenk, vs_absenk = compute_curve_from_flow_setpoints(v_absenk, raum_absenk)

    return {
        "timestamp": ts,
        "age_s": age_s,
        "boiler_online": boiler_online,
        "auth": {
            "actor": actor,
            "is_admin": is_admin,
            "allow_pin": is_lan_pin_allowed(request, config),
        },
        "system_status": system_status,
        "gateway": {
            "state": getattr(active_col, "gateway_state", "healthy"),
            "since": getattr(active_col, "gateway_state_since", 0),
            "answered": getattr(active_col, "gateway_answered", 0),
            "expected": getattr(active_col, "gateway_expected", 0),
        },
        "alert_status": alert_stat,
        "acknowledged_alerts": ack_codes,
        "fault": fault_info,
        "pressure_guard": pressure_eval,
        "telemetry": latest,
        "kpis": {
            "spread_k": spread_k,
            "condensing_active": condensing_active,
            "condensing_context": condensing_context,
            "dew_point_margin_k": dew_point_margin_k,
            "dhw_charging_active": dhw_charging_active,
            "delta_weiche_k": delta_weiche_k,
            "weiche_status": weiche_status,
            "weiche_label": weiche_label,
            "water_pressure_status": water_pressure_status,
            "water_pressure_optimal_range": pressure_eval["optimal_range"],
            "p_crit_low_24h": p_crit_low_24h,
            "p_crit_low_count_24h": pressure_eval["p_crit_low_count_24h"],
            "pressure_guard": pressure_eval,
            "system_status": system_status,
            "maintenance_overdue": is_maint_overdue,
            "zeit_bis_wartung_h": zeit_bis_wartung,
            "wartungsintervall_h": wartungsintervall,
            "nominal_power_kw": config.nominal_power_kw,
            "min_power_kw": config.min_power_kw,
            "starts_24h": cycling["starts_24h"],
            "runtime_hours_24h": cycling["runtime_hours_24h"],
            "avg_modulation_pct": cycling["avg_modulation_pct"],
            "integral_total_kwh": cycling.get("integral_total_kwh"),
            "integral_hz_kwh": cycling.get("integral_hz_kwh"),
            "integral_ww_kwh": cycling.get("integral_ww_kwh"),
            "wem_delta_pct": cycling.get("wem_delta_pct", 0.0),
            "wem_divergence": bool(cycling.get("wem_divergence", False)),
            "condensing_50_pct": cycling.get("condensing_50_pct"),
            "condensing_55_pct": cycling.get("condensing_55_pct"),
            "avg_hz_ruecklauf_temp": cycling.get("avg_hz_ruecklauf_temp"),
        },
        "hk1": {
            "mode_code": mode_code,
            "mode_slug": CODE_TO_MODE_SLUG.get(mode_code, "auto"),
            "mode_label": BETRIEBSART_VORGABE_MAP.get(mode_code, "Automatik"),
            "active_mode_label": BETRIEBSART_AKTUELL_MAP.get(akt_mode_code, "Normal"),
            "status_label": effective_status_label,
            "sowi_umschaltung": int(raw_or_baseline("hk1_sowi_umschaltung", 0)),
            "raumsoll_aktuell": effective_raumsoll,
            "raumsoll_komfort": raum_komfort,
            "raumsoll_normal": raum_normal,
            "raumsoll_absenk": raum_absenk,
            "vorlaufsoll_aktuell": latest.get("hk1_vorlauf_soll"),
            "vorlaufist": latest.get("hk1_vorlauf_temp"),
            "vorlaufsoll_komfort": v_komf,
            "vorlaufsoll_normal": v_norm,
            "vorlaufsoll_absenk": v_absenk,
            "steilheit": latest.get("heizkurve_steilheit", st_norm),
            "verschiebung": latest.get("heizkurve_verschiebung", vs_norm),
            "steilheit_normal": st_norm,
            "verschiebung_normal": vs_norm,
            "steilheit_komfort": st_komf,
            "verschiebung_komfort": vs_komf,
            "steilheit_absenk": st_absenk,
            "verschiebung_absenk": vs_absenk,
        },
        "ww": {
            "status_code": ww_status_code,
            "status_label": STATUS_WW_MAP.get(ww_status_code, "Zeitprogramm – Normal"),
            "ist_temp": latest.get("warmwasser_temp"),
            "soll_aktuell": latest.get("warmwasser_soll"),
            "soll_normal": raw_or_baseline("ww_soll_normal", 55.0),
            "soll_absenk": raw_or_baseline("ww_soll_absenk", 40.0),
            "push_active": bool(latest.get("ww_push_aktiv")),
            "pump_active": bool(raw_or_baseline("ww_pumpe", 0)),
        },
        "wtc": {
            "brenner_phase_code": brenner_phase_code,
            "brenner_phase_label": BETRIEBSPHASE_BRENNER_MAP.get(brenner_phase_code, "Brenner aus"),
            "wtc_phase_code": wtc_phase_code,
            "wtc_phase_label": BETRIEBSPHASE_WTC_MAP.get(wtc_phase_code, "Normalbetrieb"),
            "system_mode_label": SYSTEMBETRIEBSART_MAP.get(sys_mode_code, "Automatik"),
            "zeit_bis_wartung_h": raw_or_baseline("wtc_zeit_bis_wartung", 0),
            "wartungsintervall_h": raw_or_baseline("wtc_wartungsintervall", 3500),
        },
    }


async def handle_health(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    capi = request.app[CAPI_KEY]
    active_col = request.app[COLLECTOR_KEY]

    def _load_health_db() -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]] | None]:
        health = database.check_health()
        latest_row = database.get_latest_telemetry()
        recent_pressure = (
            _load_recent_pressure_context(database, int(latest_row["timestamp"]))
            if latest_row and latest_row.get("timestamp")
            else None
        )
        return health, latest_row, recent_pressure

    db_health, latest, recent_samples = await asyncio.to_thread(_load_health_db)
    now_ts = int(time.time())

    if latest is None:
        return web.json_response(
            {
                "status": "degraded",
                "boiler_online": False,
                "last_poll_age_s": -1,
                "fault_code": 0,
                "water_pressure_bar": None,
                "db_ok": db_health["db_ok"],
                "detail": "Waiting for initial telemetry poll",
            },
            status=503,
        )

    age_s = max(0, now_ts - int(latest["timestamp"]))
    boiler_online = compute_boiler_online(age_s, config, capi, active_col)
    fault_code = int(latest.get("fehlercode") or 0)
    pressure = latest.get("wasserdruck_bar")
    p_val = parse_finite_float(pressure)
    if p_val is None:
        pressure_ok = True
    else:
        pressure_eval = evaluate_water_pressure(
            p_val,
            hk1_status=latest.get("hk1_status"),
            hk1_vorlauf_temp=latest.get("hk1_vorlauf_temp"),
            vorlauf_temp=latest.get("vorlauf_temp"),
            ww_status=latest.get("ww_status"),
            ww_pumpe=latest.get("ww_pumpe"),
            ww_push_aktiv=latest.get("ww_push_aktiv"),
            recent_samples=recent_samples,
            now_ts=int(latest.get("timestamp") or now_ts),
        )
        pressure_ok = (
            pressure_eval["status"] == "switching_impulse"
            or (
                pressure_eval["status"] not in ("critical_low", "critical_high")
                and (p_val >= 1.0 or pressure_eval["status"] == "low")
            )
        )
    db_ok = bool(db_health.get("db_ok"))

    if db_ok and boiler_online and fault_code == 0 and pressure_ok:
        status_str = "ok"
        http_code = 200
    elif not db_ok or fault_code > 0 or not pressure_ok:
        status_str = "error"
        http_code = 503
    else:
        status_str = "degraded"
        http_code = 503

    return web.json_response(
        {
            "status": status_str,
            "boiler_online": boiler_online,
            "last_poll_age_s": age_s,
            "fault_code": fault_code,
            "water_pressure_bar": pressure,
            "db_ok": db_ok,
            "gateway_state": getattr(active_col, "gateway_state", "healthy"),
        },
        status=http_code,
    )


async def handle_live(request: web.Request) -> web.Response:
    return web.json_response(await build_live_payload(request))


async def handle_history(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    range_key = request.query.get("range", "24h").strip().lower()
    try:
        data = await asyncio.to_thread(database.get_history, range_key=range_key)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(data)


async def handle_schedule(request: web.Request) -> web.Response:
    """Effective Zeitprogramm derived from telemetry (no bus access)."""
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    schedule_cache: dict[str, tuple[float, dict[str, Any]]] = request.app[SCHEDULE_CACHE_KEY]
    circuit = request.query.get("circuit", "hk1").strip().lower()
    if circuit not in ("hk1", "ww"):
        return web.json_response({"error": "circuit must be hk1 or ww"}, status=400)
    now = time.time()
    cached = schedule_cache.get(circuit)
    if cached and now - cached[0] < 300:
        return web.json_response(cached[1])
    now_ts = int(now)
    rows, latest = await asyncio.to_thread(
        lambda: (
            database.get_schedule_samples(circuit, now_ts - 28 * 86400),
            database.get_latest_telemetry() or {},
        )
    )
    data = await asyncio.to_thread(
        derive_schedule, circuit, rows, now_ts, config.schedule_tz
    )
    if circuit == "hk1":
        data["setpoints"] = {
            "komfort": latest.get("hk1_raumsoll_komfort"),
            "normal": latest.get("hk1_raumsoll_normal"),
            "absenk": latest.get("hk1_raumsoll_absenk"),
        }
    else:
        data["setpoints"] = {
            "normal": latest.get("ww_soll_normal"),
            "absenk": latest.get("ww_soll_absenk"),
        }
    schedule_cache[circuit] = (now, data)
    return web.json_response(data)


async def handle_energy(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    energy, cycling = await asyncio.to_thread(
        lambda: (database.get_energy_summary(), database.get_24h_cycling_stats())
    )
    energy["cycling"] = cycling
    return web.json_response(energy)


async def handle_efficiency(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    payload = await asyncio.to_thread(database.get_heating_efficiency)
    return web.json_response(payload)


async def handle_diagnostics(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    capi = request.app[CAPI_KEY]
    active_col = request.app[COLLECTOR_KEY]
    alert_manager = request.app[ALERT_MANAGER_KEY]

    actor, is_admin = resolve_actor_and_admin(request, config)

    def _load_diag_db() -> tuple[Any, ...]:
        latest_row = database.get_latest_telemetry() or {}
        ref_ts = int(latest_row.get("timestamp") or 0)
        return (
            database.check_health(),
            latest_row,
            database.get_baselines(),
            database.get_recent_audit_logs(limit=30),
            database.get_acknowledged_alerts(),
            database.get_active_push_subscriptions(),
            getattr(database, "get_system_events", lambda limit=20: [])(limit=20),
            _load_recent_pressure_context(database, ref_ts),
        )

    db_health, latest, baselines, audit_logs, ack_codes, active_push_subs, system_events, recent_samples = (
        await asyncio.to_thread(_load_diag_db)
    )

    fault = getattr(active_col, "last_fault_info", {"severity": "ok", "raw_code": 0})
    if (fault.get("status_word", 0) == 0 or not fault.get("raw_hex")) and latest.get("sg_fehlerblock_hex"):
        fault = decode_fault_block(latest.get("sg_fehlerblock_hex") or "")

    now_ts = int(time.time())
    ts = int(latest.get("timestamp") or 0)
    age_s = (now_ts - ts) if ts > 0 else 999999
    boiler_online = compute_boiler_online(age_s, config, capi, active_col)

    raw_pressure = latest.get("wasserdruck_bar")
    pressure_eval = evaluate_water_pressure(
        raw_pressure,
        hk1_status=latest.get("hk1_status"),
        hk1_vorlauf_temp=latest.get("hk1_vorlauf_temp"),
        vorlauf_temp=latest.get("vorlauf_temp"),
        ww_status=latest.get("ww_status"),
        ww_pumpe=latest.get("ww_pumpe"),
        ww_push_aktiv=latest.get("ww_push_aktiv"),
        recent_samples=recent_samples,
        now_ts=ts or now_ts,
    )
    raw_maint = latest.get("wtc_zeit_bis_wartung")
    zeit_bis_wartung = float(raw_maint) if raw_maint is not None else None
    is_maint_overdue = (zeit_bis_wartung is not None and zeit_bis_wartung <= 0.0) or (
        fault.get("message_type") in ("Info", "Warnung")
        and fault.get("raw_code") == 1
    )
    system_status = build_system_status(
        fault_info=fault,
        pressure_eval=pressure_eval,
        boiler_online=boiler_online,
        ack_codes=ack_codes,
        is_maint_overdue=is_maint_overdue,
        gateway_state=getattr(active_col, "gateway_state", "healthy"),
    )

    return web.json_response(
        {
            "auth": {
                "actor": actor,
                "is_admin": is_admin,
                "allow_pin": is_lan_pin_allowed(request, config),
            },
            "bus": {
                "boiler_host": config.boiler_host,
                "boiler_port": config.boiler_port,
                "last_latency_ms": getattr(capi, "last_latency_ms", 0),
                "last_poll_duration_ms": getattr(active_col, "last_poll_duration_ms", 0),
                "consecutive_failures": getattr(capi, "consecutive_failures", 0),
                "last_error": getattr(capi, "last_error", None),
            },
            "db": db_health,
            "fault": fault,
            "pressure_guard": pressure_eval,
            "system_status": system_status,
            "alert_status": alert_manager.get_status(),
            "push_subscriptions_count": len(active_push_subs),
            "acknowledged_alerts": ack_codes,
            "latest": latest,
            "baselines": baselines,
            "audit_logs": audit_logs,
            "system_events": system_events,
            "plant_info": PLANT_MASTER_DATA,
        }
    )


async def handle_get_events(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    events = await asyncio.to_thread(database.get_system_events, 20)
    return web.json_response({"system_events": events})


async def handle_post_event(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    actor, _is_admin = resolve_actor_and_admin(request, config)
    retry_after = limiter.check_control_rate_limit(f"events:{actor}")
    if retry_after is not None:
        return web.json_response(
            {
                "error": "Zu viele Ereignis-Einträge pro Minute. Bitte kurz warten.",
                "retry_after_s": retry_after,
            },
            status=429,
            headers={"Retry-After": str(retry_after)},
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Ungültiger JSON-Body"}, status=400)

    if not isinstance(body, dict):
        return web.json_response({"error": "JSON-Body muss ein Objekt sein"}, status=400)

    event_type = str(body.get("event_type") or "maintenance").strip().lower()
    if event_type not in ("maintenance", "refill", "inspection", "note"):
        return web.json_response({"error": "Ungültiger Event-Typ"}, status=400)

    raw_note = body.get("note")
    if not isinstance(raw_note, str) or not (1 <= len(raw_note.strip()) <= 280):
        return web.json_response(
            {"error": "Bitte eine Notiz (1–280 Zeichen) angeben."},
            status=400,
        )

    raw_water = body.get("water_meta")
    if raw_water is not None and (not isinstance(raw_water, str) or len(raw_water.strip()) > 80):
        return web.json_response(
            {"error": "Wasserhärte/Leitwert darf maximal 80 Zeichen lang sein."},
            status=400,
        )

    water_meta = (
        raw_water.strip()
        if isinstance(raw_water, str) and raw_water.strip()
        else None
    )
    try:
        created_event, events = await asyncio.to_thread(
            lambda: (
                database.record_system_event(
                    event_type=event_type,
                    note=raw_note.strip(),
                    water_meta=water_meta,
                    actor=actor,
                ),
                database.get_system_events(limit=20),
            )
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(
        {"status": "ok", "event": created_event, "system_events": events},
        status=201,
    )


async def handle_export(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    active_col = request.app[COLLECTOR_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    fmt = request.query.get("format", "csv").strip().lower()
    if fmt in ("markdown", "md"):
        fresh = request.query.get("fresh", "0").strip().lower() in ("1", "true", "yes")
        poll_failed = False
        if fresh:
            now_m = time.monotonic()
            elapsed = now_m - limiter.last_manual_poll_ts
            if limiter.last_manual_poll_ts > 0.0 and elapsed < POLL_COOLDOWN_S:
                retry_after = max(1, int(math.ceil(POLL_COOLDOWN_S - elapsed)))
                if request.query.get("fallback") != "cache":
                    return web.json_response(
                        {
                            "error": f"Manuelle Bus-Abfrage ist auf einmal alle {int(POLL_COOLDOWN_S)} s begrenzt.",
                            "retry_after_s": retry_after,
                        },
                        status=429,
                        headers={"Retry-After": str(retry_after)},
                    )
            else:
                limiter.last_manual_poll_ts = now_m
                try:
                    polled_row = await active_col.poll_once()
                    if not polled_row:
                        poll_failed = True
                except Exception as exc:
                    logger.warning("Fresh poll for markdown export failed: %s", exc)
                    poll_failed = True

        def _load_export_db() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]] | None]:
            latest = database.get_latest_telemetry() or {}
            ref_ts = latest.get("timestamp")
            return (
                latest,
                database.get_historical_context(ref_ts),
                _load_recent_pressure_context(database, ref_ts),
            )

        row, hist_ctx, recent_pressure_samples = await asyncio.to_thread(_load_export_db)
        md_export, data_points_count = _generate_export_markdown(
            telemetry=row,
            raw_snapshot=getattr(active_col, "last_raw_snapshot", {}),
            latency_ms=getattr(active_col, "last_poll_duration_ms", None),
            fault_info=getattr(active_col, "last_fault_info", {}),
            historical_context=hist_ctx,
            recent_pressure_samples=recent_pressure_samples,
        )
        want_json = request.query.get("json") == "1" or "application/json" in request.headers.get("Accept", "")
        if poll_failed:
            if want_json:
                return web.json_response(
                    {
                        "status": "degraded",
                        "error": "Live-Poll vom Kessel fehlgeschlagen oder unvollständig",
                        "gateway_state": getattr(active_col, "gateway_state", "healthy"),
                        "cached_markdown": md_export,
                        "cached_data_points_count": data_points_count,
                        "timestamp": row.get("timestamp"),
                    },
                    status=503,
                )
            return web.Response(
                text=md_export,
                status=503,
                content_type="text/markdown",
                charset="utf-8",
                headers={"Content-Disposition": 'inline; filename="wem_telemetry_export.md"'},
            )
        if want_json:
            return web.json_response(
                {
                    "status": "ok",
                    "markdown": md_export,
                    "data_points_count": data_points_count,
                    "timestamp": row.get("timestamp"),
                }
            )
        return web.Response(
            text=md_export,
            content_type="text/markdown",
            charset="utf-8",
            headers={"Content-Disposition": 'inline; filename="wem_telemetry_export.md"'},
        )
    if fmt == "json":
        payload = await asyncio.to_thread(database.export_telemetry_json, limit=2880)
        return web.Response(
            text=payload,
            content_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="wem_telemetry.json"'},
        )
    payload = await asyncio.to_thread(database.export_telemetry_csv, limit=10080)
    return web.Response(
        text=payload,
        content_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="wem_telemetry.csv"'},
    )


async def handle_poll_now(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    active_col = request.app[COLLECTOR_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    def _load_latest_export_bundle(ref_row: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]] | None]:
        target = ref_row if ref_row is not None else (database.get_latest_telemetry() or {})
        ref_ts = target.get("timestamp")
        return (
            target,
            database.get_historical_context(ref_ts),
            _load_recent_pressure_context(database, ref_ts),
        )

    now_m = time.monotonic()
    elapsed = now_m - limiter.last_manual_poll_ts
    if limiter.last_manual_poll_ts > 0.0 and elapsed < POLL_COOLDOWN_S:
        retry_after = max(1, int(math.ceil(POLL_COOLDOWN_S - elapsed)))
        latest_row, hist_ctx, recent_p = await asyncio.to_thread(_load_latest_export_bundle)
        cached_md, cached_count = _generate_export_markdown(
            telemetry=latest_row,
            raw_snapshot=getattr(active_col, "last_raw_snapshot", {}),
            latency_ms=getattr(active_col, "last_poll_duration_ms", None),
            fault_info=getattr(active_col, "last_fault_info", {}),
            historical_context=hist_ctx,
            recent_pressure_samples=recent_p,
        )
        return web.json_response(
            {
                "error": f"Manuelle Bus-Abfrage ist auf einmal alle {int(POLL_COOLDOWN_S)} s begrenzt.",
                "retry_after_s": retry_after,
                "cached_telemetry": latest_row,
                "cached_markdown": cached_md,
                "cached_data_points_count": cached_count,
            },
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    limiter.last_manual_poll_ts = now_m
    try:
        row = await active_col.poll_once()
        if not row:
            latest_row, hist_ctx, recent_p = await asyncio.to_thread(_load_latest_export_bundle)
            cached_md, cached_count = _generate_export_markdown(
                telemetry=latest_row,
                raw_snapshot=getattr(active_col, "last_raw_snapshot", {}),
                latency_ms=getattr(active_col, "last_poll_duration_ms", None),
                fault_info=getattr(active_col, "last_fault_info", {}),
                historical_context=hist_ctx,
                recent_pressure_samples=recent_p,
            )
            return web.json_response(
                {
                    "status": "degraded",
                    "error": "Live-Poll vom Kessel unvollständig oder Gateway blockiert",
                    "gateway_state": getattr(active_col, "gateway_state", "healthy"),
                    "cached_telemetry": latest_row,
                    "cached_markdown": cached_md,
                    "cached_data_points_count": cached_count,
                },
                status=503,
            )
        _, hist_ctx, recent_p = await asyncio.to_thread(_load_latest_export_bundle, row)
        md_export, data_points_count = _generate_export_markdown(
            telemetry=row,
            raw_snapshot=getattr(active_col, "last_raw_snapshot", {}),
            latency_ms=getattr(active_col, "last_poll_duration_ms", None),
            fault_info=getattr(active_col, "last_fault_info", {}),
            historical_context=hist_ctx,
            recent_pressure_samples=recent_p,
        )
        return web.json_response(
            {
                "status": "ok",
                "telemetry": row,
                "markdown": md_export,
                "data_points_count": data_points_count,
            }
        )
    except Exception as exc:
        logger.warning("On-demand boiler poll failed: %s", exc)
        return web.json_response(
            {"error": "Boiler CAPI poll failed; check diagnostics for details"},
            status=502,
        )
