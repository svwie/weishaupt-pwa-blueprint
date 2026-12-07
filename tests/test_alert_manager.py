"""Unit tests for AlertManager: transient debouncing, boiler auto-resolution and recovery."""
from __future__ import annotations

import asyncio
import pytest

from pwa_heizung.alert_manager import AlertManager, DEFAULT_DEBOUNCE_SECONDS, TrackedAlert, build_system_status


@pytest.mark.asyncio
async def test_alert_manager_transient_auto_cleared():
    """Verify that transient alerts resolving within 1-2 minutes are auto-quittiert by the boiler without alerting."""
    dispatched_alerts: list[TrackedAlert] = []
    recovered_alerts: list[tuple[TrackedAlert, float]] = []

    async def on_dispatch(alert: TrackedAlert) -> None:
        dispatched_alerts.append(alert)

    async def on_recovery(alert: TrackedAlert, now_ts: float) -> None:
        recovered_alerts.append((alert, now_ts))

    mgr = AlertManager(
        debounce_seconds=180,
        on_alert_dispatch=on_dispatch,
        on_alert_recovery=on_recovery,
    )

    t0 = 1000.0

    # 1. At t0: Transient warning W14 occurs on boiler
    status_w14 = {
        "severity": "warning",
        "code": "W14",
        "title": "W14 Ionisationsstrom im Grenzbereich",
        "hint": "SCOT-Drift prüfen",
        "source_module": "WTC Feuerungsmanager",
        "is_muted": False,
    }
    events = await mgr.evaluate(status_w14, ack_codes=[], now_ts=t0)
    assert events == ["detected:W14"]
    assert len(dispatched_alerts) == 0

    st = mgr.get_status(now_ts=t0)
    assert len(st["pending_alerts"]) == 1
    assert st["pending_alerts"][0]["code"] == "W14"
    assert st["pending_alerts"][0]["persisted_seconds"] == 0
    assert len(st["active_alerts"]) == 0

    # 2. At t0 + 60s: Next poll, W14 still pending (< 180s)
    events = await mgr.evaluate(status_w14, ack_codes=[], now_ts=t0 + 60.0)
    assert events == []
    assert len(dispatched_alerts) == 0
    st = mgr.get_status(now_ts=t0 + 60.0)
    assert len(st["pending_alerts"]) == 1
    assert st["pending_alerts"][0]["persisted_seconds"] == 60

    # 3. At t0 + 120s: The boiler self-clears the condition ('von der Heizung quittiert')
    status_ok = {
        "severity": "ok",
        "code": "OK",
        "title": "Alles optimal",
        "hint": "Normalbetrieb",
        "source_module": "System",
        "is_muted": False,
    }
    events = await mgr.evaluate(status_ok, ack_codes=[], now_ts=t0 + 120.0)
    assert events == ["auto_cleared:W14"]

    # Crucial assertion: NO alert was dispatched to users!
    assert len(dispatched_alerts) == 0
    assert len(recovered_alerts) == 0

    # Status must reflect auto-cleared history
    st = mgr.get_status(now_ts=t0 + 120.0)
    assert len(st["pending_alerts"]) == 0
    assert len(st["active_alerts"]) == 0
    assert len(st["recent_auto_cleared"]) == 1
    cleared_record = st["recent_auto_cleared"][0]
    assert cleared_record["code"] == "W14"
    assert cleared_record["duration_seconds"] == 120
    assert cleared_record["auto_cleared"] is True


@pytest.mark.asyncio
async def test_alert_manager_sustained_fault_dispatches_and_recovers():
    """Verify that sustained faults (>= 180s) fire push, and when boiler clears, sends recovery."""
    dispatched_alerts: list[TrackedAlert] = []
    recovered_alerts: list[tuple[TrackedAlert, float]] = []

    async def on_dispatch(alert: TrackedAlert) -> None:
        dispatched_alerts.append(alert)

    async def on_recovery(alert: TrackedAlert, now_ts: float) -> None:
        recovered_alerts.append((alert, now_ts))

    mgr = AlertManager(
        debounce_seconds=180,
        on_alert_dispatch=on_dispatch,
        on_alert_recovery=on_recovery,
    )

    t0 = 2000.0

    status_f21 = {
        "severity": "error",
        "code": "F21",
        "title": "F21 Übertemperatur Kesselvorlauf",
        "hint": "STB ausgelöst",
        "source_module": "WTC Feuerungsmanager",
        "is_muted": False,
    }

    # At t0: Detected
    await mgr.evaluate(status_f21, ack_codes=[], now_ts=t0)
    assert len(dispatched_alerts) == 0

    # At t0 + 120s: Still pending (< 180s)
    await mgr.evaluate(status_f21, ack_codes=[], now_ts=t0 + 120.0)
    assert len(dispatched_alerts) == 0

    # At t0 + 180s: Persisted >= debounce_seconds -> Dispatches!
    events = await mgr.evaluate(status_f21, ack_codes=[], now_ts=t0 + 180.0)
    assert "dispatched:F21" in events
    assert len(dispatched_alerts) == 1
    assert dispatched_alerts[0].code == "F21"

    st = mgr.get_status(now_ts=t0 + 180.0)
    assert len(st["active_alerts"]) == 1
    assert st["active_alerts"][0]["dispatched"] is True
    assert len(st["pending_alerts"]) == 0

    # At t0 + 240s: Still active, does not re-dispatch
    events = await mgr.evaluate(status_f21, ack_codes=[], now_ts=t0 + 240.0)
    assert events == []
    assert len(dispatched_alerts) == 1

    # At t0 + 300s: Boiler clears the fault / normalizes
    status_ok = {
        "severity": "ok",
        "code": "OK",
        "title": "Alles optimal",
        "hint": "Normalbetrieb",
        "source_module": "System",
        "is_muted": False,
    }
    events = await mgr.evaluate(status_ok, ack_codes=[], now_ts=t0 + 300.0)
    assert "recovery:F21" in events
    assert len(recovered_alerts) == 1
    assert recovered_alerts[0][0].code == "F21"
    assert recovered_alerts[0][1] == t0 + 300.0

    st = mgr.get_status(now_ts=t0 + 300.0)
    assert len(st["active_alerts"]) == 0
    assert len(st["recent_recoveries"]) == 1
    assert st["recent_recoveries"][0]["code"] == "F21"
    assert st["recent_recoveries"][0]["total_duration_seconds"] == 300


@pytest.mark.asyncio
async def test_alert_manager_muted_alert_suppressed():
    """Verify that acknowledged/muted alerts (like W1) do not fire push even after debounce window."""
    dispatched_alerts: list[TrackedAlert] = []

    async def on_dispatch(alert: TrackedAlert) -> None:
        dispatched_alerts.append(alert)

    mgr = AlertManager(
        debounce_seconds=180,
        on_alert_dispatch=on_dispatch,
    )

    t0 = 3000.0
    status_w1 = {
        "severity": "warning",
        "code": "W1",
        "title": "W1 Wartung fällig",
        "hint": "wtc_zeit_bis_wartung abgelaufen",
        "source_module": "WTC Feuerungsmanager",
        "is_muted": True,
    }

    # At t0
    await mgr.evaluate(status_w1, ack_codes=["W1"], now_ts=t0)
    assert len(dispatched_alerts) == 0

    # At t0 + 200s (> 180s)
    events = await mgr.evaluate(status_w1, ack_codes=["W1"], now_ts=t0 + 200.0)
    assert "dispatched_muted:W1" in events
    # No push dispatched!
    assert len(dispatched_alerts) == 0


def test_build_system_status_combinations():
    """Verify build_system_status synthesis of fault info, pressure, and maintenance."""
    # 1. Nominal
    res = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval={"severity": "ok", "hint": "1.70 bar optimal"},
        boiler_online=True,
        ack_codes=[],
    )
    assert res["severity"] == "ok"
    assert res["code"] == "OK"

    # 2. Offline
    res = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval={"severity": "ok"},
        boiler_online=False,
        ack_codes=[],
    )
    assert res["severity"] == "warning"
    assert res["code"] == "OFFLINE"

    # 3. Critical error takes precedence
    res = build_system_status(
        fault_info={"severity": "error", "raw_code": 21, "code_formatted": "F21", "title": "F21 Übertemperatur"},
        pressure_eval={"severity": "warning", "status": "low"},
        boiler_online=True,
        ack_codes=[],
    )
    assert res["severity"] == "error"
    assert res["code"] == "F21"

    # 4. Critical pressure
    res = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval={"severity": "error", "status": "critical_low", "title": "Druck kritisch niedrig"},
        boiler_online=True,
        ack_codes=[],
    )
    assert res["severity"] == "error"
    assert res["code"] == "P_CRIT_LOW"

    # 5. Overdue maintenance W1
    res = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval={"severity": "ok"},
        boiler_online=True,
        ack_codes=["W1"],
        is_maint_overdue=True,
    )
    assert res["severity"] == "warning"
    assert res["code"] == "W1"
    assert res["is_muted"] is True
    assert "(quittiert)" in res["title"]


@pytest.mark.asyncio
async def test_maj09_gateway_degraded_preserves_active_alerts_without_false_recovery():
    """MAJ-09 regression: GATEWAY_DEGRADED / GATEWAY_LOCKED / OFFLINE must not close tracked boiler alerts as recovery."""
    dispatched: list[str] = []
    recovered: list[str] = []

    async def on_dispatch(alert: TrackedAlert) -> None:
        dispatched.append(alert.code)

    async def on_recovery(alert: TrackedAlert, _now_ts: float) -> None:
        recovered.append(alert.code)

    mgr = AlertManager(
        debounce_seconds=180.0,
        on_alert_dispatch=on_dispatch,
        on_alert_recovery=on_recovery,
    )
    f21_status = build_system_status(
        fault_info={"severity": "error", "raw_code": 21, "code_formatted": "F21", "title": "F21 Übertemperatur"},
        pressure_eval={"severity": "ok"},
        boiler_online=True,
        ack_codes=[],
    )
    await mgr.evaluate(f21_status, [], now_ts=1000.0)
    await mgr.evaluate(f21_status, [], now_ts=1200.0)
    assert dispatched == ["F21"]
    assert recovered == []

    # Now gateway degrades or locks or goes offline -> F21 MUST NOT recover!
    for code in ("GATEWAY_DEGRADED", "GATEWAY_LOCKED", "OFFLINE"):
        gw_status = build_system_status(
            fault_info={"severity": "ok", "raw_code": 0},
            pressure_eval={"severity": "ok"},
            boiler_online=(code != "OFFLINE"),
            ack_codes=[],
            gateway_state=(
                "degraded" if code == "GATEWAY_DEGRADED"
                else ("locked" if code == "GATEWAY_LOCKED" else "healthy")
            ),
        )
        assert gw_status["code"] == code
        events = await mgr.evaluate(gw_status, [], now_ts=1300.0)
        assert f"recovery:F21" not in events
        assert recovered == []
        assert "F21" in mgr._tracked

    # Once boiler responds healthy OK again, genuine recovery happens
    ok_status = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval={"severity": "ok"},
        boiler_online=True,
        ack_codes=[],
    )
    events_ok = await mgr.evaluate(ok_status, [], now_ts=1400.0)
    assert "recovery:F21" in events_ok
    assert recovered == ["F21"]
    assert "F21" not in mgr._tracked


@pytest.mark.asyncio
async def test_switching_impulse_produces_ok_status_and_no_alert_events():
    """3-Wege-Ventil Schalt-Impuls (switching_impulse) must keep system OK and emit zero alerts."""
    from pwa_heizung.pressure_guard import evaluate_water_pressure

    dispatched: list[TrackedAlert] = []

    async def on_dispatch(alert: TrackedAlert) -> None:
        dispatched.append(alert)

    mgr = AlertManager(debounce_seconds=180, on_alert_dispatch=on_dispatch)

    t0 = 5000
    p_eval = evaluate_water_pressure(
        1.02,
        hk1_status=80,
        hk1_vorlauf_temp=31.1,
        vorlauf_temp=66.9,
        ww_status=1,
        ww_pumpe=0,
        recent_samples=[{"timestamp": t0 - 60, "wasserdruck_bar": 1.43, "ww_status": 3}],
        now_ts=t0,
    )
    assert p_eval["status"] == "switching_impulse"
    assert p_eval["severity"] == "ok"

    sys_status = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval=p_eval,
        boiler_online=True,
        ack_codes=[],
    )
    assert sys_status["severity"] == "ok"
    assert sys_status["code"] == "OK"

    events = await mgr.evaluate(sys_status, ack_codes=[], now_ts=t0)
    assert events == []
    st = mgr.get_status(now_ts=t0)
    assert st["pending_alerts"] == []
    assert st["active_alerts"] == []
    assert st["recent_auto_cleared"] == []
    assert dispatched == []

    # Transient 1-2 sample drop < 1.20 in Modus A maps to P_LOW (warning), not P_CRIT_LOW
    p_eval_transient = evaluate_water_pressure(
        1.05,
        hk1_status=81,
        vorlauf_temp=40.0,
        recent_samples=[{"timestamp": t0 - 60, "wasserdruck_bar": 1.60}],
        now_ts=t0,
    )
    assert p_eval_transient["status"] == "low"
    sys_transient = build_system_status(
        fault_info={"severity": "ok", "raw_code": 0},
        pressure_eval=p_eval_transient,
        boiler_online=True,
        ack_codes=[],
    )
    assert sys_transient["code"] == "P_LOW"
    assert sys_transient["severity"] == "warning"


