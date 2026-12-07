"""Authenticated heating control, LAN Admin PIN verification, and parameter rollback routes."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

from aiohttp import web

from . import auth
from .auth import (
    CAPI_KEY,
    COLLECTOR_KEY,
    CONFIG_KEY,
    DB_KEY,
    RATE_LIMITER_KEY,
    is_lan_pin_allowed,
    resolve_actor_and_admin,
)
from .capi import CapiError, CapiReadbackMismatchError
from .catalog import (
    BETRIEBSART_AKTUELL_MAP,
    BETRIEBSART_VORGABE_MAP,
    CapiParameter,
    MODE_NAME_TO_CODE,
    VORGABE_TO_AKTUELL,
    compute_curve_from_flow_setpoints,
    compute_flow_setpoint_from_curve,
    get_param,
)
from .routes_telemetry import build_live_payload, parse_finite_float

logger = logging.getLogger(__name__)


async def handle_admin_verify(request: web.Request) -> web.Response:
    """Dedicated LAN-only endpoint to verify the 4-digit Admin PIN with brute-force lockout."""
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    if not is_lan_pin_allowed(request, config):
        return web.json_response(
            {"error": "Admin-PIN ist nur im lokalen Heimnetzwerk verfügbar"},
            status=403,
        )
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    candidate_pin = (
        str(body.get("pin", "")).strip()
        if isinstance(body, dict)
        else ""
    ) or request.headers.get("X-Admin-Pin", "").strip()

    pin_ok, retry_after = limiter.check_and_verify_lan_pin(
        request, config, database, candidate_pin
    )
    if retry_after is not None:
        return web.json_response(
            {
                "error": f"Zu viele Fehlversuche. Bitte {retry_after} s warten.",
                "retry_after_s": retry_after,
            },
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    if not pin_ok:
        return web.json_response(
            {"error": "Ungültige 4-stellige Admin-PIN"},
            status=403,
        )
    return web.json_response({"status": "ok", "is_admin": True, "actor": "admin-pin"})


def _prepare_dhw_push(value: Any) -> tuple[CapiParameter, float, dict[str, Any], web.Response | None]:
    param = get_param("ww_push")
    target_val = 1.0 if value in (True, 1, "1", "true") else 0.0
    return param, target_val, {}, None


def _prepare_mode(value: Any) -> tuple[CapiParameter | None, float, dict[str, Any], web.Response | None]:
    mode_key = str(value).strip().lower()
    if mode_key in MODE_NAME_TO_CODE:
        code = float(MODE_NAME_TO_CODE[mode_key])
    elif (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and int(value) in BETRIEBSART_VORGABE_MAP
    ):
        code = float(int(value))
    else:
        return (
            None,
            0.0,
            {},
            web.json_response({"error": f"Invalid operating mode: {value!r}"}, status=400),
        )
    return get_param("hk1_betriebsart_vorgabe"), code, {}, None


def _prepare_room_temp(
    value: Any,
    preset: str,
) -> tuple[CapiParameter | None, float, dict[str, Any], web.Response | None]:
    temp = parse_finite_float(value)
    if temp is None:
        return (
            None,
            0.0,
            {},
            web.json_response({"error": "room_temp value must be a finite number"}, status=400),
        )
    if temp < 16.0 or temp > 25.0:
        return (
            None,
            0.0,
            {},
            web.json_response(
                {"error": "room_temp out of physical bounds [16.0, 25.0] °C"},
                status=400,
            ),
        )
    if abs(round(temp * 2.0) - (temp * 2.0)) > 1e-6:
        return (
            None,
            0.0,
            {},
            web.json_response(
                {"error": "room_temp must be in 0.5 °C increments"},
                status=400,
            ),
        )
    param_map = {
        "komfort": "hk1_raumsoll_komfort",
        "comfort": "hk1_raumsoll_komfort",
        "normal": "hk1_raumsoll_normal",
        "absenk": "hk1_raumsoll_absenk",
        "eco": "hk1_raumsoll_absenk",
    }
    return get_param(param_map.get(preset, "hk1_raumsoll_normal")), temp, {}, None


def _prepare_heating_curve(
    value: Any,
    preset: str,
    baselines: dict[str, dict[str, Any]],
) -> tuple[CapiParameter | None, float, dict[str, Any], web.Response | None]:
    if not isinstance(value, dict):
        return (
            None,
            0.0,
            {},
            web.json_response(
                {
                    "error": "heating_curve requires an object {steilheit, verschiebung} or {vorlauf_soll}"
                },
                status=400,
            ),
        )
    curve_preset = str(
        value.get("preset") or value.get("mode") or preset or "normal"
    ).strip().lower()

    if curve_preset in ("komfort", "comfort"):
        preset_name = "komfort"
        param_key = "hk1_vorlaufsoll_komfort"
        param_raum_key = "hk1_raumsoll_komfort"
        default_raum = 22.5
        label = "Komfort"
    elif curve_preset in ("absenk", "eco"):
        preset_name = "absenk"
        param_key = "hk1_vorlaufsoll_absenk"
        param_raum_key = "hk1_raumsoll_absenk"
        default_raum = 18.5
        label = "Absenk"
    else:
        preset_name = "normal"
        param_key = "hk1_vorlaufsoll_normal"
        param_raum_key = "hk1_raumsoll_normal"
        default_raum = 21.0
        label = "Normal"

    param = get_param(param_key)

    direct_flow = None
    for flow_key in ("vorlauf_soll", "vorlauf_normal", "flow_temp"):
        if value.get(flow_key) is not None:
            direct_flow = value.get(flow_key)
            break

    if direct_flow is not None:
        parsed_flow = parse_finite_float(direct_flow)
        if parsed_flow is None:
            return (
                None,
                0.0,
                {},
                web.json_response({"error": f"vorlauf_{preset_name} must be a finite number"}, status=400),
            )
        target_flow = parsed_flow
        if target_flow < 25.0 or target_flow > 75.0:
            return (
                None,
                0.0,
                {},
                web.json_response(
                    {"error": f"vorlauf_{preset_name} out of bounds [25.0, 75.0] °C"},
                    status=400,
                ),
            )
    else:
        steilheit = parse_finite_float(value.get("steilheit", 1.10))
        verschiebung = parse_finite_float(value.get("verschiebung", 0.0))
        if steilheit is None or verschiebung is None:
            return (
                None,
                0.0,
                {},
                web.json_response(
                    {"error": "steilheit and verschiebung must be finite numbers"},
                    status=400,
                ),
            )
        if steilheit < 0.2 or steilheit > 3.5:
            return (
                None,
                0.0,
                {},
                web.json_response({"error": "steilheit out of bounds [0.2, 3.5]"}, status=400),
            )
        if verschiebung < -10.0 or verschiebung > 10.0:
            return (
                None,
                0.0,
                {},
                web.json_response(
                    {"error": "verschiebung out of bounds [-10.0, +10.0] K"},
                    status=400,
                ),
            )
        raum_val = float(baselines.get(param_raum_key, {}).get("last_decoded") or default_raum)
        target_flow = compute_flow_setpoint_from_curve(
            steilheit=steilheit,
            verschiebung=verschiebung,
            raum_normal=raum_val,
        )

    curve_ctx = {
        "preset_name": preset_name,
        "param_raum_key": param_raum_key,
        "default_raum": default_raum,
        "label": label,
    }
    return param, target_flow, curve_ctx, None


async def _sync_control_group_reads(
    action: str,
    param: CapiParameter,
    res: Any,
    capi: Any,
    collector: Any,
) -> dict[str, Any]:
    group_map: dict[str, list[str]] = {
        "mode": [
            "hk1_betriebsart_vorgabe",
            "hk1_betriebsart_aktuell",
            "hk1_status",
            "hk1_raumsoll_aktuell",
            "hk1_vorlaufsoll_aktuell",
            "hk1_raumsoll_komfort",
            "hk1_raumsoll_normal",
            "hk1_raumsoll_absenk",
        ],
        "room_temp": [
            param.key,
            "hk1_raumsoll_aktuell",
            "hk1_vorlaufsoll_aktuell",
            "hk1_status",
        ],
        "dhw_push": [
            "ww_push",
            "ww_status",
            "ww_soll_aktuell",
            "ww_isttemperatur",
            "ww_pumpe",
        ],
        "heating_curve": [
            param.key,
            "hk1_vorlaufsoll_komfort",
            "hk1_raumsoll_komfort",
            "hk1_vorlaufsoll_normal",
            "hk1_raumsoll_normal",
            "hk1_vorlaufsoll_absenk",
            "hk1_raumsoll_absenk",
            "hk1_vorlaufsoll_aktuell",
            "wtc_vorlaufsoll",
        ],
    }
    group_frames: dict[str, Any] = {}
    if hasattr(capi, "read_parameters"):
        try:
            group_params = [get_param(k) for k in group_map.get(action, [param.key])]
            group_frames = await capi.read_parameters(group_params)
            for gk, gf in group_frames.items():
                collector.last_raw_snapshot[gk] = {
                    "decoded": gf.decoded,
                    "raw_hex": gf.raw_hex,
                    "cm": gf.cm,
                    "vs": gf.vs,
                }
        except Exception as read_exc:
            logger.debug("Post-write functional group read skipped: %s", read_exc)

    collector.last_raw_snapshot[param.key] = {
        "decoded": res.verified_decoded,
        "raw_hex": res.verified_raw_hex,
        "cm": 2,
        "vs": param.vs,
    }
    return group_frames


def _build_control_telemetry_updates(
    action: str,
    param: CapiParameter,
    res: Any,
    group_frames: dict[str, Any],
    latest_before: dict[str, Any],
    curve_ctx: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    def gval(k: str) -> float | None:
        f = group_frames.get(k)
        return f.decoded if f is not None and f.decoded is not None else None

    telem_updates: dict[str, Any] = {param.key: res.verified_decoded}
    for gk, gf in group_frames.items():
        if gf is not None and getattr(gf, "decoded", None) is not None:
            telem_updates[gk] = gf.decoded

    if action == "mode":
        mode_int = int(res.verified_decoded)
        telem_updates["betriebsmodus"] = mode_int
        telem_updates["hk1_betriebsart_vorgabe"] = mode_int
        akt_val = gval("hk1_betriebsart_aktuell")
        if akt_val is not None and int(akt_val) in BETRIEBSART_AKTUELL_MAP:
            telem_updates["hk1_betriebsart_aktuell"] = int(akt_val)
        elif mode_int in VORGABE_TO_AKTUELL:
            telem_updates["hk1_betriebsart_aktuell"] = VORGABE_TO_AKTUELL[mode_int]
        if gval("hk1_status") is not None:
            telem_updates["hk1_status"] = int(gval("hk1_status") or 81)
        if gval("hk1_vorlaufsoll_aktuell") is not None:
            telem_updates["hk1_vorlauf_soll"] = gval("hk1_vorlaufsoll_aktuell")
        if mode_int == 6:
            telem_updates["hk1_raum_soll"] = float(
                gval("hk1_raumsoll_komfort")
                or latest_before.get("hk1_raumsoll_komfort")
                or 22.5
            )
        elif mode_int == 7:
            telem_updates["hk1_raum_soll"] = float(
                gval("hk1_raumsoll_normal")
                or latest_before.get("hk1_raumsoll_normal")
                or 21.0
            )
        elif mode_int == 8:
            telem_updates["hk1_raum_soll"] = float(
                gval("hk1_raumsoll_absenk")
                or latest_before.get("hk1_raumsoll_absenk")
                or 18.5
            )
        elif gval("hk1_raumsoll_aktuell") is not None:
            telem_updates["hk1_raum_soll"] = gval("hk1_raumsoll_aktuell")
        mode_name = BETRIEBSART_VORGABE_MAP.get(mode_int, "Automatik")
        return telem_updates, f"Heizkreis 1 auf „{mode_name}“ umgestellt"

    if action == "room_temp":
        telem_updates[param.key] = res.verified_decoded
        akt_raum_soll = gval("hk1_raumsoll_aktuell")
        telem_updates["hk1_raum_soll"] = (
            akt_raum_soll if akt_raum_soll is not None else res.verified_decoded
        )
        if gval("hk1_vorlaufsoll_aktuell") is not None:
            telem_updates["hk1_vorlauf_soll"] = gval("hk1_vorlaufsoll_aktuell")
        v_norm = float(latest_before.get("hk1_vorlaufsoll_normal") or 60.0)
        r_norm = (
            res.verified_decoded
            if param.key == "hk1_raumsoll_normal"
            else float(latest_before.get("hk1_raumsoll_normal") or 21.0)
        )
        st_new, vs_new = compute_curve_from_flow_setpoints(v_norm, r_norm)
        telem_updates["heizkurve_steilheit"] = st_new
        telem_updates["heizkurve_verschiebung"] = vs_new
        preset_label = (
            "Komfort"
            if "komfort" in param.key
            else ("Absenk" if "absenk" in param.key else "Normal")
        )
        val_str = f"{res.verified_decoded:.1f}".replace(".", ",")
        return telem_updates, f"Raum-Solltemperatur ({preset_label}) auf {val_str} °C eingestellt"

    if action == "dhw_push":
        push_int = int(res.verified_decoded)
        telem_updates["ww_push_aktiv"] = push_int
        if push_int == 1:
            telem_updates["ww_status"] = int(gval("ww_status") or 3)
        elif gval("ww_status") is not None:
            telem_updates["ww_status"] = int(gval("ww_status") or 1)
        if gval("ww_soll_aktuell") is not None:
            telem_updates["warmwasser_soll"] = gval("ww_soll_aktuell")
        if gval("ww_isttemperatur") is not None:
            telem_updates["warmwasser_temp"] = gval("ww_isttemperatur")
        msg = (
            "Warmwasser-Einmalladung wurde gestartet"
            if push_int == 1
            else "Warmwasser-Einmalladung beendet"
        )
        return telem_updates, msg

    # heating_curve
    param_raum_key = curve_ctx["param_raum_key"]
    default_raum = curve_ctx["default_raum"]
    preset_name = curve_ctx["preset_name"]
    label = curve_ctx["label"]

    telem_updates[param.key] = res.verified_decoded
    if gval("hk1_vorlaufsoll_aktuell") is not None:
        telem_updates["hk1_vorlauf_soll"] = gval("hk1_vorlaufsoll_aktuell")
    r_val = float(gval(param_raum_key) or latest_before.get(param_raum_key) or default_raum)
    st_new, vs_new = compute_curve_from_flow_setpoints(res.verified_decoded, r_val)
    if preset_name == "normal":
        telem_updates["heizkurve_steilheit"] = st_new
        telem_updates["heizkurve_verschiebung"] = vs_new
    st_str = f"{st_new:.2f}".replace(".", ",")
    flow_str = f"{res.verified_decoded:.1f}".replace(".", ",")
    msg = f"Heizkurve ({label}) gespeichert (Steilheit {st_str} • Auslegung {flow_str} °C)"
    return telem_updates, msg


async def handle_control(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    capi = request.app[CAPI_KEY]
    collector = request.app[COLLECTOR_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    header_pin = request.headers.get("X-Admin-Pin", "").strip()
    pin_verified = False
    pin_rejected = False
    if header_pin and is_lan_pin_allowed(request, config):
        pin_ok, retry_after = limiter.check_and_verify_lan_pin(
            request, config, database, header_pin
        )
        if retry_after is not None:
            return web.json_response(
                {
                    "error": f"Zu viele PIN-Fehlversuche. Bitte {retry_after} s warten.",
                    "retry_after_s": retry_after,
                },
                status=429,
                headers={"Retry-After": str(retry_after)},
            )
        pin_verified = pin_ok
        pin_rejected = not pin_ok

    actor, is_admin = resolve_actor_and_admin(request, config, allow_pin=pin_verified)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    if not isinstance(body, dict) or "vg" in body or "raw_hex" in body:
        return web.json_response(
            {"error": "Raw hex CAPI injection is strictly forbidden"},
            status=400,
        )

    action = str(body.get("action", "")).strip().lower()
    value = body.get("value")
    preset = str(body.get("preset") or body.get("mode") or "normal").strip().lower()

    if action not in ("dhw_push", "mode", "room_temp", "heating_curve"):
        return web.json_response({"error": f"Unsupported action: {action!r}"}, status=400)

    if action == "heating_curve" and not is_admin:
        if not pin_rejected:
            await asyncio.to_thread(
                database.log_control_audit,
                actor=actor,
                action=action,
                param_key="hk1_vorlaufsoll_normal",
                old_value=None,
                requested_value=value,
                verified_value=None,
                status="rejected_forbidden",
            )
        return web.json_response(
            {"error": "Admin privileges (Cloudflare Access owner email or X-Admin-Pin) required"},
            status=403,
        )

    ctrl_retry = limiter.check_control_rate_limit(f"{actor}:{auth._client_rate_key(request)}")
    if ctrl_retry is not None:
        return web.json_response(
            {
                "error": "Zu viele Schreibbefehle pro Minute. Bitte kurz warten.",
                "retry_after_s": ctrl_retry,
            },
            status=429,
            headers={"Retry-After": str(ctrl_retry)},
        )

    baselines = await asyncio.to_thread(database.get_baselines)
    if action == "dhw_push":
        param, target_val, curve_ctx, err_resp = _prepare_dhw_push(value)
    elif action == "mode":
        param, target_val, curve_ctx, err_resp = _prepare_mode(value)
    elif action == "room_temp":
        param, target_val, curve_ctx, err_resp = _prepare_room_temp(value, preset)
    else:
        param, target_val, curve_ctx, err_resp = _prepare_heating_curve(value, preset, baselines)

    if err_resp is not None or param is None:
        return err_resp  # type: ignore[return-value]

    old_val = baselines.get(param.key, {}).get("last_decoded")
    try:
        res = await capi.write_parameter(param, target_val)
        await asyncio.to_thread(
            database.upsert_baseline,
            param_key=param.key,
            capi_mi=param.mi_hex,
            capi_mx=param.mx_hex,
            capi_ox=param.ox_hex,
            capi_os=param.os_hex,
            capi_vs=param.vs_hex,
            raw_hex=res.verified_raw_hex,
            decoded=res.verified_decoded,
        )
        group_frames = await _sync_control_group_reads(action, param, res, capi, collector)
        latest_before = (await asyncio.to_thread(database.get_latest_telemetry)) or {}
        telem_updates, user_message = _build_control_telemetry_updates(
            action, param, res, group_frames, latest_before, curve_ctx
        )
        await asyncio.to_thread(database.update_latest_telemetry, telem_updates)
        await asyncio.to_thread(
            database.log_control_audit,
            actor=actor,
            action=action,
            param_key=param.key,
            old_value=old_val,
            requested_value=res.requested_value,
            verified_value=res.verified_decoded,
            status="ok",
            latency_ms=res.latency_ms,
        )
        return web.json_response(
            {
                "status": "ok",
                "action": action,
                "param_key": param.key,
                "requested_value": res.requested_value,
                "verified_value": res.verified_decoded,
                "latency_ms": res.latency_ms,
                "message": user_message,
                "live": await build_live_payload(request),
            }
        )
    except ValueError as val_err:
        return web.json_response({"error": str(val_err)}, status=400)
    except CapiReadbackMismatchError as mismatch:
        await asyncio.to_thread(
            database.log_control_audit,
            actor=actor,
            action=action,
            param_key=param.key,
            old_value=old_val,
            requested_value=value,
            verified_value=mismatch.actual_value,
            status="readback_mismatch",
        )
        return web.json_response(
            {"error": str(mismatch), "actual_value": mismatch.actual_value},
            status=409,
        )
    except CapiError as capi_err:
        await asyncio.to_thread(
            database.log_control_audit,
            actor=actor,
            action=action,
            param_key=param.key,
            old_value=old_val,
            requested_value=value,
            verified_value=None,
            status="capi_error",
        )
        return web.json_response({"error": str(capi_err)}, status=422)


def _build_rollback_telemetry_updates(restored: dict[str, Any]) -> dict[str, Any]:
    telem_rollback: dict[str, Any] = dict(restored)
    if "hk1_betriebsart_vorgabe" in restored:
        telem_rollback["betriebsmodus"] = int(restored["hk1_betriebsart_vorgabe"])
    if "hk1_raumsoll_normal" in restored:
        telem_rollback["hk1_raum_soll"] = restored["hk1_raumsoll_normal"]
    if "ww_push" in restored:
        telem_rollback["ww_push_aktiv"] = int(restored["ww_push"])
    if "hk1_vorlaufsoll_normal" in restored or "hk1_raumsoll_normal" in restored:
        st_rb, vs_rb = compute_curve_from_flow_setpoints(
            restored.get("hk1_vorlaufsoll_normal"),
            restored.get("hk1_raumsoll_normal"),
        )
        telem_rollback["heizkurve_steilheit"] = st_rb
        telem_rollback["heizkurve_verschiebung"] = vs_rb
    return telem_rollback


async def handle_rollback(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    database = request.app[DB_KEY]
    capi = request.app[CAPI_KEY]
    limiter = request.app[RATE_LIMITER_KEY]

    header_pin = request.headers.get("X-Admin-Pin", "").strip()
    pin_verified = False
    if header_pin and is_lan_pin_allowed(request, config):
        pin_ok, retry_after = limiter.check_and_verify_lan_pin(
            request, config, database, header_pin
        )
        if retry_after is not None:
            return web.json_response(
                {
                    "error": f"Zu viele PIN-Fehlversuche. Bitte {retry_after} s warten.",
                    "retry_after_s": retry_after,
                },
                status=429,
                headers={"Retry-After": str(retry_after)},
            )
        pin_verified = pin_ok

    actor, is_admin = resolve_actor_and_admin(request, config, allow_pin=pin_verified)
    if not is_admin:
        return web.json_response(
            {"error": "Admin privileges required for parameter rollback"},
            status=403,
        )

    ctrl_retry = limiter.check_control_rate_limit(f"{actor}:{auth._client_rate_key(request)}")
    if ctrl_retry is not None:
        return web.json_response(
            {
                "error": "Zu viele Schreibbefehle pro Minute. Bitte kurz warten.",
                "retry_after_s": ctrl_retry,
            },
            status=429,
            headers={"Retry-After": str(ctrl_retry)},
        )

    raw_body_text = await request.text()
    if not raw_body_text.strip():
        body: dict[str, Any] = {}
    else:
        try:
            parsed_body = json.loads(raw_body_text)
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(parsed_body, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)
        body = parsed_body

    target_key: str | None = None
    if "param_key" in body and body["param_key"] is not None:
        raw_param_key = body["param_key"]
        if not isinstance(raw_param_key, str) or not raw_param_key.strip():
            return web.json_response({"error": "Invalid param_key"}, status=400)
        target_key = raw_param_key.strip()

    baselines = await asyncio.to_thread(database.get_baselines)
    if not baselines:
        return web.json_response({"error": "No baseline records available"}, status=404)

    keys_to_restore = [target_key] if target_key is not None else list(baselines.keys())
    for key in keys_to_restore:
        if key not in baselines:
            return web.json_response({"error": f"Unknown baseline key: {key}"}, status=404)

    restored: dict[str, Any] = {}
    for key in keys_to_restore:
        b = baselines[key]
        param = get_param(key)
        init_val = float(b["initial_decoded"] if b["initial_decoded"] is not None else 0.0)
        init_hex = str(b["initial_raw_hex"])
        try:
            res = await capi.write_parameter(param, init_val, raw_hex_override=init_hex)
        except CapiReadbackMismatchError as mismatch:
            if restored:
                await asyncio.to_thread(
                    database.update_latest_telemetry,
                    _build_rollback_telemetry_updates(restored),
                )
            await asyncio.to_thread(
                database.log_control_audit,
                actor=actor,
                action="rollback",
                param_key=param.key,
                old_value=b.get("last_decoded"),
                requested_value=init_val,
                verified_value=mismatch.actual_value,
                status="readback_mismatch",
            )
            return web.json_response(
                {
                    "error": str(mismatch),
                    "failed_key": param.key,
                    "actual_value": mismatch.actual_value,
                    "restored": restored,
                },
                status=409,
            )
        except (CapiError, ValueError) as capi_err:
            if restored:
                await asyncio.to_thread(
                    database.update_latest_telemetry,
                    _build_rollback_telemetry_updates(restored),
                )
            await asyncio.to_thread(
                database.log_control_audit,
                actor=actor,
                action="rollback",
                param_key=param.key,
                old_value=b.get("last_decoded"),
                requested_value=init_val,
                verified_value=None,
                status="capi_error",
            )
            return web.json_response(
                {
                    "error": str(capi_err),
                    "failed_key": param.key,
                    "restored": restored,
                },
                status=422,
            )

        await asyncio.to_thread(
            database.upsert_baseline,
            param_key=param.key,
            capi_mi=param.mi_hex,
            capi_mx=param.mx_hex,
            capi_ox=param.ox_hex,
            capi_os=param.os_hex,
            capi_vs=param.vs_hex,
            raw_hex=res.verified_raw_hex,
            decoded=res.verified_decoded,
        )
        await asyncio.to_thread(
            database.log_control_audit,
            actor=actor,
            action="rollback",
            param_key=param.key,
            old_value=b.get("last_decoded"),
            requested_value=init_val,
            verified_value=res.verified_decoded,
            status="ok",
            latency_ms=res.latency_ms,
        )
        restored[key] = res.verified_decoded

    await asyncio.to_thread(
        database.update_latest_telemetry,
        _build_rollback_telemetry_updates(restored),
    )

    return web.json_response(
        {
            "status": "ok",
            "restored": restored,
            "message": "Alle Einstellungen auf die ursprünglichen Werte zurückgesetzt",
            "live": await build_live_payload(request),
        }
    )
