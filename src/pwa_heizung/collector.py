"""60-second background telemetry collector and parameter baseline manager."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .alert_manager import AlertManager, build_system_status
from .capi import CMD_RESPONSE, CanApiClient, DecodedFrame, decode_fault_block
from .catalog import (
    PARAMETERS,
    WRITABLE_PARAMETERS,
    compute_curve_from_flow_setpoints,
)
from .db import TelemetryDB
from .pressure_guard import evaluate_water_pressure

logger = logging.getLogger(__name__)


class TelemetryCollector:
    """Polls the Weishaupt WEM-SG / WTC-GW every poll_interval_s seconds and persists to SQLite."""

    def __init__(
        self,
        capi_client: CanApiClient,
        db: TelemetryDB,
        poll_interval_s: int = 60,
        alert_manager: AlertManager | None = None,
    ) -> None:
        self.capi = capi_client
        self.db = db
        self.poll_interval_s = poll_interval_s
        self.alert_manager = alert_manager or AlertManager()
        self._task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._last_poll_monotonic: float = 0.0
        self._last_poll_row: dict[str, Any] | None = None
        self.last_raw_snapshot: dict[str, dict[str, Any]] = {}
        latest = db.get_latest_telemetry()
        hex_val = latest.get("sg_fehlerblock_hex", "") if latest else ""
        self.last_fault_info: dict[str, Any] = decode_fault_block(hex_val or "")
        self.last_poll_ts: int = 0
        self.last_poll_duration_ms: int = 0
        self._last_retention_monotonic: float = 0.0
        # Gateway health (SG slot exhaustion, kraiz/hassio-weishaupt#15)
        self.gateway_state: str = "healthy"  # healthy | degraded | locked
        self.gateway_state_since: int = 0
        self.gateway_answered: int = 0
        self.gateway_expected: int = len(PARAMETERS)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop(), name="capi-telemetry-poller")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while True:
            t0 = time.monotonic()
            try:
                await self.poll_once()
                now_mono = time.monotonic()
                if now_mono - self._last_retention_monotonic >= 86400:
                    await asyncio.to_thread(self.db.apply_retention)
                    self._last_retention_monotonic = now_mono
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Telemetry poll cycle failed: %s", exc)
            elapsed = time.monotonic() - t0
            interval = self.poll_interval_s
            if self.gateway_state == "locked":
                interval = max(interval, 300)  # one probe frame every 5 min
            sleep_for = max(1.0, interval - elapsed)
            await asyncio.sleep(sleep_for)

    def _set_gateway_state(self, state: str, answered: int, now_ts: int) -> None:
        if state != self.gateway_state:
            logger.warning(
                "Gateway state %s -> %s (%d/%d frames answered)",
                self.gateway_state, state, answered, self.gateway_expected,
            )
            self.gateway_state_since = now_ts
        self.gateway_state = state
        self.gateway_answered = answered

    async def _probe_gateway(self) -> bool:
        """Single known-good frame instead of a full cycle while the gateway is unhealthy."""
        probe = next(p for p in PARAMETERS if p.key == "hk1_betriebsart_vorgabe")
        frames = await self.capi.read_parameters([probe])
        f = frames.get(probe.key)
        return f is not None and f.cm == CMD_RESPONSE

    async def _evaluate_unhealthy(self, now_ts: int) -> None:
        ack_codes = await asyncio.to_thread(self.db.get_acknowledged_alerts)
        sys_status = build_system_status(
            fault_info=self.last_fault_info,
            pressure_eval={"severity": "ok"},
            boiler_online=True,
            ack_codes=ack_codes,
            gateway_state=self.gateway_state,
        )
        try:
            await self.alert_manager.evaluate(sys_status, ack_codes, now_ts=now_ts)
        except Exception as exc:
            logger.error("Alert evaluation failed: %s", exc)

    async def poll_once(self) -> dict[str, Any]:
        """Execute a full telemetry poll with single-flight coalescing across concurrent callers."""
        entered_at = time.monotonic()
        async with self._poll_lock:
            if self._last_poll_monotonic >= entered_at and self._last_poll_row is not None:
                return dict(self._last_poll_row)
            row = await self._poll_once_unlocked()
            self._last_poll_monotonic = time.monotonic()
            self._last_poll_row = dict(row)
            return row

    async def _poll_once_unlocked(self) -> dict[str, Any]:
        """Internal single-flight poll body.

        Incomplete cycles are never persisted: a narrowing or locked SG returns
        CM=0x05 or zeroed frames that would otherwise produce bogus values (e.g.
        0.0 bar) and false alerts.
        """
        t0 = time.monotonic()
        now_ts = int(time.time())
        if self.gateway_state == "locked" and not await self._probe_gateway():
            self._set_gateway_state("locked", 0, now_ts)
            await self._evaluate_unhealthy(now_ts)
            return {}
        frames: dict[str, DecodedFrame] = await self.capi.read_parameters(PARAMETERS)
        now_ts = int(time.time())
        answered = sum(1 for f in frames.values() if f.cm == CMD_RESPONSE)
        if answered < self.gateway_expected:
            self._set_gateway_state("locked" if answered == 0 else "degraded", answered, now_ts)
            self.last_poll_duration_ms = int((time.monotonic() - t0) * 1000)
            await self._evaluate_unhealthy(now_ts)
            return {}
        self._set_gateway_state("healthy", answered, now_ts)

        # Prepare baselines for all writable parameters (persisted atomically with telemetry row below)
        baselines_payload: list[dict[str, Any]] = []
        for w_param in WRITABLE_PARAMETERS:
            f = frames.get(w_param.key)
            if f is not None and f.raw_hex:
                baselines_payload.append(
                    {
                        "param_key": w_param.key,
                        "capi_mi": w_param.mi_hex,
                        "capi_mx": w_param.mx_hex,
                        "capi_ox": w_param.ox_hex,
                        "capi_os": w_param.os_hex,
                        "capi_vs": w_param.vs_hex,
                        "raw_hex": f.raw_hex,
                        "decoded": f.decoded,
                        "now_ts": now_ts,
                    }
                )

        def val(key: str) -> float | None:
            f = frames.get(key)
            return f.decoded if f is not None else None

        def ival(key: str) -> int | None:
            v = val(key)
            return int(v) if v is not None else None

        fault_frame = frames.get("sg_fehlerblock")
        fault_raw_hex = fault_frame.raw_hex if fault_frame and fault_frame.raw_hex else ""
        fault_info = decode_fault_block(fault_raw_hex)
        self.last_fault_info = fault_info

        brenner_phase = int(val("wtc_brennerphase") or 0)
        flamme = 1 if brenner_phase in (2, 3) else 0

        vorlauf_norm = val("hk1_vorlaufsoll_normal")
        raum_norm = val("hk1_raumsoll_normal")
        steilheit, verschiebung = compute_curve_from_flow_setpoints(vorlauf_norm, raum_norm)

        row: dict[str, Any] = {
            "timestamp": now_ts,
            "vorlauf_temp": val("wtc_kesseltemperatur"),
            "ruecklauf_temp": val("wtc_ruecklauftemperatur"),
            "hk1_vorlauf_temp": val("hk1_vorlaufisttemperatur"),
            "hk1_vorlauf_soll": val("hk1_vorlaufsoll_aktuell") or val("wtc_vorlaufsoll"),
            "hk1_raum_soll": val("hk1_raumsoll_aktuell") or raum_norm,
            "hk1_raum_ist": None,
            "warmwasser_temp": val("ww_isttemperatur"),
            "warmwasser_soll": val("ww_soll_aktuell") or val("ww_soll_normal"),
            "aussen_temp": val("sg_aussentemperatur"),
            "abgas_temp": val("wtc_abgastemperatur"),
            "modulation": val("wtc_istleistung"),
            "flamme": flamme,
            "pumpe_leistung": val("wtc_pumpe_modulation"),
            "volumenstrom_lh": val("wtc_volumenstrom_vpt"),
            "geblaese_rpm": ival("wtc_geblaese_rpm") or 0,
            "ionisation_ua": None,
            "wasserdruck_bar": val("wtc_anlagendruck"),
            "starts": ival("wtc_brennerstarts"),
            "betriebsstunden": val("wtc_betriebsstunden"),
            "betriebsstunden_ww": None,
            "waermemenge_kwh": val("wtc_tageswaerme_gesamt"),
            "waermemenge_heizen_kwh": val("wtc_tageswaerme_heizen"),
            "waermemenge_ww_kwh": val("wtc_tageswaerme_ww"),
            "waermeleistung_kw": val("wtc_waermeleistung"),
            "betriebsmodus": ival("hk1_betriebsart_vorgabe"),
            "ww_push_aktiv": int(val("ww_push") or 0),
            "heizkurve_steilheit": steilheit,
            "heizkurve_verschiebung": verschiebung,
            "fehlercode": int(fault_info.get("active_fault_code", 0)),
            # Complete 45-register CAPI persistence
            "sg_systembetriebsart": ival("sg_systembetriebsart"),
            "sg_waermeanforderung_hz": val("sg_waermeanforderung_hz"),
            "sg_waermeanforderung_ww": val("sg_waermeanforderung_ww"),
            "sg_fehlerblock_hex": fault_raw_hex or None,
            "hk1_betriebsart_aktuell": ival("hk1_betriebsart_aktuell"),
            "hk1_status": ival("hk1_status"),
            "hk1_sowi_umschaltung": ival("hk1_sowi_umschaltung"),
            "hk1_raumsoll_komfort": val("hk1_raumsoll_komfort"),
            "hk1_raumsoll_normal": raum_norm,
            "hk1_raumsoll_absenk": val("hk1_raumsoll_absenk"),
            "hk1_vorlaufsoll_komfort": val("hk1_vorlaufsoll_komfort"),
            "hk1_vorlaufsoll_normal": vorlauf_norm,
            "hk1_vorlaufsoll_absenk": val("hk1_vorlaufsoll_absenk"),
            "ww_status": ival("ww_status"),
            "ww_betriebsart": ival("ww_betriebsart"),
            "ww_soll_normal": val("ww_soll_normal"),
            "ww_soll_absenk": val("ww_soll_absenk"),
            "ww_pumpe": ival("ww_pumpe"),
            "wtc_brennerphase": brenner_phase,
            "wtc_vorlaufsoll": val("wtc_vorlaufsoll"),
            "wtc_betriebsphase": ival("wtc_betriebsphase"),
            "wtc_zeit_bis_wartung": val("wtc_zeit_bis_wartung"),
            "wtc_wartungsintervall": val("wtc_wartungsintervall"),
        }

        if hasattr(self.db, "persist_poll_snapshot"):
            await asyncio.to_thread(self.db.persist_poll_snapshot, baselines_payload, row)
        else:
            for item in baselines_payload:
                self.db.upsert_baseline(**item)
            self.db.insert_telemetry(row)
        self.last_raw_snapshot = {
            k: {
                "decoded": f.decoded,
                "raw_hex": f.raw_hex,
                "cm": f.cm,
                "vs": f.vs,
            }
            for k, f in frames.items()
        }
        self.last_poll_ts = now_ts
        self.last_poll_duration_ms = int((time.monotonic() - t0) * 1000)

        # AlertManager evaluation with transient debouncing
        get_recent_ctx = getattr(self.db, "get_recent_pressure_context", None)
        recent_samples = (
            await asyncio.to_thread(get_recent_ctx, now_ts)
            if callable(get_recent_ctx)
            else None
        )
        pressure_eval = evaluate_water_pressure(
            row.get("wasserdruck_bar"),
            row.get("hk1_status"),
            row.get("hk1_vorlauf_temp"),
            vorlauf_temp=row.get("vorlauf_temp"),
            ww_status=row.get("ww_status"),
            ww_pumpe=row.get("ww_pumpe"),
            ww_push_aktiv=row.get("ww_push_aktiv"),
            recent_samples=recent_samples,
            now_ts=now_ts,
        )
        raw_maint = row.get("wtc_zeit_bis_wartung")
        is_maint = raw_maint is not None and float(raw_maint) <= 0.0
        ack_codes = await asyncio.to_thread(self.db.get_acknowledged_alerts)
        sys_status = build_system_status(
            fault_info=fault_info,
            pressure_eval=pressure_eval,
            boiler_online=True,
            ack_codes=ack_codes,
            is_maint_overdue=is_maint,
        )
        try:
            await self.alert_manager.evaluate(sys_status, ack_codes, now_ts=now_ts)
        except Exception as exc:
            logger.error("Alert evaluation failed: %s", exc)

        return row

