"""Derive the effective Zeitprogramm (time program) from persisted telemetry.

The Weishaupt CanApiJson interface does not expose the switching times, and probing
for them risks locking the WEM-SG (kraiz/hassio-weishaupt#15). The collector already
stores HK1/WW status every poll, so the program the boiler actually runs can be
reconstructed without a single extra bus request. Changes made at the boiler show
up the next time the affected day runs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

WEEKDAY_LABELS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
MINUTES_PER_DAY = 1440
QUANTUM_MIN = 15  # switching resolution at the boiler control panel
MAX_SAMPLE_GAP_S = 300  # longer gaps (outage, restart) are treated as unknown
CARRY_S = 1800  # transient states (WW priority, 255) inherit the previous level
MIN_COVERAGE = 0.9

HK1_LEVELS = {80: "komfort", 81: "normal", 82: "absenk"}
HK1_AUTO_MODES = {6, 7, 8}  # Betriebsart aktuell: Zeitprogramm 1/2/3
WW_LEVELS = {1: "normal", 2: "absenk"}


@dataclass(frozen=True)
class Sample:
    ts: int
    status: int | None
    mode: int | None = None


def _level_for(circuit: str, s: Sample) -> str | None:
    if s.status is None:
        return None
    if circuit == "hk1":
        if s.mode is not None and s.mode not in HK1_AUTO_MODES:
            return "manual"
        return HK1_LEVELS.get(int(s.status))
    return WW_LEVELS.get(int(s.status))


def _minute_grid(circuit: str, samples: list[Sample], tz: ZoneInfo) -> dict[date, list[str | None]]:
    days: dict[date, list[str | None]] = {}
    last_level: str | None = None
    last_level_ts = 0
    for cur, nxt in zip(samples, samples[1:]):
        level = _level_for(circuit, cur)
        if level is None and last_level and cur.ts - last_level_ts <= CARRY_S:
            level = last_level
        elif level is not None:
            last_level, last_level_ts = level, cur.ts
        if level is None or nxt.ts - cur.ts > MAX_SAMPLE_GAP_S:
            continue
        t = cur.ts - cur.ts % 60
        while t < nxt.ts:
            local = datetime.fromtimestamp(t, tz)
            grid = days.setdefault(local.date(), [None] * MINUTES_PER_DAY)
            grid[local.hour * 60 + local.minute] = level
            t += 60
    return days


def _fmt(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _segments(grid: list[str | None]) -> list[dict[str, Any]]:
    """Run-length encode, snap boundaries to 15 min and drop sub-quantum blips."""
    runs: list[list[Any]] = []
    for m, level in enumerate(grid):
        if level is None:
            continue
        if runs and runs[-1][2] == level and runs[-1][1] == m:
            runs[-1][1] = m + 1
        else:
            runs.append([m, m + 1, level])
    merged: list[list[Any]] = []
    for r in runs:
        if merged and (r[1] - r[0] < QUANTUM_MIN or merged[-1][2] == r[2]):
            merged[-1][1] = r[1]
            continue
        merged.append(r)
    out = []
    for i, (start, end, level) in enumerate(merged):
        s = 0 if i == 0 and start < QUANTUM_MIN else round(start / QUANTUM_MIN) * QUANTUM_MIN
        e = MINUTES_PER_DAY if end > MINUTES_PER_DAY - QUANTUM_MIN else round(end / QUANTUM_MIN) * QUANTUM_MIN
        if out and out[-1]["level"] == level:
            out[-1]["end_min"] = e
        elif e > s:
            out.append({"start_min": s, "end_min": e, "level": level})
    for a, b in zip(out, out[1:]):
        a["end_min"] = b["start_min"]  # close gaps from unknown minutes
    for seg in out:
        seg["start"] = _fmt(seg["start_min"])
        seg["end"] = "24:00" if seg["end_min"] == MINUTES_PER_DAY else _fmt(seg["end_min"])
    return out


def _signature(segs: list[dict[str, Any]]) -> tuple:
    return tuple((s["start_min"], s["end_min"], s["level"]) for s in segs)


def derive_schedule(
    circuit: str,
    rows: Iterable[tuple[int, int | None, int | None]],
    now_ts: int,
    tz_name: str = "Europe/Berlin",
) -> dict[str, Any]:
    """rows: (timestamp, status, betriebsart_aktuell) sorted ascending."""
    tz = ZoneInfo(tz_name)
    samples = [Sample(int(ts), st, mode) for ts, st, mode in rows]
    grids = _minute_grid(circuit, samples, tz)
    today = datetime.fromtimestamp(now_ts, tz).date()

    complete: dict[date, list[dict[str, Any]]] = {}
    for d, grid in grids.items():
        if d >= today:
            continue
        known = [lv for lv in grid if lv is not None]
        if len(known) / MINUTES_PER_DAY < MIN_COVERAGE or "manual" in known:
            continue
        complete[d] = _segments(grid)

    # Latest and previous complete observation per weekday
    by_wd: dict[int, list[date]] = {}
    for d in sorted(complete):
        by_wd.setdefault(d.weekday(), []).append(d)

    profile: dict[int, dict[str, Any]] = {}
    for wd, dates in by_wd.items():
        latest = dates[-1]
        prev = dates[-2] if len(dates) > 1 else None
        changed = prev is not None and _signature(complete[prev]) != _signature(complete[latest])
        profile[wd] = {
            "date": latest.isoformat(),
            "segments": complete[latest],
            "source": "observed",
            "changed": changed,
            "previous_segments": complete[prev] if changed else None,
        }

    # Propagate a change seen on one weekday to weekdays that still ran the old plan
    changes = sorted(
        (date.fromisoformat(p["date"]), p) for p in profile.values() if p["changed"]
    )
    for change_date, p in changes:
        old_sig = _signature(p["previous_segments"])
        for wd, other in profile.items():
            if other is p or date.fromisoformat(other["date"]) >= change_date:
                continue
            if _signature(other["segments"]) == old_sig:
                other.update(segments=p["segments"], source="inferred", inferred_from=p["date"])

    # Fill weekdays not yet observed from the latest day of the same group (Mo–Fr / Sa–So)
    for wd in range(7):
        if wd in profile:
            continue
        group = [w for w in profile if (w < 5) == (wd < 5) and profile[w]["source"] != "assumed"]
        pool = group or [w for w in profile if profile[w]["source"] != "assumed"]
        if pool:
            src = max(pool, key=lambda w: profile[w]["date"])
            profile[wd] = {
                "date": None,
                "segments": profile[src]["segments"],
                "source": "assumed",
                "changed": False,
                "assumed_from": profile[src]["date"],
            }

    days = []
    for wd in range(7):
        entry = profile.get(wd, {"date": None, "segments": [], "source": "none", "changed": False})
        days.append({"weekday": wd, "label": WEEKDAY_LABELS[wd], **entry})

    # Today so far (live) and deviation from the expected profile
    now_local = datetime.fromtimestamp(now_ts, tz)
    now_min = now_local.hour * 60 + now_local.minute
    today_grid = grids.get(today)
    today_segments = _segments(today_grid) if today_grid else []
    expected = profile.get(today.weekday(), {}).get("segments", [])
    deviates = False
    for seg in today_segments:
        if seg["level"] == "manual":
            deviates = True
            break
        end_clamped = min(seg["end_min"], now_min)
        if end_clamped <= seg["start_min"]:
            continue
        mid = (seg["start_min"] + end_clamped) // 2
        exp = next((e for e in expected if e["start_min"] <= mid < e["end_min"]), None)
        if exp is not None and exp["level"] != seg["level"] and seg["end_min"] - seg["start_min"] >= 30:
            deviates = True
            break

    next_switch = None
    for offset in range(0, 8):
        d = today + timedelta(days=offset)
        segs = profile.get(d.weekday(), {}).get("segments", [])
        prev_day = d - timedelta(days=1)
        prev_day_segs = profile.get(prev_day.weekday(), {}).get("segments", [])
        for i, seg in enumerate(segs):
            if offset == 0 and seg["start_min"] <= now_min:
                continue
            if i == 0:
                prev_level = prev_day_segs[-1]["level"] if prev_day_segs else None
            else:
                prev_level = segs[i - 1]["level"]
            if prev_level is not None and prev_level != seg["level"]:
                next_switch = {"date": d.isoformat(), "time": seg["start"], "level": seg["level"]}
                break
        if next_switch:
            break

    return {
        "circuit": circuit,
        "timezone": tz_name,
        "generated_at": now_ts,
        "source": "telemetry",
        "quantum_min": QUANTUM_MIN,
        "days": days,
        "today": {
            "date": today.isoformat(),
            "weekday": today.weekday(),
            "now": _fmt(now_min),
            "segments": today_segments,
            "deviates": deviates,
        },
        "next_switch": next_switch,
    }
