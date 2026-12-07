"""Tests for telemetry-derived Zeitprogramm and gateway lock robustness."""
from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from pwa_heizung.alert_manager import build_system_status
from pwa_heizung.schedule import derive_schedule

TZ = ZoneInfo("Europe/Berlin")


def _ts(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp())


def _day(y, mo, d, komfort_start=(18, 0), status_mode=6):
    """One day of minute samples: Absenk -> 04:45 Normal -> Komfort -> 21:45 Absenk."""
    rows = []
    for m in range(24 * 60):
        h, mi = divmod(m, 60)
        if (h, mi) < (4, 45) or (h, mi) >= (21, 45):
            st = 82
        elif (h, mi) >= komfort_start:
            st = 80
        else:
            st = 81
        if (h, mi) in ((10, 30), (10, 31)):
            st = 51  # transient WW priority is carried over
        rows.append((_ts(y, mo, d, h, mi), st, status_mode))
    return rows


def _fmt(day):
    return [(s["start"], s["end"], s["level"]) for s in day["segments"]]


def test_derives_switch_times_per_weekday():
    rows = _day(2026, 10, 28) + _day(2026, 10, 29)
    res = derive_schedule("hk1", rows, now_ts=_ts(2026, 10, 30, 9, 0))
    wed = res["days"][2]
    assert wed["source"] == "observed"
    assert _fmt(wed) == [
        ("00:00", "04:45", "absenk"),
        ("04:45", "18:00", "normal"),
        ("18:00", "21:45", "komfort"),
        ("21:45", "24:00", "absenk"),
    ]
    assert res["days"][4]["source"] == "assumed"  # Friday not yet observed
    assert res["next_switch"] == {"date": "2026-10-30", "time": "18:00", "level": "komfort"}


def test_change_at_boiler_is_detected_and_propagated():
    rows = (
        _day(2026, 10, 21)  # Wed, old plan
        + _day(2026, 10, 22)  # Thu, old plan
        + _day(2026, 10, 28, komfort_start=(17, 45))  # Wed, changed at the boiler
    )
    res = derive_schedule("hk1", rows, now_ts=_ts(2026, 10, 29, 1, 0))
    wed, thu = res["days"][2], res["days"][3]
    assert wed["changed"] is True
    assert ("17:45", "21:45", "komfort") in _fmt(wed)
    assert thu["source"] == "inferred"
    assert ("17:45", "21:45", "komfort") in _fmt(thu)


def test_manual_mode_days_are_excluded():
    rows = _day(2026, 10, 28, status_mode=11)
    res = derive_schedule("hk1", rows, now_ts=_ts(2026, 10, 29, 9, 0))
    assert all(d["source"] == "none" for d in res["days"])


def test_gateway_lock_status_has_priority():
    st = build_system_status({}, {"severity": "error", "status": "critical_low"}, True, [], gateway_state="locked")
    assert st["code"] == "GATEWAY_LOCKED" and st["severity"] == "error"
    st = build_system_status({}, {"severity": "ok"}, True, [], gateway_state="degraded")
    assert st["code"] == "GATEWAY_DEGRADED"


class _FakeCapi:
    def __init__(self, cm):
        self.cm = cm
        self.calls = []

    async def read_parameters(self, params):
        from pwa_heizung.capi import DecodedFrame

        self.calls.append(len(params))
        return {
            p.key: DecodedFrame(cm=self.cm, mi=p.mi, mx=p.mx, ox=p.ox, os=p.os, vs=1,
                                raw_hex="00", raw_int=0, decoded=0.0)
            for p in params
        }


class _FakeDB:
    def __init__(self):
        self.inserted = []

    def get_latest_telemetry(self):
        return None

    def get_acknowledged_alerts(self):
        return []

    def insert_telemetry(self, row):
        self.inserted.append(row)


def test_locked_cycle_is_not_persisted_and_backs_off_to_probe():
    from pwa_heizung.collector import TelemetryCollector

    capi, db = _FakeCapi(cm=0x05), _FakeDB()
    col = TelemetryCollector(capi, db)
    assert asyncio.run(col.poll_once()) == {}
    assert col.gateway_state == "locked" and db.inserted == []
    asyncio.run(col.poll_once())
    assert capi.calls[-1] == 1  # only a single probe frame while locked


async def test_maj08_and_min03_poll_once_single_flight_and_missing_maint_hours():
    """MAJ-08 & MIN-03: concurrent poll_once() coalesces single-flight; None maint hours != W1 overdue."""
    from pwa_heizung.capi import DecodedFrame
    from pwa_heizung.collector import TelemetryCollector

    class _SlowCapi:
        def __init__(self):
            self.read_invocations = 0

        async def read_parameters(self, params):
            self.read_invocations += 1
            await asyncio.sleep(0.03)
            out = {}
            for p in params:
                val = 1.64 if p.key == "wtc_anlagendruck" else 20.0
                # Simulate missing wtc_zeit_bis_wartung sentinel -> decoded=None
                if p.key == "wtc_zeit_bis_wartung":
                    val = None
                out[p.key] = DecodedFrame(
                    cm=2, mi=p.mi, mx=p.mx, ox=p.ox, os=p.os, vs=p.vs,
                    raw_hex="0000", raw_int=0, decoded=val,
                )
            return out

    class _MemDB(_FakeDB):
        def upsert_baseline(self, **_kwargs):
            return None

    capi = _SlowCapi()
    db = _MemDB()
    col = TelemetryCollector(capi, db)

    r1, r2, r3 = await asyncio.gather(col.poll_once(), col.poll_once(), col.poll_once())
    assert capi.read_invocations == 1
    assert r1 and r2 and r3
    assert r1["timestamp"] == r2["timestamp"] == r3["timestamp"]
    # MIN-03: wtc_zeit_bis_wartung=None must NOT create phantom W1 alert in AlertManager
    assert "W1" not in col.alert_manager._tracked


def test_min09_schedule_midnight_boundary_and_mid_guard():
    """MIN-09: derive_schedule detects 00:00 day-boundary switches and handles out-of-window segments."""
    # Day 1 (Wed 2026-10-28): ends in komfort (80) at 24:00
    rows = []
    for m in range(24 * 60):
        h, mi = divmod(m, 60)
        st = 80 if h >= 18 else 81
        rows.append((_ts(2026, 10, 28, h, mi), st, 6))
    # Day 2 (Thu 2026-10-29): starts at 00:00 in absenk (82) all morning until 06:00 normal
    for m in range(24 * 60):
        h, mi = divmod(m, 60)
        st = 82 if h < 6 else 81
        rows.append((_ts(2026, 10, 29, h, mi), st, 6))

    # Query at 23:00 on Wed 2026-11-04 (so both 2026-10-28 and 2026-10-29 are observed past days)
    res = derive_schedule("hk1", rows, now_ts=_ts(2026, 11, 4, 23, 0))
    assert res["next_switch"] == {"date": "2026-11-05", "time": "00:00", "level": "absenk"}


