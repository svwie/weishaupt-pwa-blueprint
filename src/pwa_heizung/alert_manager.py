"""Alert debouncing, auto-resolution tracker, and notification manager.

Handles Weishaupt WTC boiler alert lifecycles:
1. Transient faults/warnings that auto-resolve within 1-2 minutes are detected
   as self-cleared ('von der Heizung quittiert') and suppressed (no push).
2. Alerts persisting >= debounce_seconds (default 180s / 3 minutes) are dispatched.
3. When a previously dispatched alert clears, a recovery notification is sent.
4. Acknowledged/muted warnings (e.g. W1) are suppressed from alerting.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# Default debounce duration: 180 seconds (3 minutes = 3 x 60s polls).
# Transient boiler glitches that clear within 1-2 minutes are auto-suppressed.
DEFAULT_DEBOUNCE_SECONDS = 180


def build_system_status(
    fault_info: dict[str, Any],
    pressure_eval: dict[str, Any],
    boiler_online: bool,
    ack_codes: list[str] | set[str],
    is_maint_overdue: bool = False,
    gateway_state: str = "healthy",
) -> dict[str, Any]:
    """Combine CANopen fault block, hydraulic pressure guard and communication health into overall status."""
    ack_set = set(ack_codes)
    if gateway_state == "locked":
        return {
            "severity": "error",
            "code": "GATEWAY_LOCKED",
            "title": "Heizungs-Gateway gesperrt",
            "hint": "Das Systemgerät beantwortet keine Anfragen mehr. Heizung kurz stromlos schalten – die Regelung läuft unabhängig weiter.",
            "source_module": "WEM-SG / CanApiJson",
            "is_muted": False,
            "can_mute": False,
        }
    if gateway_state == "degraded":
        return {
            "severity": "warning",
            "code": "GATEWAY_DEGRADED",
            "title": "Gateway antwortet unvollständig",
            "hint": "Messwerte werden zurückgehalten, bis das Systemgerät wieder vollständig antwortet. Bleibt der Zustand bestehen: Heizung kurz stromlos schalten.",
            "source_module": "WEM-SG / CanApiJson",
            "is_muted": False,
            "can_mute": False,
        }
    if not boiler_online:
        return {
            "severity": "warning",
            "code": "OFFLINE",
            "title": "Kessel Offline",
            "hint": "Keine aktuellen Telemetriedaten vom Kessel empfangen.",
            "source_module": "CAPI Bus",
            "is_muted": False,
            "can_mute": False,
        }

    if fault_info.get("severity") == "error" or int(fault_info.get("active_fault_code") or 0) > 0:
        code_fmt = fault_info.get("code_formatted") or f"F{fault_info.get('raw_code', '')}"
        return {
            "severity": "error",
            "code": code_fmt,
            "title": fault_info.get("title", f"{code_fmt} Kessel-Störung"),
            "hint": fault_info.get("description", "Kessel-Störung aktiv"),
            "source_module": fault_info.get("module_name", "WTC Feuerungsmanager"),
            "is_muted": False,
            "can_mute": False,
        }

    if pressure_eval.get("severity") == "error":
        status = pressure_eval.get("status", "critical")
        code = "P_CRIT_LOW" if status == "critical_low" else "P_CRIT_HIGH"
        return {
            "severity": "error",
            "code": code,
            "title": pressure_eval.get("title", "Anlagendruck kritisch"),
            "hint": pressure_eval.get("hint", ""),
            "source_module": pressure_eval.get("source_module", "Hydraulik"),
            "is_muted": False,
            "can_mute": False,
        }

    if is_maint_overdue or (fault_info.get("severity") == "warning" and fault_info.get("raw_code", 0) > 0):
        code_fmt = fault_info.get("code_formatted") if fault_info.get("raw_code", 0) > 0 else "W1"
        is_muted = code_fmt in ack_set or str(fault_info.get("raw_code")) in ack_set
        title_base = fault_info.get("title") if fault_info.get("raw_code", 0) > 0 else "W1 Wartung fällig"
        hint_base = (
            fault_info.get("description")
            if fault_info.get("raw_code", 0) > 0
            else "Empfohlenes Wartungsintervall von 3.500 h überschritten. Kesselwartung durchführen."
        )
        return {
            "severity": "warning",
            "code": code_fmt,
            "title": f"{title_base} (quittiert)" if is_muted else title_base,
            "hint": hint_base,
            "source_module": fault_info.get("module_name", "WTC Feuerungsmanager"),
            "is_muted": is_muted,
            "can_mute": True,
        }

    if pressure_eval.get("severity") == "warning":
        status = pressure_eval.get("status", "warning")
        code = "P_LOW" if status == "low" else "P_HIGH"
        is_muted = code in ack_set or "PRESSURE" in ack_set
        title_base = pressure_eval.get("title", "Anlagendruck außerhalb Optimalbereich")
        return {
            "severity": "warning",
            "code": code,
            "title": f"{title_base} (quittiert)" if is_muted else title_base,
            "hint": pressure_eval.get("hint", ""),
            "source_module": pressure_eval.get("source_module", "Hydraulik"),
            "is_muted": is_muted,
            "can_mute": True,
        }

    p_hint = pressure_eval.get("hint", "")
    return {
        "severity": "ok",
        "code": "OK",
        "title": "Alles optimal",
        "hint": f"Kessel und Hydraulik im Normbereich. {p_hint}",
        "source_module": "System",
        "is_muted": False,
        "can_mute": False,
    }



class TrackedAlert:
    """Represents an active or pending alert condition."""

    def __init__(
        self,
        code: str,
        severity: str,
        title: str,
        hint: str,
        source_module: str,
        first_seen_ts: float,
    ) -> None:
        self.code = code
        self.severity = severity
        self.title = title
        self.hint = hint
        self.source_module = source_module
        self.first_seen_ts = first_seen_ts
        self.last_seen_ts = first_seen_ts
        self.dispatched: bool = False
        self.dispatched_ts: float | None = None
        self.is_muted: bool = False

    def to_dict(self, now_ts: float) -> dict[str, Any]:
        persisted_s = int(max(0.0, now_ts - self.first_seen_ts))
        return {
            "code": self.code,
            "severity": self.severity,
            "title": self.title,
            "hint": self.hint,
            "source_module": self.source_module,
            "first_seen_ts": int(self.first_seen_ts),
            "last_seen_ts": int(self.last_seen_ts),
            "dispatched": self.dispatched,
            "dispatched_ts": int(self.dispatched_ts) if self.dispatched_ts else None,
            "is_muted": self.is_muted,
            "persisted_seconds": persisted_s,
        }


class AlertManager:
    """Monitors telemetry conditions, debounces transient alerts, and notifies on sustained faults."""

    def __init__(
        self,
        debounce_seconds: int = DEFAULT_DEBOUNCE_SECONDS,
        on_alert_dispatch: Callable[[TrackedAlert], Awaitable[None]] | None = None,
        on_alert_recovery: Callable[[TrackedAlert, float], Awaitable[None]] | None = None,
    ) -> None:
        self.debounce_seconds = debounce_seconds
        self.on_alert_dispatch = on_alert_dispatch
        self.on_alert_recovery = on_alert_recovery
        self._tracked: dict[str, TrackedAlert] = {}
        self._recent_auto_cleared: list[dict[str, Any]] = []
        self._recent_recoveries: list[dict[str, Any]] = []

    def get_status(self, now_ts: float | None = None) -> dict[str, Any]:
        if now_ts is None:
            now_ts = time.time()
        active = [
            a.to_dict(now_ts)
            for a in self._tracked.values()
            if a.dispatched
        ]
        pending = [
            a.to_dict(now_ts)
            for a in self._tracked.values()
            if not a.dispatched
        ]
        return {
            "debounce_seconds": self.debounce_seconds,
            "active_alerts": active,
            "pending_alerts": pending,
            "recent_auto_cleared": list(self._recent_auto_cleared[-10:]),
            "recent_recoveries": list(self._recent_recoveries[-10:]),
        }

    async def evaluate(
        self,
        system_status: dict[str, Any],
        ack_codes: set[str] | list[str],
        now_ts: float | None = None,
    ) -> list[str]:
        """Evaluate current system status against tracked alerts.

        Returns list of event tags:
          - 'detected:<code>'
          - 'dispatched:<code>'
          - 'dispatched_muted:<code>'
          - 'auto_cleared:<code>'
          - 'recovery:<code>'
        """
        if now_ts is None:
            now_ts = time.time()

        ack_set = set(ack_codes)
        events: list[str] = []
        current_code = system_status.get("code")
        current_severity = system_status.get("severity")

        active_codes_in_poll: set[str] = set()
        if current_severity in ("warning", "error") and current_code and current_code not in ("OK", "OFFLINE"):
            active_codes_in_poll.add(current_code)

        # 1. Check existing tracked alerts: did any clear?
        # When gateway is degraded/locked or boiler is offline, telemetry is absent/incomplete;
        # preserve existing tracked boiler/hydraulic alerts instead of emitting a false recovery.
        if current_code in ("OFFLINE", "GATEWAY_DEGRADED", "GATEWAY_LOCKED"):
            cleared_codes: list[str] = []
        else:
            cleared_codes = [c for c in self._tracked if c not in active_codes_in_poll]
        for c in cleared_codes:
            tracked = self._tracked.pop(c)
            duration = max(0.0, now_ts - tracked.first_seen_ts)
            if not tracked.dispatched:
                # Transientes Event von der Heizung innerhalb des Debounce-Fensters quittiert!
                logger.info(
                    "Transient alert %s (%s) auto-cleared by boiler after %.1fs. Push notification suppressed.",
                    tracked.code,
                    tracked.title,
                    duration,
                )
                self._recent_auto_cleared.append({
                    "code": tracked.code,
                    "title": tracked.title,
                    "duration_seconds": int(duration),
                    "cleared_at": int(now_ts),
                    "auto_cleared": True,
                })
                if len(self._recent_auto_cleared) > 20:
                    self._recent_auto_cleared.pop(0)
                events.append(f"auto_cleared:{tracked.code}")
            else:
                # Zuvor aktiv versendeter Alarm wurde nun von der Heizung quittiert / behoben!
                logger.info(
                    "Active alert %s (%s) resolved by boiler after %.1fs. Triggering recovery notification.",
                    tracked.code,
                    tracked.title,
                    duration,
                )
                self._recent_recoveries.append({
                    "code": tracked.code,
                    "title": tracked.title,
                    "total_duration_seconds": int(duration),
                    "recovered_at": int(now_ts),
                })
                if len(self._recent_recoveries) > 20:
                    self._recent_recoveries.pop(0)
                if self.on_alert_recovery:
                    try:
                        await self.on_alert_recovery(tracked, now_ts)
                    except Exception as err:
                        logger.error("Failed executing alert recovery callback: %s", err)
                events.append(f"recovery:{tracked.code}")

        # 2. Process active codes in current poll
        for code in active_codes_in_poll:
            is_muted = code in ack_set or system_status.get("is_muted", False)
            if code not in self._tracked:
                # Newly detected condition -> start debouncing
                tracked = TrackedAlert(
                    code=code,
                    severity=current_severity or "warning",
                    title=system_status.get("title", code),
                    hint=system_status.get("hint", ""),
                    source_module=system_status.get("source_module", "WTC"),
                    first_seen_ts=now_ts,
                )
                tracked.is_muted = is_muted
                self._tracked[code] = tracked
                logger.info(
                    "New alert candidate detected: %s (%s), severity=%s, muted=%s. Debouncing for %ds...",
                    code,
                    tracked.title,
                    current_severity,
                    is_muted,
                    self.debounce_seconds,
                )
                events.append(f"detected:{code}")
            else:
                tracked = self._tracked[code]
                tracked.last_seen_ts = now_ts
                tracked.is_muted = is_muted
                duration = now_ts - tracked.first_seen_ts

                # Check if debounce window exceeded
                if duration >= self.debounce_seconds and not tracked.dispatched:
                    tracked.dispatched = True
                    tracked.dispatched_ts = now_ts
                    if not tracked.is_muted:
                        logger.warning(
                            "Alert %s persisted for %.1fs >= %ds. Dispatching alert notification!",
                            code,
                            duration,
                            self.debounce_seconds,
                        )
                        if self.on_alert_dispatch:
                            try:
                                await self.on_alert_dispatch(tracked)
                            except Exception as err:
                                logger.error("Failed executing alert dispatch callback: %s", err)
                        events.append(f"dispatched:{code}")
                    else:
                        logger.info(
                            "Alert %s persisted for %.1fs, but is muted/acknowledged. Push suppressed.",
                            code,
                            duration,
                        )
                        events.append(f"dispatched_muted:{code}")

        return events
