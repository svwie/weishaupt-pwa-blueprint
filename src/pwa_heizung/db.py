"""SQLite 3 WAL persistence layer for pwa-heizung."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import copy
from datetime import date, datetime, timedelta, timezone
import csv
import io
import json
import logging
import math
from operator import attrgetter
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from .catalog import PLANT_MASTER_DATA
from .pressure_guard import (
    PRESSURE_OPTIMAL_MIN,
    PRESSURE_TOLERANCE_HIGH_MAX,
    evaluate_water_pressure,
)

logger = logging.getLogger(__name__)

BERLIN_TZ = ZoneInfo("Europe/Berlin")

_GERMAN_MONTH_ABBR: dict[int, str] = {
    1: "Jan.",
    2: "Feb.",
    3: "Mär.",
    4: "Apr.",
    5: "Mai",
    6: "Jun.",
    7: "Jul.",
    8: "Aug.",
    9: "Sep.",
    10: "Okt.",
    11: "Nov.",
    12: "Dez.",
}


def _format_month_label(monat: str) -> str:
    """Format 'YYYY-MM' into a compact German month label such as 'Okt. 2026'."""
    parts = monat.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        abbr = _GERMAN_MONTH_ABBR.get(int(parts[1]))
        if abbr:
            return f"{abbr} {parts[0]}"
    return monat


class EnergyPlateau(NamedTuple):
    """Stable daytime daily-energy counter plateau within a calendar day."""

    hz: float
    ww: float
    ges: float
    count: int
    first_ts: int
    last_ts: int


class _PressurePoint(NamedTuple):
    ts: int
    p: float
    vtemp: float | None
    hk1_vtemp: float | None
    hk1_st: int | None
    ww_st: int | None
    ww_pmp: int | None
    ww_push: int | None


class _PreparedPressure(NamedTuple):
    pts: list[_PressurePoint]
    excluded_indices: set[int]
    sorted_drops: list[dict[str, Any]]

_COUNTER_RETENTION_COLS = frozenset({
    "starts",
    "betriebsstunden",
    "betriebsstunden_ww",
    "waermemenge_kwh",
    "waermemenge_heizen_kwh",
    "waermemenge_ww_kwh",
    "wtc_zeit_bis_wartung",
    "wtc_wartungsintervall",
})
_MAX_INT_RETENTION_COLS = frozenset({
    "flamme",
    "pumpe_leistung",
    "geblaese_rpm",
    "betriebsmodus",
    "ww_push_aktiv",
    "fehlercode",
    "sg_systembetriebsart",
    "sg_fehlerblock_hex",
    "hk1_betriebsart_aktuell",
    "hk1_status",
    "hk1_sowi_umschaltung",
    "ww_status",
    "ww_betriebsart",
    "ww_pumpe",
    "wtc_brennerphase",
    "wtc_betriebsphase",
})


def _accumulate_counter_delta(series: list[float | int | None]) -> float:
    """Sum monotonic counter increments across samples while handling resets cleanly."""
    prev: float | None = None
    total = 0.0
    for raw in series:
        if raw is None:
            continue
        val = float(raw)
        if val < 0:
            continue
        if prev is not None:
            total += (val - prev) if val >= prev else val
        prev = val
    return total


def _berlin_day_midnight_ts(ts: int, hour_cache: dict[int, int]) -> int:
    """Return local Europe/Berlin 00:00 Unix timestamp for `ts`, cached by hour."""
    hour_key = ts // 3600
    cached = hour_cache.get(hour_key)
    if cached is not None:
        return cached
    dt_local = datetime.fromtimestamp(ts, BERLIN_TZ)
    midnight = datetime(dt_local.year, dt_local.month, dt_local.day, tzinfo=BERLIN_TZ)
    res = int(midnight.timestamp())
    hour_cache[hour_key] = res
    return res


def _finite_float(val: Any) -> float | None:
    """Return finite float value or None for None, booleans, non-numeric, or non-finite inputs."""
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def sanitize_audit_text(val: Any, max_len: int = 64) -> str:
    """Normalize audit log fields to single-line scalar text free of HTML angle brackets."""
    if val is None:
        return ""
    if isinstance(val, dict):
        compact = ", ".join(f"{k}={v}" for k, v in val.items())
    else:
        compact = str(val)
    cleaned = "".join(
        ch if (ord(ch) >= 32 and ch not in ("<", ">")) else " "
        for ch in compact
    )
    normalized = " ".join(cleaned.split())
    return normalized[:max_len]


TELEMETRY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("timestamp", "INTEGER PRIMARY KEY"),
    ("vorlauf_temp", "REAL"),
    ("ruecklauf_temp", "REAL"),
    ("hk1_vorlauf_temp", "REAL"),
    ("hk1_vorlauf_soll", "REAL"),
    ("hk1_raum_soll", "REAL"),
    ("hk1_raum_ist", "REAL"),
    ("warmwasser_temp", "REAL"),
    ("warmwasser_soll", "REAL"),
    ("aussen_temp", "REAL"),
    ("abgas_temp", "REAL"),
    ("modulation", "REAL"),
    ("flamme", "INTEGER"),
    ("pumpe_leistung", "REAL"),
    ("volumenstrom_lh", "REAL"),
    ("geblaese_rpm", "INTEGER"),
    ("ionisation_ua", "REAL"),
    ("wasserdruck_bar", "REAL"),
    ("starts", "INTEGER"),
    ("betriebsstunden", "REAL"),
    ("betriebsstunden_ww", "REAL"),
    ("waermemenge_kwh", "REAL"),
    ("waermemenge_heizen_kwh", "REAL"),
    ("waermemenge_ww_kwh", "REAL"),
    ("waermeleistung_kw", "REAL"),
    ("betriebsmodus", "INTEGER"),
    ("ww_push_aktiv", "INTEGER"),
    ("heizkurve_steilheit", "REAL"),
    ("heizkurve_verschiebung", "REAL"),
    ("fehlercode", "INTEGER DEFAULT 0"),
    # Complete CAPI catalog coverage (all 45 registers persisted at every timestamp)
    ("sg_systembetriebsart", "INTEGER"),
    ("sg_waermeanforderung_hz", "REAL"),
    ("sg_waermeanforderung_ww", "REAL"),
    ("sg_fehlerblock_hex", "TEXT"),
    ("hk1_betriebsart_aktuell", "INTEGER"),
    ("hk1_status", "INTEGER"),
    ("hk1_sowi_umschaltung", "INTEGER"),
    ("hk1_raumsoll_komfort", "REAL"),
    ("hk1_raumsoll_normal", "REAL"),
    ("hk1_raumsoll_absenk", "REAL"),
    ("hk1_vorlaufsoll_komfort", "REAL"),
    ("hk1_vorlaufsoll_normal", "REAL"),
    ("hk1_vorlaufsoll_absenk", "REAL"),
    ("ww_status", "INTEGER"),
    ("ww_betriebsart", "INTEGER"),
    ("ww_soll_normal", "REAL"),
    ("ww_soll_absenk", "REAL"),
    ("ww_pumpe", "INTEGER"),
    ("wtc_brennerphase", "INTEGER"),
    ("wtc_vorlaufsoll", "REAL"),
    ("wtc_betriebsphase", "INTEGER"),
    ("wtc_zeit_bis_wartung", "REAL"),
    ("wtc_wartungsintervall", "REAL"),
)

RANGE_CONFIG: dict[str, tuple[int, int]] = {
    # range_key: (window_seconds, bucket_seconds)
    "24h": (86400, 60),
    "day": (86400, 60),
    "7d": (7 * 86400, 300),
    "week": (7 * 86400, 300),
    "30d": (30 * 86400, 1800),
    "month": (30 * 86400, 1800),
    "90d": (90 * 86400, 3600),
    "season": (90 * 86400, 3600),
    "365d": (365 * 86400, 14400),
    "year": (365 * 86400, 14400),
    "all": (20 * 365 * 86400, 86400),
}


class TelemetryDB:
    """Thread-safe / single-process SQLite WAL storage preserving historical WEM tables."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._all_conns: list[sqlite3.Connection] = []
        self._wal_initialized = False
        self._efficiency_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None

    def _harden_db_file_permissions(self) -> None:
        """Ensure SQLite database and WAL/SHM sidecar files are not world- or group-readable."""
        if str(self.db_path) == ":memory:":
            return
        for candidate in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if candidate.exists():
                try:
                    if (candidate.stat().st_mode & 0o077) != 0:
                        os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")
            if not self._wal_initialized:
                with self._conn_lock:
                    if not self._wal_initialized:
                        conn.execute("PRAGMA journal_mode=WAL;")
                        self._wal_initialized = True
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with self._conn_lock:
                self._all_conns.append(conn)
            self._local.conn = conn
            self._harden_db_file_permissions()
        return conn

    def close(self) -> None:
        with self._conn_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        self._local.conn = None

    def init_schema(self) -> None:
        """Create or migrate additive tables without touching waermemenge_monat / waermemenge_jahr."""
        conn = self.connect()
        col_defs = ",\n    ".join(f"{name} {col_type}" for name, col_type in TELEMETRY_COLUMNS)
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS telemetry (
                {col_defs}
            );
            DROP INDEX IF EXISTS idx_telemetry_timestamp;

            CREATE TABLE IF NOT EXISTS parameter_baseline (
                param_key TEXT PRIMARY KEY,
                capi_mi TEXT NOT NULL,
                capi_mx TEXT NOT NULL,
                capi_ox TEXT NOT NULL,
                capi_os TEXT NOT NULL,
                capi_vs TEXT NOT NULL,
                initial_raw_hex TEXT NOT NULL,
                initial_decoded REAL,
                last_raw_hex TEXT NOT NULL,
                last_decoded REAL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS control_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp INTEGER NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                param_key TEXT NOT NULL,
                old_value TEXT,
                requested_value TEXT NOT NULL,
                verified_value TEXT,
                status TEXT NOT NULL,
                latency_ms INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_control_audit_ts ON control_audit(timestamp DESC);

            CREATE TABLE IF NOT EXISTS waermemenge_tag (
                datum TEXT NOT NULL,
                kategorie TEXT NOT NULL,
                kwh REAL NOT NULL,
                updated_at INTEGER,
                PRIMARY KEY (datum, kategorie)
            );
            CREATE INDEX IF NOT EXISTS idx_waermemenge_tag_datum ON waermemenge_tag(datum DESC);

            CREATE TABLE IF NOT EXISTS waermemenge_monat (
                monat TEXT NOT NULL,
                kategorie TEXT NOT NULL,
                datum TEXT,
                kwh REAL NOT NULL,
                PRIMARY KEY (monat, kategorie)
            );

            CREATE TABLE IF NOT EXISTS waermemenge_jahr (
                jahr TEXT NOT NULL,
                kategorie TEXT NOT NULL,
                datum TEXT,
                kwh REAL NOT NULL,
                PRIMARY KEY (jahr, kategorie)
            );

            CREATE TABLE IF NOT EXISTS alert_acknowledgements (
                code TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS push_subscriptions (
                device_id TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                user_agent TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS system_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp INTEGER NOT NULL,
                event_type TEXT NOT NULL DEFAULT 'maintenance',
                note TEXT NOT NULL,
                water_meta TEXT,
                pressure_bar REAL,
                fan_rpm REAL,
                operating_hours REAL,
                starts INTEGER,
                actor TEXT NOT NULL DEFAULT 'household'
            );
            CREATE INDEX IF NOT EXISTS idx_system_events_ts ON system_events(timestamp DESC);
            """
        )
        # Ensure any newly added columns exist if telemetry table was created earlier
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(telemetry);").fetchall()
        }
        for col_name, col_type in TELEMETRY_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE telemetry ADD COLUMN {col_name} {col_type};")

        for tbl in ("waermemenge_monat", "waermemenge_jahr"):
            tbl_cols = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({tbl});").fetchall()
            }
            if "datum" not in tbl_cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN datum TEXT;")

        # SEC-04: Scrub any legacy HTML/control characters in control_audit rows
        dirty_rows = conn.execute(
            """
            SELECT id, actor, action, param_key, old_value, requested_value, verified_value, status
            FROM control_audit
            WHERE actor LIKE '%<%' OR actor LIKE '%>%'
               OR requested_value LIKE '%<%' OR requested_value LIKE '%>%'
               OR LENGTH(requested_value) > 64;
            """
        ).fetchall()
        for dr in dirty_rows:
            conn.execute(
                """
                UPDATE control_audit
                SET actor = ?,
                    action = ?,
                    param_key = ?,
                    old_value = ?,
                    requested_value = ?,
                    verified_value = ?,
                    status = ?
                WHERE id = ?;
                """,
                (
                    sanitize_audit_text(dr["actor"], 64) or "unknown",
                    sanitize_audit_text(dr["action"], 32) or "unknown",
                    sanitize_audit_text(dr["param_key"], 64) or "unknown",
                    sanitize_audit_text(dr["old_value"], 64) if dr["old_value"] is not None else None,
                    sanitize_audit_text(dr["requested_value"], 64),
                    sanitize_audit_text(dr["verified_value"], 64) if dr["verified_value"] is not None else None,
                    sanitize_audit_text(dr["status"], 32) or "unknown",
                    int(dr["id"]),
                ),
            )

        conn.commit()
        self._harden_db_file_permissions()
        self.import_wem_csv_exports()

    def import_wem_csv_exports(self, data_dir: Path | str | None = None) -> dict[str, int]:
        """Idempotently import all datapoints from WEM CSV exports and backfill daily energy."""
        conn = self.connect()
        folder = Path(data_dir) if data_dir is not None else self.db_path.parent
        imported_months = 0
        imported_years = 0
        imported_days = 0

        monate_csv = folder / "waermemengen_monate.csv"
        if monate_csv.is_file():
            with monate_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    monat = (row.get("monat") or "").strip()
                    kat = (row.get("kategorie") or "").strip()
                    datum = (row.get("datum") or f"{monat}-01").strip()
                    kwh_raw = (row.get("kwh") or "").strip().replace(",", ".")
                    if monat and kat and kwh_raw:
                        conn.execute(
                            """
                            INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(monat, kategorie) DO UPDATE SET
                                datum = excluded.datum,
                                kwh = MAX(waermemenge_monat.kwh, excluded.kwh);
                            """,
                            (monat, kat, datum, float(kwh_raw)),
                        )
                        imported_months += 1

        jahre_csv = folder / "waermemengen_jahre.csv"
        if jahre_csv.is_file():
            with jahre_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    jahr = (row.get("jahr") or "").strip()
                    kat = (row.get("kategorie") or "").strip()
                    datum = (row.get("datum") or f"{jahr}-01-01").strip()
                    kwh_raw = (row.get("kwh") or "").strip().replace(",", ".")
                    if jahr and kat and kwh_raw:
                        conn.execute(
                            """
                            INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(jahr, kategorie) DO UPDATE SET
                                datum = excluded.datum,
                                kwh = MAX(waermemenge_jahr.kwh, excluded.kwh);
                            """,
                            (jahr, kat, datum, float(kwh_raw)),
                        )
                        imported_years += 1

        tage_csv = folder / "waermemengen_tage.csv"
        if tage_csv.is_file():
            with tage_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    datum = (row.get("datum") or row.get("tag") or "").strip()
                    kat = (row.get("kategorie") or "").strip()
                    kwh_raw = (row.get("kwh") or "").strip().replace(",", ".")
                    if datum and kat and kwh_raw:
                        conn.execute(
                            """
                            INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(datum, kategorie) DO UPDATE SET
                                kwh = MAX(waermemenge_tag.kwh, excluded.kwh),
                                updated_at = excluded.updated_at;
                            """,
                            (datum, kat, float(kwh_raw), int(time.time())),
                        )
                        imported_days += 1

        dlog_csv = folder / "DLOG_ACT.CSV"
        if dlog_csv.is_file():
            imported_days += self.import_dlog_csv_text(
                dlog_csv.read_text(encoding="latin1", errors="replace")
            )

        # Backfill and repair waermemenge_tag from existing telemetry rows:
        # 1. Identify all calendar days (poll_day in Europe/Berlin) within the stable daytime
        #    window (00:15:00 <= local < 22:45:00), retaining 0.0 boot samples as reset markers.
        # 2. Extract non-reverting plateaus [P_0, P_1, ..., P_m] per calendar day:
        #    - P_0 belongs to Vortag (datum = poll_day - 1 day),
        #    - P_1..P_m are intra-day reset flushes belonging to poll_day itself.
        # 3. Combine intra_day_partials[D] + P_0[D + 1] with VPT daily-integral plausibility
        #    validation, preserve midnight-corruption repair, and roll up to month/year.
        telem_rows = conn.execute(
            """
            SELECT
                timestamp,
                waermemenge_heizen_kwh,
                waermemenge_ww_kwh,
                waermemenge_kwh
            FROM telemetry
            WHERE waermemenge_kwh IS NOT NULL
            ORDER BY timestamp ASC;
            """
        ).fetchall()

        stable_rows_by_poll_day: dict[str, list[tuple[int, float, float, float]]] = {}
        midnight_samples_by_poll_day: dict[str, set[tuple[float, float, float]]] = {}
        for r in telem_rows:
            ts = int(r["timestamp"])
            dt = datetime.fromtimestamp(ts, tz=BERLIN_TZ)
            in_midnight_window = self._is_in_midnight_rollover_window(dt)
            poll_day = dt.strftime("%Y-%m-%d")
            hz = round(float(r["waermemenge_heizen_kwh"] or 0.0), 2)
            ww = round(float(r["waermemenge_ww_kwh"] or 0.0), 2)
            ges = round(float(r["waermemenge_kwh"] or 0.0), 2)
            if in_midnight_window:
                if ges > 0.0 or hz > 0.0 or ww > 0.0:
                    midnight_samples_by_poll_day.setdefault(poll_day, set()).add((hz, ww, ges))
                continue
            stable_rows_by_poll_day.setdefault(poll_day, []).append((ts, hz, ww, ges))

        intra_day_partials: dict[str, list[EnergyPlateau]] = {}
        vortag_rollover_by_day: dict[str, EnergyPlateau] = {}
        all_target_days: set[str] = set()

        for poll_day in sorted(stable_rows_by_poll_day.keys()):
            plateaus = self._extract_stable_day_plateaus(stable_rows_by_poll_day[poll_day])
            if not plateaus:
                continue
            p0 = plateaus[0]
            vortag_datum = (
                datetime.strptime(poll_day, "%Y-%m-%d") - timedelta(days=1)
            ).strftime("%Y-%m-%d")
            vortag_rollover_by_day[vortag_datum] = p0
            all_target_days.add(vortag_datum)
            if len(plateaus) > 1:
                intra_day_partials[poll_day] = plateaus[1:]
                all_target_days.add(poll_day)

        # Baseline monthly totals from CSV before daily rollup recalculation
        csv_month_baseline: dict[tuple[str, str], float] = {}
        if monate_csv.is_file():
            with monate_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    monat = (row.get("monat") or "").strip()
                    kat = (row.get("kategorie") or "").strip()
                    kwh_raw = (row.get("kwh") or "").strip().replace(",", ".")
                    if monat and kat and kwh_raw:
                        csv_month_baseline[(monat, kat)] = float(kwh_raw)

        csv_year_baseline: dict[tuple[str, str], float] = {}
        if jahre_csv.is_file():
            with jahre_csv.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                for row in reader:
                    jahr = (row.get("jahr") or "").strip()
                    kat = (row.get("kategorie") or "").strip()
                    kwh_raw = (row.get("kwh") or "").strip().replace(",", ".")
                    if jahr and kat and kwh_raw:
                        csv_year_baseline[(jahr, kat)] = float(kwh_raw)

        affected_months: set[str] = set()
        affected_years: set[str] = set()
        repaired_month_excess: dict[tuple[str, str], float] = {}
        repaired_year_excess: dict[tuple[str, str], float] = {}

        for datum in sorted(all_target_days):
            dt_datum = datetime.strptime(datum, "%Y-%m-%d")
            next_day = (dt_datum + timedelta(days=1)).strftime("%Y-%m-%d")
            monat = dt_datum.strftime("%Y-%m")
            jahr = dt_datum.strftime("%Y")
            affected_months.add(monat)
            affected_years.add(jahr)

            partials = intra_day_partials.get(datum, [])
            p0_next = vortag_rollover_by_day.get(datum)
            if partials:
                hz, ww, ges = self._compute_repaired_day_energy(conn, datum, partials, p0_next)
                last_ts = p0_next.last_ts if p0_next is not None else partials[-1].last_ts
            elif p0_next is not None:
                hz, ww, ges = p0_next.hz, p0_next.ww, p0_next.ges
                last_ts = p0_next.last_ts
            else:
                continue

            md_samples = midnight_samples_by_poll_day.get(next_day)
            for idx, (kat, val) in enumerate((("Heizung", hz), ("Warmwasser", ww), ("Gesamt", ges))):
                new_val = round(val, 2)
                existing_tag = conn.execute(
                    "SELECT kwh FROM waermemenge_tag WHERE datum = ? AND kategorie = ?;",
                    (datum, kat),
                ).fetchone()
                if existing_tag is not None:
                    existing_kwh = float(existing_tag[0] or 0.0)
                    is_midnight_corrupted = (
                        bool(md_samples)
                        and existing_kwh > new_val + 0.01
                        and any(abs(existing_kwh - mv[idx]) <= 0.01 for mv in md_samples)
                    )
                    if is_midnight_corrupted:
                        final_val = new_val
                        excess = existing_kwh - new_val
                        repaired_month_excess[(monat, kat)] = (
                            repaired_month_excess.get((monat, kat), 0.0) + excess
                        )
                        repaired_year_excess[(jahr, kat)] = (
                            repaired_year_excess.get((jahr, kat), 0.0) + excess
                        )
                    else:
                        final_val = max(existing_kwh, new_val)
                else:
                    final_val = new_val

                conn.execute(
                    """
                    INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(datum, kategorie) DO UPDATE SET
                        kwh = excluded.kwh,
                        updated_at = excluded.updated_at;
                    """,
                    (datum, kat, round(final_val, 2), last_ts),
                )

        for monat in sorted(affected_months):
            for kat in ("Heizung", "Warmwasser", "Gesamt"):
                sum_row = conn.execute(
                    "SELECT COALESCE(SUM(kwh), 0.0) FROM waermemenge_tag WHERE datum LIKE ? AND kategorie = ?;",
                    (f"{monat}-%", kat),
                ).fetchone()
                month_daily_sum = round(float(sum_row[0]), 2) if sum_row else 0.0
                base_val = csv_month_baseline.get((monat, kat), 0.0)
                recalc_month_kwh = round(max(base_val, month_daily_sum), 2)
                excess = repaired_month_excess.get((monat, kat), 0.0)
                existing_mon = conn.execute(
                    "SELECT kwh FROM waermemenge_monat WHERE monat = ? AND kategorie = ?;",
                    (monat, kat),
                ).fetchone()
                if existing_mon is not None:
                    existing_mon_kwh = float(existing_mon[0] or 0.0)
                    if excess > 0.0:
                        recalc_month_kwh = round(
                            max(recalc_month_kwh, existing_mon_kwh - excess), 2
                        )
                    else:
                        recalc_month_kwh = round(max(existing_mon_kwh, recalc_month_kwh), 2)
                conn.execute(
                    """
                    INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(monat, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_monat.datum, excluded.datum),
                        kwh = excluded.kwh;
                    """,
                    (monat, kat, f"{monat}-01", recalc_month_kwh),
                )

        for jahr in sorted(affected_years):
            for kat in ("Heizung", "Warmwasser", "Gesamt"):
                year_row = conn.execute(
                    "SELECT COALESCE(SUM(kwh), 0.0) FROM waermemenge_monat WHERE monat LIKE ? AND kategorie = ?;",
                    (f"{jahr}-%", kat),
                ).fetchone()
                year_monthly_sum = round(float(year_row[0]), 2) if year_row else 0.0
                base_year_val = csv_year_baseline.get((jahr, kat), 0.0)
                recalc_year_kwh = round(max(base_year_val, year_monthly_sum), 2)
                excess = repaired_year_excess.get((jahr, kat), 0.0)
                existing_yr = conn.execute(
                    "SELECT kwh FROM waermemenge_jahr WHERE jahr = ? AND kategorie = ?;",
                    (jahr, kat),
                ).fetchone()
                if existing_yr is not None:
                    existing_yr_kwh = float(existing_yr[0] or 0.0)
                    if excess > 0.0:
                        recalc_year_kwh = round(
                            max(recalc_year_kwh, existing_yr_kwh - excess), 2
                        )
                    else:
                        recalc_year_kwh = round(max(existing_yr_kwh, recalc_year_kwh), 2)
                conn.execute(
                    """
                    INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(jahr, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_jahr.datum, excluded.datum),
                        kwh = excluded.kwh;
                    """,
                    (jahr, kat, f"{jahr}-01-01", recalc_year_kwh),
                )

        conn.commit()
        return {
            "imported_months": imported_months,
            "imported_years": imported_years,
            "imported_days": imported_days,
        }

    @staticmethod
    def _extract_stable_day_plateaus(rows: Sequence[Any]) -> list[EnergyPlateau]:
        """Group stable daytime energy counters into plateaus, filtering 1-poll bus glitches."""
        raw_runs: list[EnergyPlateau] = []
        for r in rows:
            if isinstance(r, (tuple, list)):
                ts = int(r[0])
                hz = round(float(r[1] or 0.0), 2)
                ww = round(float(r[2] or 0.0), 2)
                ges_raw = r[3]
            else:
                ts = int(r["timestamp"])
                hz = round(float(r["waermemenge_heizen_kwh"] or 0.0), 2)
                ww = round(float(r["waermemenge_ww_kwh"] or 0.0), 2)
                ges_raw = r["waermemenge_kwh"]
            if ges_raw is None:
                continue
            ges = round(float(ges_raw), 2)
            if ges < 0.0:
                continue
            if raw_runs and (raw_runs[-1].hz, raw_runs[-1].ww, raw_runs[-1].ges) == (hz, ww, ges):
                prev = raw_runs[-1]
                raw_runs[-1] = EnergyPlateau(
                    prev.hz, prev.ww, prev.ges, prev.count + 1, prev.first_ts, ts
                )
            else:
                raw_runs.append(EnergyPlateau(hz, ww, ges, 1, ts, ts))

        if not raw_runs:
            return []

        # Glitch filter: drop any isolated 1-poll run where prev == next != curr and merge neighbors
        changed = True
        runs = raw_runs
        while changed and len(runs) >= 3:
            changed = False
            filtered: list[EnergyPlateau] = []
            idx = 0
            while idx < len(runs):
                if (
                    0 < idx < len(runs) - 1
                    and runs[idx].count == 1
                    and (runs[idx - 1].hz, runs[idx - 1].ww, runs[idx - 1].ges)
                    == (runs[idx + 1].hz, runs[idx + 1].ww, runs[idx + 1].ges)
                    and (runs[idx].hz, runs[idx].ww, runs[idx].ges)
                    != (runs[idx - 1].hz, runs[idx - 1].ww, runs[idx - 1].ges)
                ):
                    prev_r = filtered.pop()
                    next_r = runs[idx + 1]
                    filtered.append(
                        EnergyPlateau(
                            prev_r.hz,
                            prev_r.ww,
                            prev_r.ges,
                            prev_r.count + next_r.count,
                            prev_r.first_ts,
                            next_r.last_ts,
                        )
                    )
                    idx += 2
                    changed = True
                else:
                    filtered.append(runs[idx])
                    idx += 1
            runs = filtered

        plateaus: list[EnergyPlateau] = []
        saw_reset_marker = False
        for run in runs:
            if run.ges <= 0.0:
                saw_reset_marker = True
                continue
            if not plateaus:
                plateaus.append(run)
                saw_reset_marker = False
                continue
            prev = plateaus[-1]
            is_drop = run.ges < prev.ges - 0.01
            is_boot_reset = saw_reset_marker and (
                (run.hz, run.ww, run.ges) != (prev.hz, prev.ww, prev.ges)
                or (run.first_ts - prev.last_ts) > 300
            )
            if is_drop or is_boot_reset:
                plateaus.append(run)
            else:
                plateaus[-1] = EnergyPlateau(
                    round(max(prev.hz, run.hz), 2),
                    round(max(prev.ww, run.ww), 2),
                    round(max(prev.ges, run.ges), 2),
                    prev.count + run.count,
                    prev.first_ts,
                    run.last_ts,
                )
            saw_reset_marker = False

        return plateaus

    @staticmethod
    def _compute_day_vpt_integral_kwh(conn: sqlite3.Connection, datum: str) -> float | None:
        """Compute physical daily heat integral (sum P_VPT * dt) for local Europe/Berlin day."""
        dt_day = datetime.strptime(datum, "%Y-%m-%d")
        day_start = int(datetime(dt_day.year, dt_day.month, dt_day.day, tzinfo=BERLIN_TZ).timestamp())
        dt_next = dt_day + timedelta(days=1)
        day_end = int(datetime(dt_next.year, dt_next.month, dt_next.day, tzinfo=BERLIN_TZ).timestamp())
        rows = conn.execute(
            """
            SELECT timestamp, waermeleistung_kw, flamme, modulation
            FROM telemetry
            WHERE timestamp >= ? AND timestamp < ?
            ORDER BY timestamp ASC;
            """,
            (day_start, day_end),
        ).fetchall()
        if not rows or not any(r["waermeleistung_kw"] is not None for r in rows):
            return None

        acc = 0.0
        for i, r in enumerate(rows):
            if i < len(rows) - 1:
                gap_s = max(0, min(int(rows[i + 1]["timestamp"]) - int(r["timestamp"]), 300))
            else:
                gap_s = 60
            dt_h = gap_s / 3600.0
            kw_raw = r["waermeleistung_kw"]
            has_active_power = (
                kw_raw is not None
                and float(kw_raw) > 0.0
                and (
                    r["flamme"] == 1
                    or (r["modulation"] is not None and float(r["modulation"]) > 0.0)
                    or (r["flamme"] is None and float(kw_raw) >= 0.5)
                )
            )
            if has_active_power:
                acc += float(kw_raw) * dt_h
        return round(acc, 2)

    def _compute_repaired_day_energy(
        self,
        conn: sqlite3.Connection,
        datum: str,
        partials: list[EnergyPlateau],
        p0_next: EnergyPlateau | None,
        *,
        log_repair: bool = True,
    ) -> tuple[float, float, float]:
        """Sum intra-day reset partials and Vortag rollover with VPT integral plausibility guard."""
        parts = list(partials)
        if p0_next is not None:
            parts.append(p0_next)
        sum_hz = round(sum(p.hz for p in parts), 2)
        sum_ww = round(sum(p.ww for p in parts), 2)
        sum_ges = round(sum(p.ges for p in parts), 2)

        integral_kwh = self._compute_day_vpt_integral_kwh(conn, datum)
        if (
            integral_kwh is not None
            and integral_kwh > 1.0
            and sum_ges > 1.6 * integral_kwh
            and (sum_ges - integral_kwh) > 20.0
        ):
            plausible = [
                p
                for p in parts
                if not (p.ges > 1.6 * integral_kwh and (p.ges - integral_kwh) > 20.0)
            ]
            if p0_next is not None and p0_next in plausible:
                chosen = p0_next
            elif plausible:
                chosen = max(plausible, key=lambda p: p.ges)
            elif p0_next is not None:
                chosen = p0_next
            else:
                chosen = max(parts, key=lambda p: p.ges)
            sum_hz, sum_ww, sum_ges = round(chosen.hz, 2), round(chosen.ww, 2), round(chosen.ges, 2)

        if log_repair:
            logger.info(
                "intra-day WEM reset repaired: datum=%s, parts=%s, total=%.2f kWh, integral=%s kWh",
                datum,
                [round(p.ges, 2) for p in parts],
                sum_ges,
                f"{integral_kwh:.2f}" if integral_kwh is not None else "n/a",
            )
        return sum_hz, sum_ww, sum_ges

    @staticmethod
    def _rollup_month_year_conn(
        conn: sqlite3.Connection,
        monat: str,
        jahr: str,
        repaired_excess_by_kat: Mapping[str, float] | None = None,
    ) -> None:
        """Roll up daily waermemenge_tag sums into waermemenge_monat and waermemenge_jahr."""
        for kat in ("Heizung", "Warmwasser", "Gesamt"):
            excess = float((repaired_excess_by_kat or {}).get(kat, 0.0))
            sum_row = conn.execute(
                "SELECT COALESCE(SUM(kwh), 0.0) FROM waermemenge_tag WHERE datum LIKE ? AND kategorie = ?;",
                (f"{monat}-%", kat),
            ).fetchone()
            month_daily_sum = round(float(sum_row[0]), 2) if sum_row else 0.0
            if excess > 0.0:
                existing_mon = conn.execute(
                    "SELECT kwh FROM waermemenge_monat WHERE monat = ? AND kategorie = ?;",
                    (monat, kat),
                ).fetchone()
                existing_mon_kwh = float(existing_mon[0] or 0.0) if existing_mon is not None else 0.0
                recalc_month_kwh = round(max(month_daily_sum, existing_mon_kwh - excess), 2)
                conn.execute(
                    """
                    INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(monat, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_monat.datum, excluded.datum),
                        kwh = excluded.kwh;
                    """,
                    (monat, kat, f"{monat}-01", recalc_month_kwh),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO waermemenge_monat (monat, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(monat, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_monat.datum, excluded.datum),
                        kwh = MAX(waermemenge_monat.kwh, excluded.kwh);
                    """,
                    (monat, kat, f"{monat}-01", month_daily_sum),
                )

            year_row = conn.execute(
                "SELECT COALESCE(SUM(kwh), 0.0) FROM waermemenge_monat WHERE monat LIKE ? AND kategorie = ?;",
                (f"{jahr}-%", kat),
            ).fetchone()
            year_monthly_sum = round(float(year_row[0]), 2) if year_row else 0.0
            if excess > 0.0:
                existing_yr = conn.execute(
                    "SELECT kwh FROM waermemenge_jahr WHERE jahr = ? AND kategorie = ?;",
                    (jahr, kat),
                ).fetchone()
                existing_yr_kwh = float(existing_yr[0] or 0.0) if existing_yr is not None else 0.0
                recalc_year_kwh = round(max(year_monthly_sum, existing_yr_kwh - excess), 2)
                conn.execute(
                    """
                    INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(jahr, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_jahr.datum, excluded.datum),
                        kwh = excluded.kwh;
                    """,
                    (jahr, kat, f"{jahr}-01-01", recalc_year_kwh),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO waermemenge_jahr (jahr, kategorie, datum, kwh)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(jahr, kategorie) DO UPDATE SET
                        datum = COALESCE(waermemenge_jahr.datum, excluded.datum),
                        kwh = MAX(waermemenge_jahr.kwh, excluded.kwh);
                    """,
                    (jahr, kat, f"{jahr}-01-01", year_monthly_sum),
                )

    def import_dlog_csv_text(self, csv_text: str) -> int:
        """Parse Weishaupt /sd/DLOG_ACT.CSV format (DP01=2628 Gesamt, DP02=2626 Heizen, DP03=2627 WW)."""
        conn = self.connect()
        now_ts = int(time.time())
        by_date: dict[str, tuple[float, float, float]] = {}
        in_data = False
        for raw_line in csv_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("Date;Value"):
                in_data = True
                continue
            if not in_data:
                continue
            parts = [p.strip() for p in line.split(";")]
            if len(parts) < 4:
                continue
            dt_part = parts[0].split(" ")[0]
            d_tokens = dt_part.split(".")
            if len(d_tokens) != 3:
                continue
            dd, mm, yy = d_tokens
            yyyy = f"20{yy}" if len(yy) == 2 else yy
            iso_date = f"{yyyy}-{mm.zfill(2)}-{dd.zfill(2)}"
            try:
                gesamt = float(parts[1].replace(",", "."))
                heizen = float(parts[2].replace(",", "."))
                ww = float(parts[3].replace(",", "."))
                prev = by_date.get(iso_date, (0.0, 0.0, 0.0))
                by_date[iso_date] = (
                    max(prev[0], gesamt),
                    max(prev[1], heizen),
                    max(prev[2], ww),
                )
            except ValueError:
                continue

        count = 0
        for iso_date, (gesamt, heizen, ww) in by_date.items():
            for kat, val in (("Gesamt", gesamt), ("Heizung", heizen), ("Warmwasser", ww)):
                conn.execute(
                    """
                    INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(datum, kategorie) DO UPDATE SET
                        kwh = MAX(waermemenge_tag.kwh, excluded.kwh),
                        updated_at = excluded.updated_at;
                    """,
                    (iso_date, kat, round(val, 2), now_ts),
                )
                count += 1
        conn.commit()
        return count

    @staticmethod
    def _is_in_midnight_rollover_window(dt_local: datetime) -> bool:
        """Return True during the Berlin-local midnight rollover transition window (22:45..00:14)."""
        return (
            (dt_local.hour == 0 and dt_local.minute < 15)
            or (dt_local.hour == 22 and dt_local.minute >= 45)
            or dt_local.hour == 23
        )

    @staticmethod
    def _day_stable_window_bounds(dt_local: datetime) -> tuple[int, int]:
        start_ts = int(
            datetime(dt_local.year, dt_local.month, dt_local.day, 0, 15, 0, tzinfo=BERLIN_TZ).timestamp()
        )
        end_ts = int(
            datetime(dt_local.year, dt_local.month, dt_local.day, 22, 45, 0, tzinfo=BERLIN_TZ).timestamp()
        )
        return start_ts, end_ts

    @classmethod
    def _collect_midnight_samples_for_poll_day(
        cls,
        conn: sqlite3.Connection,
        dt_poll_local: datetime,
    ) -> list[tuple[float, float, float]]:
        """Return observed (hz, ww, ges) tuples inside the midnight rollover window for a local poll day."""
        day_start = int(
            datetime(
                dt_poll_local.year, dt_poll_local.month, dt_poll_local.day, tzinfo=BERLIN_TZ
            ).timestamp()
        )
        next_date = dt_poll_local.date() + timedelta(days=1)
        day_end = int(
            datetime(next_date.year, next_date.month, next_date.day, tzinfo=BERLIN_TZ).timestamp()
        )
        stable_start, stable_end = cls._day_stable_window_bounds(dt_poll_local)
        rows = conn.execute(
            """
            SELECT waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh
            FROM telemetry
            WHERE ((timestamp >= ? AND timestamp < ?) OR (timestamp >= ? AND timestamp < ?))
              AND waermemenge_kwh IS NOT NULL;
            """,
            (day_start, stable_start, stable_end, day_end),
        ).fetchall()
        samples: set[tuple[float, float, float]] = set()
        for r in rows:
            hz = round(float(r["waermemenge_heizen_kwh"] or 0.0), 2)
            ww = round(float(r["waermemenge_ww_kwh"] or 0.0), 2)
            ges = round(float(r["waermemenge_kwh"] or 0.0), 2)
            if ges > 0.0 or hz > 0.0 or ww > 0.0:
                samples.add((hz, ww, ges))
        return list(samples)

    @classmethod
    def _extract_stable_metric_from_poll_samples(
        cls,
        samples: Sequence[tuple[int, float]],
        poll_date: date,
    ) -> float | None:
        """Deduplicate a Vortag energy metric over a Berlin-local poll day's stable window (00:15..22:45)."""
        if not samples:
            return None
        pd_dt = datetime(poll_date.year, poll_date.month, poll_date.day, tzinfo=BERLIN_TZ)
        stable_start, stable_end = cls._day_stable_window_bounds(pd_dt)
        stable_samples = [s for s in samples if stable_start <= s[0] < stable_end]
        if not stable_samples:
            return None
        plateaus = cls._extract_stable_day_plateaus(
            [(ts_s, 0.0, 0.0, val_s) for ts_s, val_s in stable_samples]
        )
        return round(plateaus[0].ges, 2) if plateaus else 0.0

    def _persist_day_energy_with_midnight_repair_conn(
        self,
        conn: sqlite3.Connection,
        datum: str,
        monat: str,
        jahr: str,
        hz: float,
        ww: float,
        ges: float,
        timestamp: int,
        dt_poll_local: datetime | None,
    ) -> None:
        """Persist Vortag energy to waermemenge_tag, self-healing prior midnight-overhang corruption."""
        md_samples: list[tuple[float, float, float]] | None = None
        repaired_excess: dict[str, float] = {}
        for idx, (kat, val) in enumerate((("Heizung", hz), ("Warmwasser", ww), ("Gesamt", ges))):
            new_val = round(val, 2)
            existing_tag = conn.execute(
                "SELECT kwh FROM waermemenge_tag WHERE datum = ? AND kategorie = ?;",
                (datum, kat),
            ).fetchone()
            if existing_tag is not None:
                existing_kwh = round(float(existing_tag[0] or 0.0), 2)
                if existing_kwh > new_val + 0.01 and dt_poll_local is not None:
                    if md_samples is None:
                        md_samples = self._collect_midnight_samples_for_poll_day(conn, dt_poll_local)
                    is_midnight_corrupted = bool(md_samples) and any(
                        abs(existing_kwh - mv[idx]) <= 0.01 for mv in md_samples
                    )
                    if is_midnight_corrupted:
                        final_val = new_val
                        repaired_excess[kat] = round(existing_kwh - new_val, 2)
                    else:
                        final_val = existing_kwh
                else:
                    final_val = max(existing_kwh, new_val)
            else:
                final_val = new_val

            conn.execute(
                """
                INSERT INTO waermemenge_tag (datum, kategorie, kwh, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(datum, kategorie) DO UPDATE SET
                    kwh = excluded.kwh,
                    updated_at = excluded.updated_at;
                """,
                (datum, kat, round(final_val, 2), timestamp),
            )

        self._rollup_month_year_conn(
            conn,
            monat,
            jahr,
            repaired_excess_by_kat=repaired_excess if repaired_excess else None,
        )

    def _upsert_daily_energy_conn(
        self,
        conn: sqlite3.Connection,
        timestamp: int,
        heizen_kwh: float | None,
        ww_kwh: float | None,
        gesamt_kwh: float | None,
        allow_midnight_window: bool = False,
    ) -> None:
        if heizen_kwh is None and ww_kwh is None and gesamt_kwh is None:
            return
        dt = datetime.fromtimestamp(timestamp, tz=BERLIN_TZ)
        # Weishaupt registers 2626..2628 provide completed heat output of the previous day (Vortag)
        dt_target = dt - timedelta(days=1)
        datum = dt_target.strftime("%Y-%m-%d")
        monat = dt_target.strftime("%Y-%m")
        jahr = dt_target.strftime("%Y")

        # Midnight protection zone: unconditionally ignore polls in the boiler rollover transition
        # window (22:45..23:59 and 00:00..00:14 Europe/Berlin) unless allow_midnight_window is True.
        # Writing an unstabilized 00:00 poll before WTC rollover would otherwise poison datum with
        # the previous day's higher total and block smaller true values via MAX().
        in_midnight_window = self._is_in_midnight_rollover_window(dt)
        if in_midnight_window and not allow_midnight_window:
            return

        hz = float(heizen_kwh) if heizen_kwh is not None else 0.0
        ww = float(ww_kwh) if ww_kwh is not None else 0.0
        ges = float(gesamt_kwh) if gesamt_kwh is not None else round(hz + ww, 2)

        if not in_midnight_window:
            poll_win_start, poll_win_end = self._day_stable_window_bounds(dt)
            prev_win_start, prev_win_end = self._day_stable_window_bounds(dt_target)
            mm_poll = conn.execute(
                """
                SELECT MIN(waermemenge_kwh), MAX(waermemenge_kwh)
                FROM telemetry
                WHERE timestamp >= ? AND timestamp < ? AND waermemenge_kwh IS NOT NULL;
                """,
                (poll_win_start, poll_win_end),
            ).fetchone()
            mm_prev = conn.execute(
                """
                SELECT MIN(waermemenge_kwh), MAX(waermemenge_kwh)
                FROM telemetry
                WHERE timestamp >= ? AND timestamp < ? AND waermemenge_kwh IS NOT NULL;
                """,
                (prev_win_start, prev_win_end),
            ).fetchone()

            poll_has_reset = bool(
                mm_poll is not None
                and mm_poll[0] is not None
                and (
                    abs(float(mm_poll[1]) - float(mm_poll[0])) > 0.01
                    or float(mm_poll[0]) <= 0.0
                )
            )
            prev_has_reset = bool(
                mm_prev is not None
                and mm_prev[0] is not None
                and (
                    abs(float(mm_prev[1]) - float(mm_prev[0])) > 0.01
                    or float(mm_prev[0]) <= 0.0
                )
            )

            if poll_has_reset or prev_has_reset:
                poll_rows = conn.execute(
                    """
                    SELECT timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh
                    FROM telemetry
                    WHERE timestamp >= ? AND timestamp < ? AND waermemenge_kwh IS NOT NULL
                    ORDER BY timestamp ASC;
                    """,
                    (poll_win_start, poll_win_end),
                ).fetchall()
                poll_plateaus = self._extract_stable_day_plateaus(poll_rows)
                p0_poll = poll_plateaus[0] if poll_plateaus else None

                prev_partials: list[EnergyPlateau] = []
                if prev_has_reset:
                    prev_rows = conn.execute(
                        """
                        SELECT timestamp, waermemenge_heizen_kwh, waermemenge_ww_kwh, waermemenge_kwh
                        FROM telemetry
                        WHERE timestamp >= ? AND timestamp < ? AND waermemenge_kwh IS NOT NULL
                        ORDER BY timestamp ASC;
                        """,
                        (prev_win_start, prev_win_end),
                    ).fetchall()
                    prev_plateaus = self._extract_stable_day_plateaus(prev_rows)
                    if len(prev_plateaus) > 1:
                        prev_partials = prev_plateaus[1:]

                if prev_partials:
                    existing_ges_row = conn.execute(
                        "SELECT kwh FROM waermemenge_tag WHERE datum = ? AND kategorie = 'Gesamt';",
                        (datum,),
                    ).fetchone()
                    d_hz, d_ww, d_ges = self._compute_repaired_day_energy(
                        conn, datum, prev_partials, p0_poll, log_repair=False
                    )
                    if existing_ges_row is None or round(d_ges, 2) > float(existing_ges_row[0] or 0.0) + 0.01:
                        self._compute_repaired_day_energy(
                            conn, datum, prev_partials, p0_poll, log_repair=True
                        )
                    self._persist_day_energy_with_midnight_repair_conn(
                        conn, datum, monat, jahr, d_hz, d_ww, d_ges, timestamp, dt
                    )
                elif p0_poll is not None:
                    self._persist_day_energy_with_midnight_repair_conn(
                        conn, datum, monat, jahr, p0_poll.hz, p0_poll.ww, p0_poll.ges, timestamp, dt
                    )

                # Book intra-day reset partials for poll_day only once confirmed by >= 2 polls
                confirmed_partials = [p for p in poll_plateaus[1:] if p.count >= 2]
                if confirmed_partials:
                    poll_day = dt.strftime("%Y-%m-%d")
                    poll_monat = dt.strftime("%Y-%m")
                    poll_jahr = dt.strftime("%Y")
                    existing_poll_ges = conn.execute(
                        "SELECT kwh FROM waermemenge_tag WHERE datum = ? AND kategorie = 'Gesamt';",
                        (poll_day,),
                    ).fetchone()
                    p_hz, p_ww, p_ges = self._compute_repaired_day_energy(
                        conn, poll_day, confirmed_partials, p0_next=None, log_repair=False
                    )
                    if existing_poll_ges is None or round(p_ges, 2) > float(existing_poll_ges[0] or 0.0) + 0.01:
                        self._compute_repaired_day_energy(
                            conn, poll_day, confirmed_partials, p0_next=None, log_repair=True
                        )
                    self._persist_day_energy_with_midnight_repair_conn(
                        conn, poll_day, poll_monat, poll_jahr, p_hz, p_ww, p_ges, timestamp, None
                    )
                return

        self._persist_day_energy_with_midnight_repair_conn(
            conn,
            datum,
            monat,
            jahr,
            hz,
            ww,
            ges,
            timestamp,
            None if in_midnight_window else dt,
        )

    def check_health(self) -> dict[str, Any]:
        try:
            conn = self.connect()
            mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
            journal_mode = mode_row[0] if mode_row else "unknown"
            count_row = conn.execute("SELECT COUNT(*) FROM telemetry;").fetchone()
            total_rows = int(count_row[0]) if count_row else 0
            return {
                "db_ok": True,
                "journal_mode": journal_mode,
                "telemetry_rows": total_rows,
            }
        except Exception as exc:
            return {
                "db_ok": False,
                "error": str(exc),
                "telemetry_rows": 0,
            }

    def _insert_telemetry_conn(self, conn: sqlite3.Connection, row: dict[str, Any]) -> None:
        ts = int(row.get("timestamp", int(time.time())))
        col_names = [name for name, _ in TELEMETRY_COLUMNS]
        placeholders = ", ".join("?" for _ in col_names)
        values = [
            ts if name == "timestamp" else row.get(name, 0 if name == "fehlercode" else None)
            for name in col_names
        ]
        conn.execute(
            f"INSERT OR REPLACE INTO telemetry ({', '.join(col_names)}) VALUES ({placeholders});",
            values,
        )
        self._upsert_daily_energy_conn(
            conn,
            timestamp=ts,
            heizen_kwh=row.get("waermemenge_heizen_kwh"),
            ww_kwh=row.get("waermemenge_ww_kwh"),
            gesamt_kwh=row.get("waermemenge_kwh"),
        )

    def insert_telemetry(self, row: dict[str, Any]) -> None:
        conn = self.connect()
        self._insert_telemetry_conn(conn, row)
        conn.commit()

    def persist_poll_snapshot(self, baselines: list[dict[str, Any]], row: dict[str, Any]) -> None:
        """Persist writable baselines, telemetry row, and daily energy rollup in a single transaction."""
        conn = self.connect()
        try:
            for item in baselines:
                self._upsert_baseline_conn(
                    conn,
                    param_key=item["param_key"],
                    capi_mi=item["capi_mi"],
                    capi_mx=item["capi_mx"],
                    capi_ox=item["capi_ox"],
                    capi_os=item["capi_os"],
                    capi_vs=item["capi_vs"],
                    raw_hex=item["raw_hex"],
                    decoded=item.get("decoded"),
                    now_ts=item.get("now_ts"),
                )
            self._insert_telemetry_conn(conn, row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def get_schedule_samples(self, circuit: str, since_ts: int) -> list[tuple[int, int | None, int | None]]:
        """(timestamp, status, betriebsart_aktuell) rows for time-program derivation."""
        status_col, mode_col = (
            ("hk1_status", "hk1_betriebsart_aktuell") if circuit == "hk1" else ("ww_status", "NULL")
        )
        conn = self.connect()
        cur = conn.execute(
            f"SELECT timestamp, {status_col}, {mode_col} FROM telemetry "
            "WHERE timestamp >= ? ORDER BY timestamp ASC;",
            (int(since_ts),),
        )
        return [(int(r[0]), r[1], r[2]) for r in cur.fetchall()]

    def get_latest_telemetry(self) -> dict[str, Any] | None:
        conn = self.connect()
        cur = conn.execute("SELECT * FROM telemetry ORDER BY timestamp DESC LIMIT 1;")
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def update_latest_telemetry(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Immediately update columns on the newest telemetry row so GET /api/live reflects writes without waiting for the next 60s poll."""
        valid_cols = {name for name, _ in TELEMETRY_COLUMNS if name != "timestamp"}
        filtered = {k: v for k, v in updates.items() if k in valid_cols}
        if not filtered:
            return self.get_latest_telemetry() or {}
        conn = self.connect()
        latest = self.get_latest_telemetry()
        if latest is None:
            new_row = {"timestamp": int(time.time()), **filtered}
            self.insert_telemetry(new_row)
            return self.get_latest_telemetry() or new_row
        set_clause = ", ".join(f"{col} = ?" for col in filtered.keys())
        params = [*filtered.values(), int(latest["timestamp"])]
        conn.execute(
            f"UPDATE telemetry SET {set_clause} WHERE timestamp = ?;",
            params,
        )
        conn.commit()
        return self.get_latest_telemetry() or {}

    def get_recent_pressure_context(
        self,
        ref_ts: int | None = None,
        window_s: int = 600,
    ) -> list[dict[str, Any]]:
        """Load recent telemetry context rows for pressure guard cooldown & impulse debouncing."""
        conn = self.connect()
        ref_val = int(ref_ts) if ref_ts is not None else int(time.time())
        since_ts = ref_val - max(0, int(window_s))
        rows = conn.execute(
            """
            SELECT
                timestamp,
                wasserdruck_bar,
                vorlauf_temp,
                hk1_vorlauf_temp,
                hk1_status,
                ww_status,
                ww_pumpe,
                ww_push_aktiv
            FROM telemetry
            WHERE timestamp BETWEEN ? AND ?
            ORDER BY timestamp ASC;
            """,
            (since_ts, ref_val),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _evaluate_24h_pressure_anomalies(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Classify 24h water-pressure anomalies using mode-aware evaluate_water_pressure()."""
        crit_low_vals: list[float] = []
        anomaly_vals: list[float] = []
        low_count = 0
        high_count = 0
        window_buf: deque[dict[str, Any]] = deque()

        for r in rows:
            is_mapping = isinstance(r, Mapping)
            ts = int(r["timestamp"])
            p_raw = r.get("wasserdruck_bar") if is_mapping else r["wasserdruck_bar"]
            p_cand = _finite_float(p_raw)
            p_valid = p_cand if p_cand is not None and p_cand > 0.1 else None

            vorlauf_temp = r.get("vorlauf_temp") if is_mapping else r["vorlauf_temp"]
            hk1_vorlauf_temp = r.get("hk1_vorlauf_temp") if is_mapping else r["hk1_vorlauf_temp"]
            hk1_status = r.get("hk1_status") if is_mapping else r["hk1_status"]
            ww_status = r.get("ww_status") if is_mapping else r["ww_status"]
            ww_pumpe = r.get("ww_pumpe") if is_mapping else r["ww_pumpe"]
            ww_push_aktiv = r.get("ww_push_aktiv") if is_mapping else r["ww_push_aktiv"]

            window_buf.append({
                "timestamp": ts,
                "wasserdruck_bar": p_valid,
                "vorlauf_temp": vorlauf_temp,
                "hk1_vorlauf_temp": hk1_vorlauf_temp,
                "hk1_status": hk1_status,
                "ww_status": ww_status,
                "ww_pumpe": ww_pumpe,
                "ww_push_aktiv": ww_push_aktiv,
            })
            while window_buf and (ts - int(window_buf[0]["timestamp"])) > 600:
                window_buf.popleft()
            if p_valid is None:
                continue
            p_rounded = round(p_valid, 2)
            if PRESSURE_OPTIMAL_MIN <= p_rounded <= PRESSURE_TOLERANCE_HIGH_MAX:
                continue

            p_eval = evaluate_water_pressure(
                p_valid,
                hk1_status=hk1_status,
                hk1_vorlauf_temp=hk1_vorlauf_temp,
                vorlauf_temp=vorlauf_temp,
                ww_status=ww_status,
                ww_pumpe=ww_pumpe,
                ww_push_aktiv=ww_push_aktiv,
                recent_samples=list(window_buf),
                now_ts=ts,
            )
            status = p_eval.get("status")
            if status == "critical_low":
                crit_low_vals.append(p_valid)
                anomaly_vals.append(p_valid)
            elif status == "low":
                low_count += 1
                anomaly_vals.append(p_valid)
            elif status in ("elevated", "critical_high"):
                high_count += 1
                anomaly_vals.append(p_valid)

        return {
            "crit_low_count": len(crit_low_vals),
            "crit_low_min_bar": round(min(crit_low_vals), 2) if crit_low_vals else None,
            "low_count": low_count,
            "high_count": high_count,
            "anomaly_count": len(anomaly_vals),
            "anomaly_min_bar": round(min(anomaly_vals), 2) if anomaly_vals else None,
            "anomaly_max_bar": round(max(anomaly_vals), 2) if anomaly_vals else None,
        }

    def get_24h_cycling_stats(self, now_ts: int | None = None) -> dict[str, Any]:
        """Compute burner starts, runtime delta, physical heat integral, condensing efficiency, and glitch stats over 24h."""
        conn = self.connect()
        now_val = now_ts if now_ts is not None else int(time.time())
        since_ts = now_val - 86400
        rows = conn.execute(
            """
            SELECT
                timestamp,
                starts,
                betriebsstunden,
                flamme,
                modulation,
                vorlauf_temp,
                ruecklauf_temp,
                hk1_vorlauf_temp,
                waermeleistung_kw,
                wasserdruck_bar,
                ww_push_aktiv,
                ww_status,
                ww_pumpe,
                hk1_status,
                waermemenge_kwh,
                waermemenge_heizen_kwh,
                waermemenge_ww_kwh
            FROM telemetry
            WHERE timestamp >= ?
            ORDER BY timestamp ASC;
            """,
            (since_ts,),
        ).fetchall()
        if not rows:
            return {
                "starts_24h": 0,
                "runtime_hours_24h": 0.0,
                "avg_modulation_pct": 0.0,
                "sample_count": 0,
                "integral_total_kwh": None,
                "integral_hz_kwh": None,
                "integral_ww_kwh": None,
                "wem_delta_pct": 0.0,
                "wem_divergence": False,
                "condensing_50_pct": None,
                "condensing_55_pct": None,
                "avg_hz_ruecklauf_temp": None,
                "p_crit_low_count_24h": 0,
                "p_crit_low_min_bar_24h": None,
            }
        starts_delta = int(round(_accumulate_counter_delta([r["starts"] for r in rows])))
        hours_delta = round(_accumulate_counter_delta([r["betriebsstunden"] for r in rows]), 2)
        active_mods = [
            float(r["modulation"])
            for r in rows
            if r["flamme"] == 1 and r["modulation"] is not None
        ]
        avg_mod = round(sum(active_mods) / len(active_mods), 1) if active_mods else 0.0

        def is_dhw_row(r: sqlite3.Row) -> bool:
            return bool(
                (r["ww_status"] is not None and int(r["ww_status"]) == 3)
                or (r["ww_pumpe"] is not None and int(r["ww_pumpe"]) == 1)
                or (r["hk1_status"] is not None and int(r["hk1_status"]) == 51)
                or (r["ww_push_aktiv"] is not None and int(r["ww_push_aktiv"]) == 1)
                or (
                    r["vorlauf_temp"] is not None
                    and r["hk1_vorlauf_temp"] is not None
                    and float(r["vorlauf_temp"]) >= 55.0
                    and (float(r["vorlauf_temp"]) - float(r["hk1_vorlauf_temp"])) >= 12.0
                )
            )

        # Physical 24h heat integral
        if len(rows) >= 2:
            hz_kwh_acc = 0.0
            ww_kwh_acc = 0.0
            for i, r in enumerate(rows):
                if i < len(rows) - 1:
                    gap_s = max(0, min(int(rows[i + 1]["timestamp"]) - int(r["timestamp"]), 300))
                else:
                    gap_s = 60
                dt_h = gap_s / 3600.0
                has_active_power = (
                    r["waermeleistung_kw"] is not None
                    and float(r["waermeleistung_kw"]) > 0
                    and (
                        r["flamme"] == 1
                        or (r["modulation"] is not None and float(r["modulation"]) > 0)
                        or (r["flamme"] is None and float(r["waermeleistung_kw"]) >= 0.5)
                    )
                )
                if has_active_power:
                    e_kwh = float(r["waermeleistung_kw"]) * dt_h
                    if is_dhw_row(r):
                        ww_kwh_acc += e_kwh
                    else:
                        hz_kwh_acc += e_kwh
            integral_hz_kwh: float | None = round(hz_kwh_acc, 2)
            integral_ww_kwh: float | None = round(ww_kwh_acc, 2)
            integral_total_kwh: float | None = round(hz_kwh_acc + ww_kwh_acc, 2)
            wem_kwh = (
                float(rows[-1]["waermemenge_kwh"])
                if rows[-1]["waermemenge_kwh"] is not None
                else None
            )
            if wem_kwh is not None and wem_kwh > 0 and integral_total_kwh > 0.5:
                wem_delta_pct = round(
                    ((wem_kwh - integral_total_kwh) / integral_total_kwh) * 100.0, 1
                )
                wem_divergence = bool(abs(wem_delta_pct) > 15.0)
            else:
                wem_delta_pct = 0.0
                wem_divergence = False
        else:
            integral_total_kwh = None
            integral_hz_kwh = None
            integral_ww_kwh = None
            wem_delta_pct = 0.0
            wem_divergence = False

        # 24h Condensing Efficiency Score
        hz_burner_rows = [
            r
            for r in rows
            if r["flamme"] == 1 and not is_dhw_row(r) and r["ruecklauf_temp"] is not None
        ]
        cond_rows = (
            hz_burner_rows
            if hz_burner_rows
            else [r for r in rows if not is_dhw_row(r) and r["ruecklauf_temp"] is not None]
        )
        if cond_rows:
            n_cond = len(cond_rows)
            condensing_50_pct: float | None = round(
                sum(1 for r in cond_rows if float(r["ruecklauf_temp"]) < 50.0) / n_cond * 100.0, 1
            )
            condensing_55_pct: float | None = round(
                sum(1 for r in cond_rows if float(r["ruecklauf_temp"]) < 55.0) / n_cond * 100.0, 1
            )
            avg_hz_ruecklauf_temp: float | None = round(
                sum(float(r["ruecklauf_temp"]) for r in cond_rows) / n_cond, 1
            )
        else:
            condensing_50_pct = None
            condensing_55_pct = None
            avg_hz_ruecklauf_temp = None

        # 24h P_CRIT_LOW Context-Aware Debounced Counter
        p_anomalies = self._evaluate_24h_pressure_anomalies(rows)
        p_crit_low_count_24h = p_anomalies["crit_low_count"]
        p_crit_low_min_bar_24h = p_anomalies["crit_low_min_bar"]

        return {
            "starts_24h": max(0, starts_delta),
            "runtime_hours_24h": max(0.0, hours_delta),
            "avg_modulation_pct": avg_mod,
            "sample_count": len(rows),
            "integral_total_kwh": integral_total_kwh,
            "integral_hz_kwh": integral_hz_kwh,
            "integral_ww_kwh": integral_ww_kwh,
            "wem_delta_pct": wem_delta_pct,
            "wem_divergence": wem_divergence,
            "condensing_50_pct": condensing_50_pct,
            "condensing_55_pct": condensing_55_pct,
            "avg_hz_ruecklauf_temp": avg_hz_ruecklauf_temp,
            "p_crit_low_count_24h": p_crit_low_count_24h,
            "p_crit_low_min_bar_24h": p_crit_low_min_bar_24h,
        }

    def get_history(self, range_key: str = "24h", now_ts: int | None = None) -> dict[str, Any]:
        """Return bucket-aggregated columnar arrays for uPlot."""
        range_norm = (range_key or "24h").strip().lower()
        if range_norm not in RANGE_CONFIG:
            raise ValueError(f"Unsupported history range: {range_key}")
        conn = self.connect()
        window_s, bucket_s = RANGE_CONFIG[range_norm]
        now_val = now_ts if now_ts is not None else int(time.time())
        since_ts = now_val - window_s

        if bucket_s <= 60:
            rows = conn.execute(
                """
                SELECT
                    timestamp AS ts,
                    vorlauf_temp,
                    ruecklauf_temp,
                    hk1_vorlauf_temp,
                    hk1_vorlauf_soll,
                    warmwasser_temp,
                    aussen_temp,
                    abgas_temp,
                    modulation,
                    wasserdruck_bar,
                    waermeleistung_kw,
                    volumenstrom_lh
                FROM telemetry
                WHERE timestamp >= ?
                ORDER BY timestamp ASC;
                """,
                (since_ts,),
            ).fetchall()
        elif range_norm == "all":
            raw_rows = conn.execute(
                """
                SELECT
                    timestamp,
                    vorlauf_temp,
                    ruecklauf_temp,
                    hk1_vorlauf_temp,
                    hk1_vorlauf_soll,
                    warmwasser_temp,
                    aussen_temp,
                    abgas_temp,
                    modulation,
                    wasserdruck_bar,
                    waermeleistung_kw,
                    volumenstrom_lh
                FROM telemetry
                WHERE timestamp >= ?
                ORDER BY timestamp ASC;
                """,
                (since_ts,),
            ).fetchall()
            metric_cols = (
                "vorlauf_temp",
                "ruecklauf_temp",
                "hk1_vorlauf_temp",
                "hk1_vorlauf_soll",
                "warmwasser_temp",
                "aussen_temp",
                "abgas_temp",
                "modulation",
                "wasserdruck_bar",
                "waermeleistung_kw",
                "volumenstrom_lh",
            )
            hour_cache: dict[int, int] = {}
            day_buckets: dict[int, dict[str, list[float]]] = {}
            for r in raw_rows:
                day_ts = _berlin_day_midnight_ts(int(r["timestamp"]), hour_cache)
                acc = day_buckets.get(day_ts)
                if acc is None:
                    acc = {c: [] for c in metric_cols}
                    day_buckets[day_ts] = acc
                for c in metric_cols:
                    val = r[c]
                    if val is not None:
                        acc[c].append(float(val))
            rows = []
            for day_ts in sorted(day_buckets.keys()):
                acc = day_buckets[day_ts]
                entry: dict[str, Any] = {"ts": day_ts}
                for c in metric_cols:
                    vals = acc[c]
                    entry[c] = round(sum(vals) / len(vals), 2) if vals else None
                rows.append(entry)
        else:
            rows = conn.execute(
                """
                SELECT
                    (timestamp / ?) * ? AS ts,
                    ROUND(AVG(vorlauf_temp), 2) AS vorlauf_temp,
                    ROUND(AVG(ruecklauf_temp), 2) AS ruecklauf_temp,
                    ROUND(AVG(hk1_vorlauf_temp), 2) AS hk1_vorlauf_temp,
                    ROUND(AVG(hk1_vorlauf_soll), 2) AS hk1_vorlauf_soll,
                    ROUND(AVG(warmwasser_temp), 2) AS warmwasser_temp,
                    ROUND(AVG(aussen_temp), 2) AS aussen_temp,
                    ROUND(AVG(abgas_temp), 2) AS abgas_temp,
                    ROUND(AVG(modulation), 2) AS modulation,
                    ROUND(AVG(wasserdruck_bar), 2) AS wasserdruck_bar,
                    ROUND(AVG(waermeleistung_kw), 2) AS waermeleistung_kw,
                    ROUND(AVG(volumenstrom_lh), 1) AS volumenstrom_lh
                FROM telemetry
                WHERE timestamp >= ?
                GROUP BY timestamp / ?
                ORDER BY ts ASC;
                """,
                (bucket_s, bucket_s, since_ts, bucket_s),
            ).fetchall()

        return {
            "range": range_norm,
            "bucket_s": bucket_s,
            "timestamps": [int(r["ts"]) for r in rows],
            "vorlauf": [r["vorlauf_temp"] for r in rows],
            "ruecklauf": [r["ruecklauf_temp"] for r in rows],
            "hk1_vorlauf": [r["hk1_vorlauf_temp"] for r in rows],
            "hk1_vorlauf_soll": [r["hk1_vorlauf_soll"] for r in rows],
            "warmwasser": [r["warmwasser_temp"] for r in rows],
            "aussen": [r["aussen_temp"] for r in rows],
            "abgas": [r["abgas_temp"] for r in rows],
            "modulation": [r["modulation"] for r in rows],
            "wasserdruck": [r["wasserdruck_bar"] for r in rows],
            "waermeleistung": [r["waermeleistung_kw"] for r in rows],
            "volumenstrom": [
                round(float(r["volumenstrom_lh"]), 1)
                if r["volumenstrom_lh"] is not None
                else None
                for r in rows
            ],
            "spreizung": [
                round(float(r["vorlauf_temp"]) - float(r["ruecklauf_temp"]), 2)
                if (r["vorlauf_temp"] is not None and r["ruecklauf_temp"] is not None)
                else None
                for r in rows
            ],
        }

    def get_energy_summary(self) -> dict[str, Any]:
        """Return daily, monthly, and yearly heat quantities for Heizung, Warmwasser, and Gesamt."""
        conn = self.connect()
        daily_rows = conn.execute(
            "SELECT datum, kategorie, kwh, updated_at FROM waermemenge_tag ORDER BY datum ASC, kategorie ASC;"
        ).fetchall()
        monthly_rows = conn.execute(
            "SELECT monat, COALESCE(datum, monat || '-01') AS datum, kategorie, kwh FROM waermemenge_monat ORDER BY monat ASC, kategorie ASC;"
        ).fetchall()
        yearly_rows = conn.execute(
            "SELECT jahr, COALESCE(datum, jahr || '-01-01') AS datum, kategorie, kwh FROM waermemenge_jahr ORDER BY jahr ASC, kategorie ASC;"
        ).fetchall()

        def pivot_periods(rows: list[sqlite3.Row], key_field: str) -> list[dict[str, Any]]:
            grouped: dict[str, dict[str, Any]] = {}
            for r in rows:
                period = str(r[key_field])
                if period not in grouped:
                    grouped[period] = {
                        key_field: period,
                        "datum": r["datum"] if "datum" in r.keys() else period,
                        "heizung_kwh": 0.0,
                        "warmwasser_kwh": 0.0,
                        "gesamt_kwh": 0.0,
                    }
                kat = str(r["kategorie"] or "").lower()
                val = round(float(r["kwh"] or 0.0), 2)
                if "heiz" in kat:
                    grouped[period]["heizung_kwh"] = val
                elif "warm" in kat or kat == "ww":
                    grouped[period]["warmwasser_kwh"] = val
                else:
                    grouped[period]["gesamt_kwh"] = val
            result: list[dict[str, Any]] = []
            for period in sorted(grouped.keys()):
                item = grouped[period]
                if item["gesamt_kwh"] <= 0.0 and (item["heizung_kwh"] > 0.0 or item["warmwasser_kwh"] > 0.0):
                    item["gesamt_kwh"] = round(item["heizung_kwh"] + item["warmwasser_kwh"], 2)
                result.append(item)
            return result

        daily_pivoted = pivot_periods(daily_rows, "datum")
        monthly_pivoted = pivot_periods(monthly_rows, "monat")
        yearly_pivoted = pivot_periods(yearly_rows, "jahr")

        latest_day = daily_pivoted[-1] if daily_pivoted else {}
        if latest_day:
            daily_summary = {
                "datum": latest_day.get("datum"),
                "gesamt_kwh": latest_day.get("gesamt_kwh"),
                "heizen_kwh": latest_day.get("heizung_kwh"),
                "warmwasser_kwh": latest_day.get("warmwasser_kwh"),
            }
        else:
            latest = self.get_latest_telemetry() or {}
            daily_summary = {
                "datum": None,
                "gesamt_kwh": latest.get("waermemenge_kwh"),
                "heizen_kwh": latest.get("waermemenge_heizen_kwh"),
                "warmwasser_kwh": latest.get("waermemenge_ww_kwh"),
            }
        return {
            "daily": daily_summary,
            "daily_series": [dict(r) for r in daily_rows],
            "daily_pivoted": daily_pivoted,
            "monthly": [dict(r) for r in monthly_rows],
            "monthly_pivoted": monthly_pivoted,
            "yearly": [dict(r) for r in yearly_rows],
            "yearly_pivoted": yearly_pivoted,
            "counts": {
                "daily_rows": len(daily_rows),
                "monthly_rows": len(monthly_rows),
                "yearly_rows": len(yearly_rows),
                "total_datapoints": len(daily_rows) + len(monthly_rows) + len(yearly_rows),
            },
        }

    def _upsert_baseline_conn(
        self,
        conn: sqlite3.Connection,
        param_key: str,
        capi_mi: str,
        capi_mx: str,
        capi_ox: str,
        capi_os: str,
        capi_vs: str,
        raw_hex: str,
        decoded: float | None,
        now_ts: int | None = None,
    ) -> None:
        ts = now_ts if now_ts is not None else int(time.time())
        conn.execute(
            """
            INSERT INTO parameter_baseline (
                param_key, capi_mi, capi_mx, capi_ox, capi_os, capi_vs,
                initial_raw_hex, initial_decoded, last_raw_hex, last_decoded, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(param_key) DO UPDATE SET
                last_raw_hex = excluded.last_raw_hex,
                last_decoded = excluded.last_decoded,
                updated_at = excluded.updated_at;
            """,
            (
                param_key,
                capi_mi,
                capi_mx,
                capi_ox,
                capi_os,
                capi_vs,
                raw_hex,
                decoded,
                raw_hex,
                decoded,
                ts,
            ),
        )

    def upsert_baseline(
        self,
        param_key: str,
        capi_mi: str,
        capi_mx: str,
        capi_ox: str,
        capi_os: str,
        capi_vs: str,
        raw_hex: str,
        decoded: float | None,
        now_ts: int | None = None,
    ) -> None:
        """Capture initial baseline on first observation, and update last_raw_hex / last_decoded."""
        conn = self.connect()
        self._upsert_baseline_conn(
            conn,
            param_key=param_key,
            capi_mi=capi_mi,
            capi_mx=capi_mx,
            capi_ox=capi_ox,
            capi_os=capi_os,
            capi_vs=capi_vs,
            raw_hex=raw_hex,
            decoded=decoded,
            now_ts=now_ts,
        )
        conn.commit()

    def get_baselines(self) -> dict[str, dict[str, Any]]:
        conn = self.connect()
        rows = conn.execute("SELECT * FROM parameter_baseline ORDER BY param_key ASC;").fetchall()
        return {r["param_key"]: dict(r) for r in rows}

    def log_control_audit(
        self,
        actor: str,
        action: str,
        param_key: str,
        old_value: Any,
        requested_value: Any,
        verified_value: Any,
        status: str,
        latency_ms: int = 0,
        now_ts: int | None = None,
    ) -> None:
        conn = self.connect()
        ts = now_ts if now_ts is not None else int(time.time())
        conn.execute(
            """
            INSERT INTO control_audit (
                timestamp, actor, action, param_key,
                old_value, requested_value, verified_value, status, latency_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                ts,
                sanitize_audit_text(actor, 64) or "unknown",
                sanitize_audit_text(action, 32) or "unknown",
                sanitize_audit_text(param_key, 64) or "unknown",
                sanitize_audit_text(old_value, 64) if old_value is not None else None,
                sanitize_audit_text(requested_value, 64),
                sanitize_audit_text(verified_value, 64) if verified_value is not None else None,
                sanitize_audit_text(status, 32) or "unknown",
                latency_ms,
            ),
        )
        conn.commit()

    def get_recent_audit_logs(self, limit: int = 25) -> list[dict[str, Any]]:
        conn = self.connect()
        rows = conn.execute(
            "SELECT * FROM control_audit ORDER BY timestamp DESC, id DESC LIMIT ?;",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def export_telemetry_csv(self, limit: int = 10080) -> str:
        conn = self.connect()
        rows = conn.execute(
            "SELECT * FROM telemetry ORDER BY timestamp DESC LIMIT ?;",
            (limit,),
        ).fetchall()
        buf = io.StringIO()
        col_names = [name for name, _ in TELEMETRY_COLUMNS]
        writer = csv.writer(buf)
        writer.writerow(col_names)
        for r in reversed(rows):
            writer.writerow([r[c] for c in col_names])
        return buf.getvalue()

    def export_telemetry_json(self, limit: int = 1440) -> str:
        conn = self.connect()
        rows = conn.execute(
            "SELECT * FROM telemetry ORDER BY timestamp DESC LIMIT ?;",
            (limit,),
        ).fetchall()
        return json.dumps([dict(r) for r in reversed(rows)], indent=2)

    def acknowledge_alert(self, code: str, actor: str = "user") -> None:
        """Acknowledge or mute a specific fault/warning code (e.g. W1)."""
        clean_code = str(code).strip().upper()
        now_ts = int(time.time())
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO alert_acknowledgements (code, actor, created_at, active)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(code) DO UPDATE SET
                actor = excluded.actor,
                created_at = excluded.created_at,
                active = 1
            """,
            (clean_code, actor, now_ts),
        )
        conn.commit()

    def unacknowledge_alert(self, code: str) -> None:
        """Un-mute a specific fault/warning code."""
        clean_code = str(code).strip().upper()
        conn = self.connect()
        conn.execute(
            "UPDATE alert_acknowledgements SET active = 0 WHERE code = ?;",
            (clean_code,),
        )
        conn.commit()

    def get_acknowledged_alerts(self) -> list[str]:
        """Return list of currently active acknowledged / muted alert codes."""
        try:
            conn = self.connect()
            cur = conn.execute("SELECT code FROM alert_acknowledgements WHERE active = 1;")
            return [r["code"] for r in cur.fetchall()]
        except sqlite3.OperationalError:
            return []

    MAX_ACTIVE_PUSH_SUBSCRIPTIONS = 32

    def save_push_subscription(
        self,
        device_id: str,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str = "",
        *,
        max_active: int = MAX_ACTIVE_PUSH_SUBSCRIPTIONS,
    ) -> dict[str, Any]:
        """Insert or update a Web-Push subscription while bounding active subscriptions."""
        now_ts = int(time.time())
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO push_subscriptions (
                device_id, endpoint, p256dh, auth, user_agent, created_at, updated_at, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(device_id) DO UPDATE SET
                endpoint = excluded.endpoint,
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                user_agent = excluded.user_agent,
                updated_at = excluded.updated_at,
                active = 1;
            """,
            (device_id, endpoint, p256dh, auth, user_agent, now_ts, now_ts),
        )
        if max_active > 0:
            conn.execute(
                """
                UPDATE push_subscriptions
                SET active = 0
                WHERE device_id IN (
                    SELECT device_id
                    FROM push_subscriptions
                    WHERE active = 1 AND device_id != ?
                    ORDER BY updated_at ASC, created_at ASC, device_id ASC
                    LIMIT MAX(0, (SELECT COUNT(*) FROM push_subscriptions WHERE active = 1) - ?)
                );
                """,
                (device_id, int(max_active)),
            )
        conn.commit()
        return {
            "device_id": device_id,
            "endpoint": endpoint,
            "p256dh": p256dh,
            "auth": auth,
            "updated_at": now_ts,
            "active": 1,
        }

    def get_active_push_subscriptions(self) -> list[dict[str, Any]]:
        """Retrieve all active push subscriptions."""
        try:
            conn = self.connect()
            cur = conn.execute(
                """
                SELECT device_id, endpoint, p256dh, auth, user_agent, created_at, updated_at
                FROM push_subscriptions
                WHERE active = 1;
                """
            )
            return [dict(r) for r in cur.fetchall()]
        except sqlite3.OperationalError:
            return []

    def deactivate_push_subscription(
        self,
        device_id: str | None = None,
        endpoint: str | None = None,
    ) -> int:
        """Deactivate a push subscription by device_id or endpoint (e.g. on HTTP 404/410)."""
        now_ts = int(time.time())
        conn = self.connect()
        if device_id:
            cur = conn.execute(
                "UPDATE push_subscriptions SET active = 0, updated_at = ? WHERE device_id = ?;",
                (now_ts, device_id),
            )
        elif endpoint:
            cur = conn.execute(
                "UPDATE push_subscriptions SET active = 0, updated_at = ? WHERE endpoint = ?;",
                (now_ts, endpoint),
            )
        else:
            return 0
        conn.commit()
        return cur.rowcount

    def record_system_event(
        self,
        *,
        event_type: str = "maintenance",
        note: str,
        water_meta: str | None = None,
        actor: str = "household",
        timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Record a maintenance/refill/inspection/note event with an automatic telemetry snapshot."""
        norm_type = (event_type or "maintenance").strip().lower()
        if norm_type not in ("maintenance", "refill", "inspection", "note"):
            norm_type = "maintenance"
        clean_note = sanitize_audit_text(note, max_len=280)
        clean_water = (
            sanitize_audit_text(water_meta, max_len=80)
            if water_meta and str(water_meta).strip()
            else None
        )
        clean_actor = sanitize_audit_text(actor, max_len=64) or "household"
        latest = self.get_latest_telemetry() or {}
        pressure_bar = (
            round(float(latest["wasserdruck_bar"]), 2)
            if latest.get("wasserdruck_bar") is not None
            else None
        )
        fan_rpm = (
            round(float(latest["geblaese_rpm"]), 0)
            if latest.get("geblaese_rpm") is not None
            else None
        )
        operating_hours = (
            round(float(latest["betriebsstunden"]), 1)
            if latest.get("betriebsstunden") is not None
            else None
        )
        starts = int(latest["starts"]) if latest.get("starts") is not None else None
        ts = int(timestamp) if timestamp is not None else int(time.time())
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT INTO system_events (
                timestamp, event_type, note, water_meta,
                pressure_bar, fan_rpm, operating_hours, starts, actor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                ts,
                norm_type,
                clean_note,
                clean_water,
                pressure_bar,
                fan_rpm,
                operating_hours,
                starts,
                clean_actor,
            ),
        )
        conn.commit()
        return {
            "id": int(cur.lastrowid or 0),
            "timestamp": ts,
            "event_type": norm_type,
            "note": clean_note,
            "water_meta": clean_water,
            "pressure_bar": pressure_bar,
            "fan_rpm": fan_rpm,
            "operating_hours": operating_hours,
            "starts": starts,
            "actor": clean_actor,
        }

    def get_system_events(self, limit: int = 20) -> list[dict[str, Any]]:
        """Retrieve recent maintenance/system events ordered newest-first."""
        try:
            conn = self.connect()
            cur = conn.execute(
                """
                SELECT id, timestamp, event_type, note, water_meta,
                       pressure_bar, fan_rpm, operating_hours, starts, actor
                FROM system_events
                ORDER BY timestamp DESC, id DESC
                LIMIT ?;
                """,
                (int(limit),),
            )
            return [dict(r) for r in cur.fetchall()]
        except sqlite3.OperationalError:
            return []

    def apply_retention(
        self,
        now_ts: int | None = None,
        full_res_days: int = 90,
        max_days: int = 730,
    ) -> dict[str, int]:
        """Downsample telemetry in [max_days, full_res_days) to 15-min buckets and purge >max_days."""
        conn = self.connect()
        now_val = now_ts if now_ts is not None else int(time.time())
        max_cutoff = now_val - max(1, max_days) * 86400
        full_res_cutoff = now_val - max(1, full_res_days) * 86400

        with conn:
            cur_del = conn.execute("DELETE FROM telemetry WHERE timestamp < ?;", (max_cutoff,))
            deleted_old = max(0, cur_del.rowcount)

        downsampled_buckets = 0
        deleted_samples = 0
        if full_res_cutoff > max_cutoff:
            cols = [name for name, _ in TELEMETRY_COLUMNS[1:]]
            agg_exprs = []
            for name, col_type in TELEMETRY_COLUMNS[1:]:
                if (
                    name in _COUNTER_RETENTION_COLS
                    or name in _MAX_INT_RETENTION_COLS
                    or col_type.startswith("INTEGER")
                    or col_type == "TEXT"
                ):
                    agg_exprs.append(f"MAX({name}) AS {name}")
                else:
                    agg_exprs.append(f"ROUND(AVG({name}), 2) AS {name}")

            bucket_rows = conn.execute(
                f"""
                SELECT
                    (timestamp / 900) AS bucket_id,
                    COUNT(*) AS sample_cnt,
                    (timestamp / 900) * 900 AS bucket_ts,
                    {", ".join(agg_exprs)}
                FROM telemetry
                WHERE timestamp >= ? AND timestamp < ?
                GROUP BY timestamp / 900
                HAVING COUNT(*) > 1
                ORDER BY bucket_id ASC;
                """,
                (max_cutoff, full_res_cutoff),
            ).fetchall()

            if bucket_rows:
                downsampled_buckets = len(bucket_rows)
                deleted_samples = sum(int(r["sample_cnt"]) for r in bucket_rows)
                col_list = ", ".join(["timestamp", *cols])
                placeholders = ", ".join(["?"] * (1 + len(cols)))
                insert_tuples = [
                    (int(r["bucket_ts"]), *[r[c] for c in cols]) for r in bucket_rows
                ]
                delete_tuples = [
                    (max_cutoff, full_res_cutoff, int(r["bucket_id"])) for r in bucket_rows
                ]
                with conn:
                    conn.executemany(
                        "DELETE FROM telemetry WHERE timestamp >= ? AND timestamp < ? AND (timestamp / 900) = ?;",
                        delete_tuples,
                    )
                    conn.executemany(
                        f"INSERT OR REPLACE INTO telemetry ({col_list}) VALUES ({placeholders});",
                        insert_tuples,
                    )

        return {
            "deleted_old": deleted_old,
            "downsampled_buckets": downsampled_buckets,
            "deleted_samples": deleted_samples,
        }

    @staticmethod
    def _empty_pressure_summary() -> dict[str, Any]:
        return {
            "raw_min": None,
            "raw_min_ts": None,
            "raw_min_temp": None,
            "raw_max": None,
            "raw_max_ts": None,
            "raw_max_temp": None,
            "raw_delta": None,
            "clean_min": None,
            "clean_min_ts": None,
            "clean_min_temp": None,
            "clean_max": None,
            "clean_max_ts": None,
            "clean_max_temp": None,
            "clean_delta": None,
            "drops": [],
            "drops_count": 0,
        }

    @staticmethod
    def _prepare_pressure_analysis(rows: Sequence[Any]) -> _PreparedPressure:
        """Extract valid pressure points, WW context, and switching-drop exclusions once per scan."""
        if not rows:
            return _PreparedPressure(pts=[], excluded_indices=set(), sorted_drops=[])

        pts: list[_PressurePoint] = []
        append_pt = pts.append
        isfinite = math.isfinite
        cols_ready = False
        i_ts = i_p = i_vt = i_hk1_vt = i_hk1_st = i_ww_st = i_ww_pmp = i_ww_push = -1

        def _init_row_cols(sample: sqlite3.Row) -> None:
            nonlocal cols_ready, i_ts, i_p, i_vt, i_hk1_vt, i_hk1_st, i_ww_st, i_ww_pmp, i_ww_push
            mapping = {name: idx for idx, name in enumerate(sample.keys())}
            i_ts = mapping.get("timestamp", -1)
            i_p = mapping.get("wasserdruck_bar", -1)
            i_vt = mapping.get("vorlauf_temp", -1)
            i_hk1_vt = mapping.get("hk1_vorlauf_temp", -1)
            i_hk1_st = mapping.get("hk1_status", -1)
            i_ww_st = mapping.get("ww_status", -1)
            i_ww_pmp = mapping.get("ww_pumpe", -1)
            i_ww_push = mapping.get("ww_push_aktiv", -1)
            cols_ready = True

        if type(rows[0]) is sqlite3.Row:
            _init_row_cols(rows[0])

        for r in rows:
            if type(r) is sqlite3.Row:
                if not cols_ready:
                    _init_row_cols(r)
                if i_p < 0 or i_ts < 0:
                    continue
                p_raw = r[i_p]
                if p_raw is None:
                    continue
                if type(p_raw) is float:
                    p_val = p_raw
                elif type(p_raw) is bool:
                    continue
                else:
                    p_val = float(p_raw)
                if not isfinite(p_val) or p_val <= 0.1:
                    continue

                vt_raw = r[i_vt] if i_vt >= 0 else None
                if vt_raw is None:
                    vt_val = None
                elif type(vt_raw) is float:
                    vt_val = vt_raw if isfinite(vt_raw) else None
                elif type(vt_raw) is bool:
                    vt_val = None
                else:
                    vt_f = float(vt_raw)
                    vt_val = vt_f if isfinite(vt_f) else None

                hk1_vt_raw = r[i_hk1_vt] if i_hk1_vt >= 0 else None
                if hk1_vt_raw is None:
                    hk1_vt_val = None
                elif type(hk1_vt_raw) is float:
                    hk1_vt_val = hk1_vt_raw if isfinite(hk1_vt_raw) else None
                elif type(hk1_vt_raw) is bool:
                    hk1_vt_val = None
                else:
                    hk1_vt_f = float(hk1_vt_raw)
                    hk1_vt_val = hk1_vt_f if isfinite(hk1_vt_f) else None

                hk1_st_raw = r[i_hk1_st] if i_hk1_st >= 0 else None
                ww_st_raw = r[i_ww_st] if i_ww_st >= 0 else None
                ww_pmp_raw = r[i_ww_pmp] if i_ww_pmp >= 0 else None
                ww_push_raw = r[i_ww_push] if i_ww_push >= 0 else None
                append_pt(
                    _PressurePoint(
                        ts=int(r[i_ts]),
                        p=p_val,
                        vtemp=vt_val,
                        hk1_vtemp=hk1_vt_val,
                        hk1_st=hk1_st_raw if type(hk1_st_raw) is int else (int(hk1_st_raw) if hk1_st_raw is not None else None),
                        ww_st=ww_st_raw if type(ww_st_raw) is int else (int(ww_st_raw) if ww_st_raw is not None else None),
                        ww_pmp=ww_pmp_raw if type(ww_pmp_raw) is int else (int(ww_pmp_raw) if ww_pmp_raw is not None else None),
                        ww_push=ww_push_raw if type(ww_push_raw) is int else (int(ww_push_raw) if ww_push_raw is not None else None),
                    )
                )
            elif isinstance(r, (tuple, list)):
                if len(r) < 2:
                    continue
                p_val = _finite_float(r[1])
                if p_val is None or p_val <= 0.1:
                    continue
                append_pt(
                    _PressurePoint(
                        ts=int(r[0]),
                        p=p_val,
                        vtemp=_finite_float(r[2]) if len(r) > 2 else None,
                        hk1_vtemp=_finite_float(r[3]) if len(r) > 3 else None,
                        hk1_st=int(r[4]) if len(r) > 4 and r[4] is not None else None,
                        ww_st=int(r[5]) if len(r) > 5 and r[5] is not None else None,
                        ww_pmp=int(r[6]) if len(r) > 6 and r[6] is not None else None,
                        ww_push=int(r[7]) if len(r) > 7 and r[7] is not None else None,
                    )
                )
            else:
                keys = frozenset(r.keys())
                p_val = _finite_float(r["wasserdruck_bar"] if "wasserdruck_bar" in keys else None)
                if p_val is None or p_val <= 0.1:
                    continue
                append_pt(
                    _PressurePoint(
                        ts=int(r["timestamp"]),
                        p=p_val,
                        vtemp=_finite_float(r["vorlauf_temp"]) if "vorlauf_temp" in keys else None,
                        hk1_vtemp=_finite_float(r["hk1_vorlauf_temp"]) if "hk1_vorlauf_temp" in keys else None,
                        hk1_st=int(r["hk1_status"]) if "hk1_status" in keys and r["hk1_status"] is not None else None,
                        ww_st=int(r["ww_status"]) if "ww_status" in keys and r["ww_status"] is not None else None,
                        ww_pmp=int(r["ww_pumpe"]) if "ww_pumpe" in keys and r["ww_pumpe"] is not None else None,
                        ww_push=int(r["ww_push_aktiv"]) if "ww_push_aktiv" in keys and r["ww_push_aktiv"] is not None else None,
                    )
                )

        if not pts:
            return _PreparedPressure(pts=[], excluded_indices=set(), sorted_drops=[])

        n = len(pts)
        dhw_active: list[bool] = []
        is_ww_ctx: list[bool] = []
        append_dhw = dhw_active.append
        append_ww = is_ww_ctx.append
        last_dhw_ts: int | None = None
        prev_ts = pts[0].ts
        monotonic = True

        for pt in pts:
            ts = pt.ts
            if ts < prev_ts:
                monotonic = False
            prev_ts = ts
            vt = pt.vtemp
            active = (
                pt.ww_st == 3
                or pt.ww_pmp == 1
                or pt.hk1_st == 51
                or (
                    pt.ww_push == 1
                    and vt is not None
                    and pt.hk1_vtemp is not None
                    and vt >= 58.0
                    and (vt - pt.hk1_vtemp) >= 12.0
                )
            )
            append_dhw(active)
            if active:
                last_dhw_ts = ts
                append_ww(True)
            elif (vt is not None and vt >= 55.0) or (
                last_dhw_ts is not None and (ts - last_dhw_ts) <= 300
            ):
                append_ww(True)
            else:
                append_ww(False)

        if not monotonic:
            is_ww_ctx = []
            for idx, pt in enumerate(pts):
                cooldown = False
                for j in range(idx - 1, -1, -1):
                    if pt.ts - pts[j].ts > 300:
                        break
                    if dhw_active[j]:
                        cooldown = True
                        break
                is_ww_ctx.append(
                    bool(
                        dhw_active[idx]
                        or (pt.vtemp is not None and pt.vtemp >= 55.0)
                        or cooldown
                    )
                )

        excluded_indices: set[int] = set()
        drops_by_idx: dict[int, dict[str, Any]] = {}

        # 1. 1-2 sample WW switching impulses (0.85 <= p < 1.30, <= 120s, recovering to >= 1.30)
        i = 1
        while i < n - 1:
            if 0.85 <= pts[i].p < 1.30 and pts[i - 1].p >= 1.30:
                j = i
                while j + 1 < n - 1 and 0.85 <= pts[j + 1].p < 1.30 and (j + 1 - i) < 2:
                    j += 1
                run_len = j - i + 1
                if (
                    run_len <= 2
                    and pts[j + 1].p >= 1.30
                    and (pts[j].ts - pts[i].ts) <= 120
                    and any(is_ww_ctx[k] for k in range(i, j + 1))
                ):
                    min_k = min(range(i, j + 1), key=lambda k: pts[k].p)
                    for k in range(i, j + 1):
                        excluded_indices.add(k)
                    drops_by_idx[min_k] = {
                        "timestamp": pts[min_k].ts,
                        "pressure": round(pts[min_k].p, 2),
                        "temp": round(pts[min_k].vtemp, 1) if pts[min_k].vtemp is not None else None,
                        "is_ww_switch": True,
                    }
                    i = j + 1
                    continue
            i += 1

        # 2. General single-sample switching drops (> 0.25 bar drop vs both direct neighbors)
        for i in range(1, n - 1):
            if i in excluded_indices:
                continue
            prev_p = pts[i - 1].p
            curr_p = pts[i].p
            next_p = pts[i + 1].p
            if (prev_p - curr_p > 0.25) and (next_p - curr_p > 0.25):
                excluded_indices.add(i)
                drops_by_idx[i] = {
                    "timestamp": pts[i].ts,
                    "pressure": round(curr_p, 2),
                    "temp": round(pts[i].vtemp, 1) if pts[i].vtemp is not None else None,
                    "is_ww_switch": bool(is_ww_ctx[i]),
                }

        # 3. Open live-tail impulse at the latest sample (1-2 samples in WW context)
        if (
            n >= 3
            and (n - 1) not in excluded_indices
            and (n - 2) not in excluded_indices
            and pts[n - 3].p >= 1.30
            and 0.85 <= pts[n - 2].p < 1.30
            and 0.85 <= pts[n - 1].p < 1.30
            and (pts[n - 1].ts - pts[n - 2].ts) <= 120
            and (is_ww_ctx[n - 2] or is_ww_ctx[n - 1])
        ):
            min_k = min((n - 2, n - 1), key=lambda k: pts[k].p)
            excluded_indices.add(n - 2)
            excluded_indices.add(n - 1)
            drops_by_idx[min_k] = {
                "timestamp": pts[min_k].ts,
                "pressure": round(pts[min_k].p, 2),
                "temp": round(pts[min_k].vtemp, 1) if pts[min_k].vtemp is not None else None,
                "is_ww_switch": True,
            }
        elif n >= 2 and (n - 1) not in excluded_indices:
            last_i = n - 1
            if (
                is_ww_ctx[last_i]
                and pts[last_i - 1].p >= 1.30
                and 0.85 <= pts[last_i].p < 1.30
                and (pts[last_i - 1].p - pts[last_i].p > 0.25)
            ):
                excluded_indices.add(last_i)
                drops_by_idx[last_i] = {
                    "timestamp": pts[last_i].ts,
                    "pressure": round(pts[last_i].p, 2),
                    "temp": round(pts[last_i].vtemp, 1) if pts[last_i].vtemp is not None else None,
                    "is_ww_switch": True,
                }

        sorted_drops = [drops_by_idx[idx] for idx in sorted(drops_by_idx)]
        return _PreparedPressure(
            pts=pts,
            excluded_indices=excluded_indices,
            sorted_drops=sorted_drops,
        )

    @staticmethod
    def _summarize_pressure_window(
        prepared: _PreparedPressure,
        ts_start: int | None = None,
    ) -> dict[str, Any]:
        """Slice a prepared pressure series by `ts_start` and compute raw and 3P-median bounds."""
        pts = prepared.pts
        if not pts:
            return TelemetryDB._empty_pressure_summary()

        excluded = prepared.excluded_indices
        if ts_start is None:
            window_pts = pts
            valid_window_pts = (
                pts if not excluded else [pt for idx, pt in enumerate(pts) if idx not in excluded]
            )
            drops = list(prepared.sorted_drops)
        else:
            window_pts = []
            valid_window_pts = []
            for idx, pt in enumerate(pts):
                if pt.ts >= ts_start:
                    window_pts.append(pt)
                    if idx not in excluded:
                        valid_window_pts.append(pt)
            drops = [d for d in prepared.sorted_drops if d["timestamp"] >= ts_start]

        if not window_pts:
            return TelemetryDB._empty_pressure_summary()

        p_getter = attrgetter("p")
        min_r = min(window_pts, key=p_getter)
        max_r = max(window_pts, key=p_getter)
        raw_min = round(min_r.p, 2)
        raw_max = round(max_r.p, 2)
        raw_delta = round(raw_max - raw_min, 2)

        if not valid_window_pts:
            valid_window_pts = window_pts

        n_clean = len(valid_window_pts)
        if n_clean == 1:
            min_pt = max_pt = valid_window_pts[0]
            min_clean_p = max_clean_p = min_pt.p
        elif n_clean == 2:
            p0, p1 = valid_window_pts[0].p, valid_window_pts[1].p
            if p1 < p0:
                min_pt, min_clean_p = valid_window_pts[1], p1
            else:
                min_pt, min_clean_p = valid_window_pts[0], p0
            if p1 > p0:
                max_pt, max_clean_p = valid_window_pts[1], p1
            else:
                max_pt, max_clean_p = valid_window_pts[0], p0
        else:
            p0, p1 = valid_window_pts[0].p, valid_window_pts[1].p
            med_0 = (p0 + p1) * 0.5
            min_clean_p = max_clean_p = med_0
            min_pt = max_pt = valid_window_pts[0]

            prev_p = p0
            curr_p = p1
            for idx_c in range(1, n_clean - 1):
                next_p = valid_window_pts[idx_c + 1].p
                if prev_p <= curr_p:
                    if curr_p <= next_p:
                        med_p = curr_p
                    elif prev_p <= next_p:
                        med_p = next_p
                    else:
                        med_p = prev_p
                else:
                    if prev_p <= next_p:
                        med_p = prev_p
                    elif curr_p <= next_p:
                        med_p = next_p
                    else:
                        med_p = curr_p

                if med_p < min_clean_p:
                    min_clean_p = med_p
                    min_pt = valid_window_pts[idx_c]
                if med_p > max_clean_p:
                    max_clean_p = med_p
                    max_pt = valid_window_pts[idx_c]
                prev_p = curr_p
                curr_p = next_p

            med_last = (prev_p + curr_p) * 0.5
            if med_last < min_clean_p:
                min_clean_p = med_last
                min_pt = valid_window_pts[n_clean - 1]
            if med_last > max_clean_p:
                max_clean_p = med_last
                max_pt = valid_window_pts[n_clean - 1]

        clean_min = round(min_clean_p, 2)
        clean_max = round(max_clean_p, 2)
        clean_delta = round(clean_max - clean_min, 2)

        return {
            "raw_min": raw_min,
            "raw_min_ts": min_r.ts,
            "raw_min_temp": round(min_r.vtemp, 1) if min_r.vtemp is not None else None,
            "raw_max": raw_max,
            "raw_max_ts": max_r.ts,
            "raw_max_temp": round(max_r.vtemp, 1) if max_r.vtemp is not None else None,
            "raw_delta": raw_delta,
            "clean_min": clean_min,
            "clean_min_ts": min_pt.ts,
            "clean_min_temp": round(min_pt.vtemp, 1) if min_pt.vtemp is not None else None,
            "clean_max": clean_max,
            "clean_max_ts": max_pt.ts,
            "clean_max_temp": round(max_pt.vtemp, 1) if max_pt.vtemp is not None else None,
            "clean_delta": clean_delta,
            "drops": drops,
            "drops_count": len(drops),
        }

    @staticmethod
    def _analyze_pressure_window(
        rows: Sequence[Any],
        ts_start: int | None = None,
    ) -> dict[str, Any]:
        """Analyze raw pressure bounds, WW switching/transient drops, and 3P-median cleaned bounds."""
        return TelemetryDB._summarize_pressure_window(
            TelemetryDB._prepare_pressure_analysis(rows),
            ts_start=ts_start,
        )

    @staticmethod
    def _compute_daily_heating_efficiency(
        d_aussen: Sequence[float],
        d_raum: Sequence[float],
        heating_kwh: float | None,
    ) -> dict[str, Any] | None:
        """Compute single-day weather-normalized heating efficiency metrics (SSOT for ADR 0005 & ADR 0006)."""
        if not d_aussen:
            return None
        raw_avg_out = sum(d_aussen) / len(d_aussen)
        t_raum_ref = (sum(d_raum) / len(d_raum)) if d_raum else 21.0
        raw_dt = t_raum_ref - raw_avg_out
        clamped = bool(raw_dt < 2.0)
        eff_dt = max(2.0, raw_dt)
        raw_index: float | None = None
        index_kwh_k: float | None = None
        if heating_kwh is not None and heating_kwh >= 0.0:
            if heating_kwh == 0.0:
                raw_index = 0.0
                index_kwh_k = 0.0
            else:
                raw_index = heating_kwh / eff_dt
                index_kwh_k = round(raw_index, 2)
        return {
            "raw_avg_out": raw_avg_out,
            "avg_outdoor_temp_c": round(raw_avg_out, 2),
            "t_raum_ref": t_raum_ref,
            "t_raum_ref_c": round(t_raum_ref, 1),
            "eff_dt": eff_dt,
            "delta_t_k": round(eff_dt, 2),
            "clamped": clamped,
            "raw_index": raw_index,
            "index_kwh_k": index_kwh_k,
            "aussen_samples": len(d_aussen),
        }

    @staticmethod
    def _is_ww_charging_sample(ww_pumpe: Any, sg_waermeanforderung_ww: Any) -> bool:
        """Return True when DHW charging pump or WW heat demand is active."""
        if ww_pumpe is True:
            return True
        p_val = _finite_float(ww_pumpe)
        if p_val is not None and p_val > 0.0:
            return True
        req_val = _finite_float(sg_waermeanforderung_ww)
        if req_val is not None and req_val > 0.0:
            return True
        return False

    @staticmethod
    def _analyze_ww_24h_temp(samples: Sequence[tuple[int, float]]) -> dict[str, Any]:
        """Compute 24h WW temperature min/max/delta with timestamps."""
        if not samples:
            return {
                "min": None,
                "min_ts": None,
                "max": None,
                "max_ts": None,
                "delta": None,
            }
        min_ts, min_raw = min(samples, key=lambda x: x[1])
        max_ts, max_raw = max(samples, key=lambda x: x[1])
        min_v = round(min_raw, 1)
        max_v = round(max_raw, 1)
        delta_v = round(max_v - min_v, 1)
        if delta_v == 0.0:
            delta_v = 0.0
        return {
            "min": min_v,
            "min_ts": min_ts,
            "max": max_v,
            "max_ts": max_ts,
            "delta": delta_v,
        }

    @staticmethod
    def _analyze_ww_night_loss(
        rows_scan: Sequence[Any],
        ts_ref: int,
        i_ww_temp: int = 10,
        i_ww_pumpe: int = 6,
        i_ww_req: int = 11,
    ) -> dict[str, Any]:
        """Measure undisturbed overnight WW tank standby cooling rate (23:00-04:00 or >=2h in 22:30-04:30)."""
        min_span_s = 7200  # 2 hours
        max_rise_k = 1.0

        dt_ref = datetime.fromtimestamp(ts_ref, tz=timezone.utc).astimezone(BERLIN_TZ)
        # Most recently completed local night window (23:00-04:00 Europe/Berlin):
        # >= 04:00 local time -> night ending today; < 04:00 -> night ending yesterday.
        end_day = dt_ref.date() if dt_ref.hour >= 4 else (dt_ref.date() - timedelta(days=1))
        start_day = end_day - timedelta(days=1)
        start_date_str = start_day.isoformat()
        end_date_str = end_day.isoformat()

        def _empty(status: str) -> dict[str, Any]:
            return {
                "status": status,
                "delta_k": None,
                "rate_k_h": None,
                "start_temp": None,
                "end_temp": None,
                "start_ts": None,
                "end_ts": None,
                "is_fallback": False,
                "start_date": start_date_str,
                "end_date": end_date_str,
            }

        primary_start_ts = int(
            datetime(start_day.year, start_day.month, start_day.day, 23, 0, tzinfo=BERLIN_TZ).timestamp()
        )
        primary_end_ts = int(
            datetime(end_day.year, end_day.month, end_day.day, 4, 0, tzinfo=BERLIN_TZ).timestamp()
        )
        ext_start_ts = int(
            datetime(start_day.year, start_day.month, start_day.day, 22, 30, tzinfo=BERLIN_TZ).timestamp()
        )
        ext_end_ts = min(
            int(datetime(end_day.year, end_day.month, end_day.day, 4, 30, tzinfo=BERLIN_TZ).timestamp()),
            ts_ref,
        )

        ext_rows: list[tuple[int, float | None, bool]] = []
        for r in rows_scan:
            ts = int(r[0])
            if ts < ext_start_ts:
                continue
            if ts > ext_end_ts:
                break
            temp_v = _finite_float(r[i_ww_temp])
            is_chg = TelemetryDB._is_ww_charging_sample(r[i_ww_pumpe], r[i_ww_req])
            ext_rows.append((ts, temp_v, is_chg))

        ext_temps = [(ts, t) for ts, t, _ in ext_rows if t is not None]
        if len(ext_temps) < 2 or (ext_temps[-1][0] - ext_temps[0][0]) < min_span_s:
            return _empty("insufficient")

        def _has_temp_rise(pts: Sequence[tuple[int, float]]) -> bool:
            running_min = pts[0][1]
            for _, t_val in pts[1:]:
                if t_val - running_min > max_rise_k + 1e-9:
                    return True
                if t_val < running_min:
                    running_min = t_val
            return False

        def _build_result(
            pts: Sequence[tuple[int, float]],
            status: str,
            is_fallback: bool,
        ) -> dict[str, Any]:
            start_ts, start_raw = pts[0]
            end_ts, end_raw = pts[-1]
            start_t = round(start_raw, 1)
            end_t = round(end_raw, 1)
            delta_k = round(end_t - start_t, 1)
            if delta_k == 0.0:
                delta_k = 0.0
            duration_h = (end_ts - start_ts) / 3600.0
            rate_k_h = round((end_raw - start_raw) / duration_h, 2)
            if rate_k_h == 0.0:
                rate_k_h = 0.0
            return {
                "status": status,
                "delta_k": delta_k,
                "rate_k_h": rate_k_h,
                "start_temp": start_t,
                "end_temp": end_t,
                "start_ts": start_ts,
                "end_ts": end_ts,
                "is_fallback": is_fallback,
                "start_date": start_date_str,
                "end_date": end_date_str,
            }

        # 1. Primary window: undisturbed 23:00-04:00 local time
        prim_rows = [row for row in ext_rows if primary_start_ts <= row[0] <= primary_end_ts]
        prim_has_charge = any(is_chg for _, _, is_chg in prim_rows)
        prim_temps = [(ts, t) for ts, t, _ in prim_rows if t is not None]
        if (
            not prim_has_charge
            and len(prim_temps) >= 2
            and (prim_temps[-1][0] - prim_temps[0][0]) >= min_span_s
            and not _has_temp_rise(prim_temps)
        ):
            return _build_result(prim_temps, status="ok", is_fallback=False)

        # 2. Fallback: longest uninterrupted charge-free & rise-free sub-interval (>= 2h) in 22:30-04:30
        charge_free_segments: list[list[tuple[int, float]]] = []
        cur_seg: list[tuple[int, float]] = []
        for ts, temp_v, is_chg in ext_rows:
            if is_chg:
                if cur_seg:
                    charge_free_segments.append(cur_seg)
                    cur_seg = []
            elif temp_v is not None:
                cur_seg.append((ts, temp_v))
        if cur_seg:
            charge_free_segments.append(cur_seg)

        best_sub: list[tuple[int, float]] | None = None
        best_span = -1

        for seg in charge_free_segments:
            n = len(seg)
            start_idx = 0
            while start_idx < n:
                running_min = seg[start_idx][1]
                trough_idx = start_idx
                rise_idx: int | None = None
                for k in range(start_idx + 1, n):
                    t_k = seg[k][1]
                    if t_k - running_min > max_rise_k + 1e-9:
                        rise_idx = k
                        break
                    if t_k < running_min:
                        running_min = t_k
                        trough_idx = k

                if rise_idx is None:
                    cand = seg[start_idx:]
                    if len(cand) >= 2:
                        span = cand[-1][0] - cand[0][0]
                        if span >= min_span_s and span >= best_span:
                            best_span = span
                            best_sub = cand
                    break

                if trough_idx > start_idx:
                    cand = seg[start_idx : trough_idx + 1]
                    span = cand[-1][0] - cand[0][0]
                    if span >= min_span_s and span >= best_span:
                        best_span = span
                        best_sub = cand

                peak_idx = rise_idx
                while peak_idx + 1 < n and seg[peak_idx + 1][1] >= seg[peak_idx][1]:
                    peak_idx += 1
                if peak_idx >= n - 1:
                    break
                start_idx = peak_idx

        if best_sub is not None:
            return _build_result(best_sub, status="fallback", is_fallback=True)
        return _empty("disturbed")

    @staticmethod
    def _analyze_ww_cycles_24h(
        rows_24h: Sequence[Any],
        ts_ref: int,
        i_ww_pumpe: int = 6,
        i_ww_req: int = 11,
        max_gap_s: int = 300,
    ) -> dict[str, Any]:
        """Group active WW charging polls in the last 24h into cycles with gap tolerance."""
        has_signal = False
        cycles: list[list[int]] = []  # [start_ts, last_active_ts, last_active_idx]

        for idx, r in enumerate(rows_24h):
            ts = int(r[0])
            raw_p = r[i_ww_pumpe]
            raw_req = r[i_ww_req]
            if (raw_p is not None and not isinstance(raw_p, bool)) or _finite_float(raw_req) is not None:
                has_signal = True
            if TelemetryDB._is_ww_charging_sample(raw_p, raw_req):
                if cycles and (ts - cycles[-1][1]) <= max_gap_s:
                    cycles[-1][1] = ts
                    cycles[-1][2] = idx
                else:
                    cycles.append([ts, ts, idx])

        if not has_signal:
            return {"count": None, "duration_min": None, "starts": []}
        if not cycles:
            return {"count": 0, "duration_min": 0.0, "starts": []}

        total_s = 0.0
        n_rows = len(rows_24h)
        for start_ts, last_ts, last_idx in cycles:
            if last_idx + 1 < n_rows:
                next_ts = int(rows_24h[last_idx + 1][0])
                gap_after = next_ts - last_ts
                tail_s = gap_after if 0 < gap_after <= max_gap_s else 60
            elif last_ts < ts_ref:
                gap_to_ref = ts_ref - last_ts
                tail_s = gap_to_ref if 0 < gap_to_ref <= max_gap_s else 60
            else:
                tail_s = 0 if last_ts > start_ts else 60
            total_s += (last_ts - start_ts) + tail_s

        return {
            "count": len(cycles),
            "duration_min": round(total_s / 60.0, 1),
            "starts": [c[0] for c in cycles],
        }

    def get_historical_context(self, now_ts: int | None = None) -> dict[str, Any]:
        """Compute cycling, 24h/7d balance, and gradient analytics from telemetry time series."""
        conn = self.connect()
        cur = conn.cursor()

        latest = cur.execute(
            "SELECT * FROM telemetry ORDER BY timestamp DESC LIMIT 1;"
        ).fetchone()
        if not latest:
            return {}

        ts_ref = now_ts or latest["timestamp"]
        if ts_ref < int(latest["timestamp"]):
            ref_row = (
                cur.execute(
                    "SELECT * FROM telemetry WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1;",
                    (ts_ref,),
                ).fetchone()
                or latest
            )
        else:
            ref_row = latest
        current_flamme = int(latest["flamme"] or 0)

        # 1. Flame transition (duration in current state)
        trans = cur.execute(
            "SELECT timestamp FROM telemetry WHERE timestamp <= ? AND flamme != ? ORDER BY timestamp DESC LIMIT 1;",
            (ts_ref, current_flamme),
        ).fetchone()
        if trans:
            first_current = cur.execute(
                "SELECT timestamp FROM telemetry WHERE timestamp > ? AND timestamp <= ? AND flamme = ? ORDER BY timestamp ASC LIMIT 1;",
                (trans[0], ts_ref, current_flamme),
            ).fetchone()
            flame_duration_min = (
                round((ts_ref - first_current[0]) / 60, 1)
                if first_current and first_current[0] is not None
                else round((ts_ref - trans[0]) / 60, 1)
            )
        else:
            first_all = cur.execute(
                "SELECT MIN(timestamp) FROM telemetry WHERE timestamp <= ?;", (ts_ref,)
            ).fetchone()
            flame_duration_min = (
                round((ts_ref - first_all[0]) / 60, 1)
                if first_all and first_all[0] is not None
                else None
            )

        # 2. 24h balance (starts, hours, avg run — reset-safe)
        t_24h = ts_ref - 86400
        row_24h = cur.execute(
            "SELECT timestamp, starts, betriebsstunden FROM telemetry WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1;",
            (t_24h,),
        ).fetchone()

        starts_24h = None
        hours_24h = None
        avg_run_24h_min = None
        if row_24h:
            delta_rows = cur.execute(
                "SELECT starts, betriebsstunden FROM telemetry WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC;",
                (int(row_24h["timestamp"]), ts_ref),
            ).fetchall()
            if latest["starts"] is not None and row_24h["starts"] is not None:
                starts_24h = max(
                    0, int(round(_accumulate_counter_delta([r["starts"] for r in delta_rows])))
                )
            if latest["betriebsstunden"] is not None and row_24h["betriebsstunden"] is not None:
                hours_24h = round(
                    _accumulate_counter_delta([r["betriebsstunden"] for r in delta_rows]), 2
                )
        if starts_24h is not None and starts_24h > 0 and hours_24h is not None:
            avg_run_24h_min = round((hours_24h * 60) / starts_24h, 1)

        avg_run_lifetime_min = None
        if latest["starts"] and latest["betriebsstunden"] and int(latest["starts"]) > 0:
            avg_run_lifetime_min = round(
                (float(latest["betriebsstunden"]) * 60) / int(latest["starts"]), 1
            )

        # 3. Unified 8-day primary-key scan: pressure windows, 24h anomalies, and weather/efficiency context
        t_7d = ts_ref - 7 * 86400
        t_8h = ts_ref - 8 * 3600

        dt_ref = datetime.fromtimestamp(ts_ref, tz=timezone.utc).astimezone(BERLIN_TZ)
        today_date = dt_ref.date()
        yesterday_date = today_date - timedelta(days=1)
        yesterday_str = yesterday_date.isoformat()
        win7_dates = [yesterday_date - timedelta(days=offset) for offset in range(6, -1, -1)]
        win7_start_date = win7_dates[0]
        win7_start_ts = int(
            datetime(win7_start_date.year, win7_start_date.month, win7_start_date.day, tzinfo=BERLIN_TZ).timestamp()
        )
        day_bounds: list[tuple[int, int]] = []
        for d in win7_dates:
            next_d = d + timedelta(days=1)
            d_start = int(datetime(d.year, d.month, d.day, tzinfo=BERLIN_TZ).timestamp())
            d_end = int(datetime(next_d.year, next_d.month, next_d.day, tzinfo=BERLIN_TZ).timestamp())
            day_bounds.append((d_start, d_end))

        scan_start_ts = min(t_7d, win7_start_ts)
        telem_cols = {
            str(col[1]) for col in cur.execute("PRAGMA table_info(telemetry);").fetchall()
        }
        ww_pumpe_expr = "ww_pumpe" if "ww_pumpe" in telem_cols else "NULL AS ww_pumpe"
        ww_temp_expr = "warmwasser_temp" if "warmwasser_temp" in telem_cols else "NULL AS warmwasser_temp"
        ww_req_expr = (
            "sg_waermeanforderung_ww"
            if "sg_waermeanforderung_ww" in telem_cols
            else "NULL AS sg_waermeanforderung_ww"
        )
        ww_kwh_expr = (
            "waermemenge_ww_kwh"
            if "waermemenge_ww_kwh" in telem_cols
            else "NULL AS waermemenge_ww_kwh"
        )
        hz_kwh_expr = (
            "waermemenge_heizen_kwh"
            if "waermemenge_heizen_kwh" in telem_cols
            else "NULL AS waermemenge_heizen_kwh"
        )
        ges_kwh_expr = (
            "waermemenge_kwh"
            if "waermemenge_kwh" in telem_cols
            else "NULL AS waermemenge_kwh"
        )

        rows_scan = cur.execute(
            f"""
            SELECT
                timestamp,
                wasserdruck_bar,
                vorlauf_temp,
                hk1_vorlauf_temp,
                hk1_status,
                ww_status,
                {ww_pumpe_expr},
                ww_push_aktiv,
                aussen_temp,
                hk1_raumsoll_normal,
                {ww_temp_expr},
                {ww_req_expr},
                {ww_kwh_expr},
                {hz_kwh_expr},
                {ges_kwh_expr}
            FROM telemetry
            WHERE timestamp BETWEEN ? AND ?
            ORDER BY timestamp ASC;
            """,
            (scan_start_ts, ts_ref),
        ).fetchall()

        poll_dates = [d + timedelta(days=1) for d in win7_dates]
        poll_day_bounds: list[tuple[int, int]] = []
        for pd in poll_dates:
            next_pd = pd + timedelta(days=1)
            pd_start = int(datetime(pd.year, pd.month, pd.day, tzinfo=BERLIN_TZ).timestamp())
            pd_end = int(datetime(next_pd.year, next_pd.month, next_pd.day, tzinfo=BERLIN_TZ).timestamp())
            poll_day_bounds.append((pd_start, pd_end))

        rows_7d: list[sqlite3.Row] = []
        rows_24h: list[sqlite3.Row] = []
        aussen_24h_vals: list[float] = []
        aussen_7d_vals: list[float] = []
        ww_temp_24h_samples: list[tuple[int, float]] = []
        day_aussen_vals: list[list[float]] = [[] for _ in win7_dates]
        day_raum_vals: list[list[float]] = [[] for _ in win7_dates]
        poll_day_ww_samples: list[list[tuple[int, float]]] = [[] for _ in poll_dates]
        poll_day_hz_samples: list[list[tuple[int, float]]] = [[] for _ in poll_dates]
        poll_day_ges_samples: list[list[tuple[int, float]]] = [[] for _ in poll_dates]

        day_idx = 0
        poll_day_idx = 0
        n_days = len(day_bounds)
        isfinite = math.isfinite
        for r in rows_scan:
            ts = int(r[0])
            if ts >= t_7d:
                rows_7d.append(r)
            if ts >= t_24h:
                rows_24h.append(r)
                raw_ww_t = r[10]
                if raw_ww_t is not None and not isinstance(raw_ww_t, bool):
                    wt_f = raw_ww_t if isinstance(raw_ww_t, float) else float(raw_ww_t)
                    if isfinite(wt_f):
                        ww_temp_24h_samples.append((ts, wt_f))

            raw_aussen = r[8]
            if raw_aussen is None or isinstance(raw_aussen, bool):
                aussen_val: float | None = None
            else:
                a_f = raw_aussen if isinstance(raw_aussen, float) else float(raw_aussen)
                aussen_val = a_f if isfinite(a_f) else None
            if aussen_val is not None:
                if ts >= t_7d:
                    aussen_7d_vals.append(aussen_val)
                if ts >= t_24h:
                    aussen_24h_vals.append(aussen_val)

            while day_idx < n_days and ts >= day_bounds[day_idx][1]:
                day_idx += 1
            if day_idx < n_days and day_bounds[day_idx][0] <= ts < day_bounds[day_idx][1]:
                if aussen_val is not None:
                    day_aussen_vals[day_idx].append(aussen_val)
                raw_raum = r[9]
                if raw_raum is not None and not isinstance(raw_raum, bool):
                    r_f = raw_raum if isinstance(raw_raum, float) else float(raw_raum)
                    if isfinite(r_f):
                        day_raum_vals[day_idx].append(r_f)

            while poll_day_idx < n_days and ts >= poll_day_bounds[poll_day_idx][1]:
                poll_day_idx += 1
            if (
                poll_day_idx < n_days
                and poll_day_bounds[poll_day_idx][0] <= ts < poll_day_bounds[poll_day_idx][1]
            ):
                raw_ww_kwh = r[12]
                if raw_ww_kwh is not None and not isinstance(raw_ww_kwh, bool):
                    wk_f = raw_ww_kwh if isinstance(raw_ww_kwh, float) else float(raw_ww_kwh)
                    if isfinite(wk_f) and wk_f >= 0.0:
                        poll_day_ww_samples[poll_day_idx].append((ts, wk_f))
                raw_hz_kwh = r[13]
                if raw_hz_kwh is not None and not isinstance(raw_hz_kwh, bool):
                    hk_f = raw_hz_kwh if isinstance(raw_hz_kwh, float) else float(raw_hz_kwh)
                    if isfinite(hk_f) and hk_f >= 0.0:
                        poll_day_hz_samples[poll_day_idx].append((ts, hk_f))
                raw_ges_kwh = r[14]
                if raw_ges_kwh is not None and not isinstance(raw_ges_kwh, bool):
                    gk_f = raw_ges_kwh if isinstance(raw_ges_kwh, float) else float(raw_ges_kwh)
                    if isfinite(gk_f) and gk_f >= 0.0:
                        poll_day_ges_samples[poll_day_idx].append((ts, gk_f))

        prepared_7d = self._prepare_pressure_analysis(rows_7d)
        p_24h = self._summarize_pressure_window(prepared_7d, ts_start=t_24h)
        p_8h = self._summarize_pressure_window(prepared_7d, ts_start=t_8h)
        p_7d = self._summarize_pressure_window(prepared_7d, ts_start=None)
        p_24h_anomalies = self._evaluate_24h_pressure_anomalies(rows_24h)
        ww_temp_24h = self._analyze_ww_24h_temp(ww_temp_24h_samples)
        ww_night_loss = self._analyze_ww_night_loss(rows_scan, ts_ref)
        ww_cycles_24h = self._analyze_ww_cycles_24h(rows_24h, ts_ref)

        def _temp_stats(vals: Sequence[float]) -> tuple[float | None, float | None, float | None]:
            if not vals:
                return None, None, None
            return (
                round(sum(vals) / len(vals), 2),
                round(min(vals), 2),
                round(max(vals), 2),
            )

        aussen_temp_24h_avg, aussen_temp_24h_min, aussen_temp_24h_max = _temp_stats(aussen_24h_vals)
        aussen_temp_7d_avg, aussen_temp_7d_min, aussen_temp_7d_max = _temp_stats(aussen_7d_vals)

        y_aussen_vals = day_aussen_vals[-1]
        aussen_temp_yesterday_samples = len(y_aussen_vals)
        aussen_temp_yesterday_avg, aussen_temp_yesterday_min, aussen_temp_yesterday_max = _temp_stats(
            y_aussen_vals
        )

        tag_by_day: dict[str, float] = {}
        ww_tag_by_day: dict[str, float] = {}
        ges_tag_by_day: dict[str, float] = {}
        try:
            tag_rows = cur.execute(
                """
                SELECT datum, kategorie, kwh
                FROM waermemenge_tag
                WHERE kategorie IN ('Heizung', 'Warmwasser', 'Gesamt') AND datum BETWEEN ? AND ?;
                """,
                (win7_start_date.isoformat(), yesterday_str),
            ).fetchall()
        except sqlite3.OperationalError:
            tag_rows = []
        for tr in tag_rows:
            kwh_val = _finite_float(tr["kwh"])
            if kwh_val is not None and kwh_val >= 0.0:
                if tr["kategorie"] == "Heizung":
                    tag_by_day[str(tr["datum"])] = kwh_val
                elif tr["kategorie"] == "Warmwasser":
                    ww_tag_by_day[str(tr["datum"])] = kwh_val
                elif tr["kategorie"] == "Gesamt":
                    ges_tag_by_day[str(tr["datum"])] = kwh_val

        # Unified daily heat deduplication (Heizung, Warmwasser, Gesamt):
        # Prefer waermemenge_tag SSOT; when missing, fall back strictly to stable daytime
        # polls (00:15..22:45 Europe/Berlin) of the following poll day via _extract_stable_day_plateaus().
        heating_kwh_yesterday: float | None = None
        ww_kwh_yesterday: float | None = None
        gesamt_kwh_yesterday: float | None = None
        ww_daily_values: list[float] = []
        hz_by_day_resolved: list[float | None] = []

        for idx, d in enumerate(win7_dates):
            d_str = d.isoformat()
            if d_str in tag_by_day:
                day_hz_kwh: float | None = round(tag_by_day[d_str], 2)
            else:
                day_hz_kwh = self._extract_stable_metric_from_poll_samples(
                    poll_day_hz_samples[idx], poll_dates[idx]
                )
            hz_by_day_resolved.append(day_hz_kwh)

            if d_str in ww_tag_by_day:
                day_ww_kwh: float | None = round(ww_tag_by_day[d_str], 2)
            else:
                day_ww_kwh = self._extract_stable_metric_from_poll_samples(
                    poll_day_ww_samples[idx], poll_dates[idx]
                )

            if d == yesterday_date:
                heating_kwh_yesterday = day_hz_kwh
                ww_kwh_yesterday = day_ww_kwh
                if d_str in ges_tag_by_day:
                    gesamt_kwh_yesterday = round(ges_tag_by_day[d_str], 2)
                else:
                    day_ges_kwh = self._extract_stable_metric_from_poll_samples(
                        poll_day_ges_samples[idx], poll_dates[idx]
                    )
                    if day_ges_kwh is not None:
                        gesamt_kwh_yesterday = day_ges_kwh
                    elif day_hz_kwh is not None and day_ww_kwh is not None:
                        gesamt_kwh_yesterday = round(day_hz_kwh + day_ww_kwh, 2)

            if day_ww_kwh is not None and day_ww_kwh > 0.0:
                ww_daily_values.append(day_ww_kwh)

        ww_kwh_7d_days = len(ww_daily_values)
        ww_kwh_7d_avg = (
            round(sum(ww_daily_values) / ww_kwh_7d_days, 2) if ww_kwh_7d_days > 0 else None
        )

        heating_index_yesterday: float | None = None
        heating_index_yesterday_dt: float | None = None
        heating_index_yesterday_clamped = False
        heating_index_yesterday_raum_ref: float | None = None
        daily_indices: list[float] = []

        for idx, d in enumerate(win7_dates):
            day_kwh = hz_by_day_resolved[idx]
            day_eff = self._compute_daily_heating_efficiency(
                day_aussen_vals[idx],
                day_raum_vals[idx],
                day_kwh,
            )
            if day_eff is None:
                continue

            if d == yesterday_date:
                heating_index_yesterday_raum_ref = day_eff["t_raum_ref_c"]
                heating_index_yesterday_dt = day_eff["delta_t_k"]
                heating_index_yesterday_clamped = day_eff["clamped"]
                heating_index_yesterday = day_eff["index_kwh_k"]

            if day_kwh is not None and day_kwh > 0.0 and day_eff["raw_index"] is not None:
                daily_indices.append(day_eff["raw_index"])

        heating_index_7d_days = len(daily_indices)
        heating_index_7d_avg = (
            round(sum(daily_indices) / heating_index_7d_days, 2) if heating_index_7d_days > 0 else None
        )

        # 4. 15 min gradient
        t_15m = ts_ref - 900
        row_15m = cur.execute(
            "SELECT vorlauf_temp, hk1_vorlauf_temp FROM telemetry WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1;",
            (t_15m,),
        ).fetchone()

        grad_kessel_15m = None
        grad_hk1_15m = None
        if row_15m and latest["vorlauf_temp"] is not None and row_15m["vorlauf_temp"] is not None:
            grad_kessel_15m = round(float(latest["vorlauf_temp"]) - float(row_15m["vorlauf_temp"]), 1)
        if row_15m and latest["hk1_vorlauf_temp"] is not None and row_15m["hk1_vorlauf_temp"] is not None:
            grad_hk1_15m = round(
                float(latest["hk1_vorlauf_temp"]) - float(row_15m["hk1_vorlauf_temp"]), 1
            )

        return {
            "current_flamme": current_flamme,
            "flame_duration_min": flame_duration_min,
            "starts_24h": starts_24h,
            "hours_24h": hours_24h,
            "avg_run_24h_min": avg_run_24h_min,
            "avg_run_lifetime_min": avg_run_lifetime_min,
            "pressure_24h_min": p_24h["raw_min"],
            "pressure_24h_min_ts": p_24h["raw_min_ts"],
            "pressure_24h_min_temp": p_24h["raw_min_temp"],
            "pressure_24h_max": p_24h["raw_max"],
            "pressure_24h_max_ts": p_24h["raw_max_ts"],
            "pressure_24h_max_temp": p_24h["raw_max_temp"],
            "pressure_24h_delta": p_24h["raw_delta"],
            "pressure_clean_24h_min": p_24h["clean_min"],
            "pressure_clean_24h_min_ts": p_24h["clean_min_ts"],
            "pressure_clean_24h_min_temp": p_24h["clean_min_temp"],
            "pressure_clean_24h_max": p_24h["clean_max"],
            "pressure_clean_24h_max_ts": p_24h["clean_max_ts"],
            "pressure_clean_24h_max_temp": p_24h["clean_max_temp"],
            "pressure_clean_24h_delta": p_24h["clean_delta"],
            "pressure_drops_24h": p_24h["drops"],
            "pressure_drops_count_24h": p_24h["drops_count"],
            "pressure_8h_min": p_8h["raw_min"],
            "pressure_8h_min_ts": p_8h["raw_min_ts"],
            "pressure_8h_min_temp": p_8h["raw_min_temp"],
            "pressure_8h_max": p_8h["raw_max"],
            "pressure_8h_max_ts": p_8h["raw_max_ts"],
            "pressure_8h_max_temp": p_8h["raw_max_temp"],
            "pressure_8h_delta": p_8h["raw_delta"],
            "pressure_clean_8h_min": p_8h["clean_min"],
            "pressure_clean_8h_min_ts": p_8h["clean_min_ts"],
            "pressure_clean_8h_min_temp": p_8h["clean_min_temp"],
            "pressure_clean_8h_max": p_8h["clean_max"],
            "pressure_clean_8h_max_ts": p_8h["clean_max_ts"],
            "pressure_clean_8h_max_temp": p_8h["clean_max_temp"],
            "pressure_clean_8h_delta": p_8h["clean_delta"],
            "pressure_drops_8h": p_8h["drops"],
            "pressure_drops_count_8h": p_8h["drops_count"],
            "pressure_7d_min": p_7d["raw_min"],
            "pressure_7d_max": p_7d["raw_max"],
            "pressure_7d_delta": p_7d["raw_delta"],
            "pressure_clean_7d_min": p_7d["clean_min"],
            "pressure_clean_7d_max": p_7d["clean_max"],
            "pressure_clean_7d_delta": p_7d["clean_delta"],
            "pressure_drops_7d": p_7d["drops"],
            "pressure_drops_count_7d": p_7d["drops_count"],
            "grad_kessel_15m": grad_kessel_15m,
            "grad_hk1_15m": grad_hk1_15m,
            "yesterday_date": yesterday_str,
            "aussen_temp_yesterday_avg": aussen_temp_yesterday_avg,
            "aussen_temp_yesterday_min": aussen_temp_yesterday_min,
            "aussen_temp_yesterday_max": aussen_temp_yesterday_max,
            "aussen_temp_yesterday_samples": aussen_temp_yesterday_samples,
            "aussen_temp_24h_avg": aussen_temp_24h_avg,
            "aussen_temp_24h_min": aussen_temp_24h_min,
            "aussen_temp_24h_max": aussen_temp_24h_max,
            "aussen_temp_7d_avg": aussen_temp_7d_avg,
            "aussen_temp_7d_min": aussen_temp_7d_min,
            "aussen_temp_7d_max": aussen_temp_7d_max,
            "heating_kwh_yesterday": heating_kwh_yesterday,
            "gesamt_kwh_yesterday": gesamt_kwh_yesterday,
            "heating_index_yesterday": heating_index_yesterday,
            "heating_index_yesterday_dt": heating_index_yesterday_dt,
            "heating_index_yesterday_clamped": heating_index_yesterday_clamped,
            "heating_index_yesterday_raum_ref": heating_index_yesterday_raum_ref,
            "heating_index_7d_avg": heating_index_7d_avg,
            "heating_index_7d_days": heating_index_7d_days,
            "pressure_24h_anomaly_count": p_24h_anomalies["anomaly_count"],
            "pressure_24h_crit_low_count": p_24h_anomalies["crit_low_count"],
            "pressure_24h_low_count": p_24h_anomalies["low_count"],
            "pressure_24h_high_count": p_24h_anomalies["high_count"],
            "pressure_24h_anomaly_min_bar": p_24h_anomalies["anomaly_min_bar"],
            "pressure_24h_anomaly_max_bar": p_24h_anomalies["anomaly_max_bar"],
            "ww_temp_24h_min": ww_temp_24h["min"],
            "ww_temp_24h_min_ts": ww_temp_24h["min_ts"],
            "ww_temp_24h_max": ww_temp_24h["max"],
            "ww_temp_24h_max_ts": ww_temp_24h["max_ts"],
            "ww_temp_24h_delta": ww_temp_24h["delta"],
            "ww_night_loss_status": ww_night_loss["status"],
            "ww_night_loss_delta_k": ww_night_loss["delta_k"],
            "ww_night_loss_rate_k_h": ww_night_loss["rate_k_h"],
            "ww_night_loss_start_temp": ww_night_loss["start_temp"],
            "ww_night_loss_end_temp": ww_night_loss["end_temp"],
            "ww_night_loss_start_ts": ww_night_loss["start_ts"],
            "ww_night_loss_end_ts": ww_night_loss["end_ts"],
            "ww_night_loss_is_fallback": ww_night_loss["is_fallback"],
            "ww_night_loss_start_date": ww_night_loss["start_date"],
            "ww_night_loss_end_date": ww_night_loss["end_date"],
            "ww_cycles_24h_count": ww_cycles_24h["count"],
            "ww_cycles_24h_duration_min": ww_cycles_24h["duration_min"],
            "ww_cycles_24h_starts": ww_cycles_24h["starts"],
            "ww_kwh_yesterday": ww_kwh_yesterday,
            "ww_kwh_7d_avg": ww_kwh_7d_avg,
            "ww_kwh_7d_days": ww_kwh_7d_days,
        }

    def get_heating_efficiency(self, now_ts: int | None = None) -> dict[str, Any]:
        """Compute weather-normalized daily and monthly heating efficiency analytics (ADR 0006)."""
        conn = self.connect()
        cur = conn.cursor()

        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        dt_ref = datetime.fromtimestamp(ref_ts, tz=timezone.utc).astimezone(BERLIN_TZ)
        today_date = dt_ref.date()
        today_berlin = today_date.isoformat()
        yesterday_date = today_date - timedelta(days=1)
        yesterday_str = yesterday_date.isoformat()

        season_start_year = yesterday_date.year if yesterday_date.month >= 9 else yesterday_date.year - 1
        season_start_date = date(season_start_year, 9, 1)
        season_start = season_start_date.isoformat()
        season_label = f"{season_start_year}/{str(season_start_year + 1)[-2:]}"

        cache_sig: tuple[Any, ...] | None = None
        if now_ts is None:
            tag_sig_row = cur.execute(
                """
                SELECT COUNT(*), COALESCE(MAX(updated_at), 0), COALESCE(SUM(kwh), 0.0)
                FROM waermemenge_tag
                WHERE kategorie = 'Heizung' AND datum < ? AND kwh > 0;
                """,
                (today_berlin,),
            ).fetchone()
            try:
                maint_sig_row = cur.execute(
                    """
                    SELECT COUNT(*), COALESCE(MAX(timestamp), 0)
                    FROM system_events
                    WHERE event_type = 'maintenance';
                    """
                ).fetchone()
            except sqlite3.OperationalError:
                maint_sig_row = (0, 0)
            cache_sig = (
                today_berlin,
                int(tag_sig_row[0] or 0) if tag_sig_row else 0,
                int(tag_sig_row[1] or 0) if tag_sig_row else 0,
                round(float(tag_sig_row[2] or 0.0), 2) if tag_sig_row else 0.0,
                int(maint_sig_row[0] or 0) if maint_sig_row else 0,
                int(maint_sig_row[1] or 0) if maint_sig_row else 0,
            )
            with self._conn_lock:
                cached_entry = self._efficiency_cache
            if cached_entry is not None and cached_entry[0] == cache_sig:
                cached_payload = copy.deepcopy(cached_entry[1])
                cached_payload["generated_at"] = ref_ts
                return cached_payload

        t0 = time.perf_counter()

        tag_rows = cur.execute(
            """
            SELECT datum, kwh
            FROM waermemenge_tag
            WHERE kategorie = 'Heizung' AND datum < ? AND kwh > 0
            ORDER BY datum ASC;
            """,
            (today_berlin,),
        ).fetchall()

        candidate_days: list[tuple[str, int, int, float]] = []
        for tr in tag_rows:
            d_str = str(tr["datum"] or "").strip()
            kwh_val = _finite_float(tr["kwh"])
            if not d_str or d_str >= today_berlin or kwh_val is None or kwh_val <= 0.0:
                continue
            try:
                d_obj = date.fromisoformat(d_str)
            except ValueError:
                continue
            next_d = d_obj + timedelta(days=1)
            d_start_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=BERLIN_TZ).timestamp())
            d_end_ts = int(datetime(next_d.year, next_d.month, next_d.day, tzinfo=BERLIN_TZ).timestamp())
            candidate_days.append((d_str, d_start_ts, d_end_ts, kwh_val))

        n_cand = len(candidate_days)
        day_aussen_vals: list[list[float]] = [[] for _ in range(n_cand)]
        day_raum_vals: list[list[float]] = [[] for _ in range(n_cand)]

        if n_cand > 0:
            first_d_start_ts = candidate_days[0][1]
            today_start_ts = int(
                datetime(today_date.year, today_date.month, today_date.day, tzinfo=BERLIN_TZ).timestamp()
            )
            telem_rows = cur.execute(
                """
                SELECT timestamp, aussen_temp, hk1_raumsoll_normal
                FROM telemetry
                WHERE timestamp >= ? AND timestamp < ?
                ORDER BY timestamp ASC;
                """,
                (first_d_start_ts, today_start_ts),
            ).fetchall()

            cand_idx = 0
            isfinite = math.isfinite
            for r in telem_rows:
                ts = int(r[0])
                while cand_idx < n_cand and ts >= candidate_days[cand_idx][2]:
                    cand_idx += 1
                if cand_idx >= n_cand:
                    break
                if ts < candidate_days[cand_idx][1]:
                    continue
                raw_aussen = r[1]
                if raw_aussen is not None and not isinstance(raw_aussen, bool):
                    a_f = raw_aussen if isinstance(raw_aussen, float) else float(raw_aussen)
                    if isfinite(a_f):
                        day_aussen_vals[cand_idx].append(a_f)
                raw_raum = r[2]
                if raw_raum is not None and not isinstance(raw_raum, bool):
                    r_f = raw_raum if isinstance(raw_raum, float) else float(raw_raum)
                    if isfinite(r_f):
                        day_raum_vals[cand_idx].append(r_f)

        all_evaluated_daily: list[dict[str, Any]] = []
        # (d_str, kwh_val, raw_avg_out, raw_index)
        evaluated_records: list[tuple[str, float, float, float]] = []

        for idx, (d_str, _d_start_ts, _d_end_ts, kwh_val) in enumerate(candidate_days):
            day_eff = self._compute_daily_heating_efficiency(
                day_aussen_vals[idx],
                day_raum_vals[idx],
                kwh_val,
            )
            if day_eff is None or day_eff["raw_index"] is None or day_eff["index_kwh_k"] is None:
                continue
            evaluated_records.append(
                (
                    d_str,
                    kwh_val,
                    float(day_eff["raw_avg_out"]),
                    float(day_eff["raw_index"]),
                )
            )
            all_evaluated_daily.append(
                {
                    "datum": d_str,
                    "heating_kwh": round(kwh_val, 2),
                    "avg_outdoor_temp_c": day_eff["avg_outdoor_temp_c"],
                    "t_raum_ref_c": day_eff["t_raum_ref_c"],
                    "delta_t_k": day_eff["delta_t_k"],
                    "clamped": day_eff["clamped"],
                    "index_kwh_k": day_eff["index_kwh_k"],
                    "aussen_samples": day_eff["aussen_samples"],
                }
            )

        win7_start_str = (yesterday_date - timedelta(days=6)).isoformat()
        win30_start_str = (yesterday_date - timedelta(days=29)).isoformat()
        daily_min_date = min(season_start, win30_start_str)
        n_eval = len(all_evaluated_daily)
        daily = [
            item
            for i, item in enumerate(all_evaluated_daily)
            if item["datum"] >= daily_min_date or i >= (n_eval - 30)
        ]

        indices_7d = [
            raw_idx
            for d_str, _kwh, _avg_out, raw_idx in evaluated_records
            if win7_start_str <= d_str <= yesterday_str
        ]
        indices_30d = [
            raw_idx
            for d_str, _kwh, _avg_out, raw_idx in evaluated_records
            if win30_start_str <= d_str <= yesterday_str
        ]
        indices_season = [
            raw_idx
            for d_str, _kwh, _avg_out, raw_idx in evaluated_records
            if season_start <= d_str <= yesterday_str
        ]

        days_7d = len(indices_7d)
        avg_7d_kwh_k = round(sum(indices_7d) / days_7d, 2) if days_7d > 0 else None
        days_30d = len(indices_30d)
        avg_30d_kwh_k = round(sum(indices_30d) / days_30d, 2) if days_30d > 0 else None
        days_season = len(indices_season)
        avg_season_kwh_k = round(sum(indices_season) / days_season, 2) if days_season > 0 else None

        deviation_pct: float | None = None
        status = "insufficient_baseline"
        status_label = "Aufbau"
        if (
            days_30d >= 8
            and avg_7d_kwh_k is not None
            and avg_7d_kwh_k > 0.0
            and avg_30d_kwh_k is not None
            and avg_30d_kwh_k > 0.0
        ):
            deviation_pct = round(((avg_7d_kwh_k - avg_30d_kwh_k) / avg_30d_kwh_k) * 100.0, 1)
            if deviation_pct == 0.0:
                deviation_pct = 0.0
            if abs(deviation_pct) <= 10.0:
                status = "normal"
                status_label = "Normalbereich"
            elif deviation_pct < -10.0:
                status = "improved"
                status_label = "Sparsamer"
            else:
                status = "elevated"
                status_label = "Erhöht"

        month_buckets: dict[str, list[tuple[float, float, float]]] = {}
        for d_str, kwh_val, raw_avg_out, raw_idx in evaluated_records:
            monat = d_str[:7]
            month_buckets.setdefault(monat, []).append((kwh_val, raw_avg_out, raw_idx))

        months_asc: list[dict[str, Any]] = []
        prev_avg_idx: float | None = None
        for monat in sorted(month_buckets.keys()):
            items = month_buckets[monat]
            h_days = len(items)
            m_avg_out = round(sum(it[1] for it in items) / h_days, 1)
            m_kwh = round(sum(it[0] for it in items), 2)
            cur_avg_idx = round(sum(it[2] for it in items) / h_days, 2)
            if prev_avg_idx is not None and prev_avg_idx > 0.0:
                trend_pct: float | None = round(((cur_avg_idx - prev_avg_idx) / prev_avg_idx) * 100.0, 1)
                if trend_pct == 0.0:
                    trend_pct = 0.0
            else:
                trend_pct = None
            prev_avg_idx = cur_avg_idx
            months_asc.append(
                {
                    "monat": monat,
                    "label": _format_month_label(monat),
                    "heating_days": h_days,
                    "avg_outdoor_temp_c": m_avg_out,
                    "heating_kwh": m_kwh,
                    "avg_index_kwh_k": cur_avg_idx,
                    "trend_pct": trend_pct,
                }
            )
        months = list(reversed(months_asc))

        markers_by_date: dict[str, dict[str, str]] = {}
        last_maint = PLANT_MASTER_DATA.get("last_maintenance")
        raw_maint_date = ""
        if isinstance(last_maint, Mapping):
            raw_maint_date = str(last_maint.get("date") or last_maint.get("datum") or "").strip()
        elif isinstance(last_maint, str):
            raw_maint_date = last_maint.strip()
        if raw_maint_date:
            iso_maint_date: str | None = None
            display_maint_date = raw_maint_date
            parts_dot = raw_maint_date.split(".")
            if len(parts_dot) == 3 and all(p.isdigit() for p in parts_dot):
                dd, mm, yyyy = parts_dot
                yyyy_full = f"20{yyyy}" if len(yyyy) == 2 else yyyy.zfill(4)
                iso_maint_date = f"{yyyy_full}-{mm.zfill(2)}-{dd.zfill(2)}"
                display_maint_date = f"{dd.zfill(2)}.{mm.zfill(2)}.{yyyy_full}"
            elif len(raw_maint_date) == 10 and raw_maint_date[4] == "-" and raw_maint_date[7] == "-":
                iso_maint_date = raw_maint_date
                yyyy, mm, dd = raw_maint_date.split("-")
                display_maint_date = f"{dd}.{mm}.{yyyy}"
            if iso_maint_date:
                markers_by_date[iso_maint_date] = {
                    "datum": iso_maint_date,
                    "short_label": "W1",
                    "title": f"W1-Wartung ({display_maint_date})",
                }

        try:
            maint_rows = cur.execute(
                """
                SELECT timestamp, note
                FROM system_events
                WHERE event_type = 'maintenance'
                ORDER BY timestamp ASC, id ASC;
                """
            ).fetchall()
        except sqlite3.OperationalError:
            maint_rows = []
        for mr in maint_rows:
            ts_val = int(mr["timestamp"] or 0)
            if ts_val <= 0:
                continue
            ev_date = (
                datetime.fromtimestamp(ts_val, tz=timezone.utc)
                .astimezone(BERLIN_TZ)
                .date()
                .isoformat()
            )
            if ev_date in markers_by_date:
                continue
            note_str = str(mr["note"] or "").strip()
            short_lbl = "W1" if "w1" in note_str.lower() else "Wartung"
            markers_by_date[ev_date] = {
                "datum": ev_date,
                "short_label": short_lbl,
                "title": note_str[:60] if note_str else f"{short_lbl} ({ev_date})",
            }
        markers = [markers_by_date[d] for d in sorted(markers_by_date.keys())]

        payload: dict[str, Any] = {
            "generated_at": ref_ts,
            "today_berlin": today_berlin,
            "season_label": season_label,
            "season_start": season_start,
            "summary": {
                "avg_7d_kwh_k": avg_7d_kwh_k,
                "days_7d": days_7d,
                "avg_30d_kwh_k": avg_30d_kwh_k,
                "days_30d": days_30d,
                "avg_season_kwh_k": avg_season_kwh_k,
                "days_season": days_season,
                "deviation_pct": deviation_pct,
                "status": status,
                "status_label": status_label,
            },
            "daily": daily,
            "months": months,
            "markers": markers,
        }

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.debug(
            "heating efficiency computed (cold): today=%s, evaluated_days=%d, months=%d, elapsed_ms=%.2f",
            today_berlin,
            len(daily),
            len(months),
            elapsed_ms,
        )

        if now_ts is None and cache_sig is not None:
            with self._conn_lock:
                self._efficiency_cache = (cache_sig, copy.deepcopy(payload))

        return payload



