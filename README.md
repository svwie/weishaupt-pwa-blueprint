# pwa-heizung — Weishaupt Smart Heating PWA (As-is Blueprint)

> [!IMPORTANT]
> **As-is Blueprint (Fork & Adapt with AI):** This repository is a scrubbed copy of a personal home setup, shared as an honest template to fork and adapt to your own heating system (e.g. with a coding agent). There is **no support**, **no feature requests**, and intentionally **no generic configuration UI**. Use at your own risk — especially when performing write operations on the boiler bus or changing installer-level settings.

Lean, self-contained Progressive Web App (PWA) and telemetry daemon for monitoring, analyzing, and controlling a Weishaupt gas condensing boiler (**WTC-GW 15-B** with **WEM-SG**) over the local `CanApiJson` HTTP/1.0 interface — without Home Assistant or cloud dependencies.

See [`architecture.md`](architecture.md) for the full system, protocol, database, and security specification.

<table>
  <tr>
    <td align="center">
      <img src="screenshots/overview-mobile.png" width="260" alt="Mobile Overview — Thermal Dial, KPI Widgets, and 4-Node Hydraulics SVG" />
      <br /><sub>Overview (Mobile)</sub>
    </td>
    <td align="center">
      <img src="screenshots/curve-mobile.png" width="260" alt="Mobile Heating Curve — Multi-Preset SVG and Derived Schedule" />
      <br /><sub>Heating Curve &amp; Schedule (Mobile)</sub>
    </td>
  </tr>
</table>

<p>
  <img src="screenshots/analytics-desktop.png" width="760" alt="Desktop Analytics — Left Sidebar, uPlot Time Series, and Condensing Rate" />
</p>

---

## Technical Highlights

* **Raw-TCP HTTP/1.0 CAPI Client & `CM=0x05` Lockout Guard (`capi.py`, `collector.py`)**: A single `asyncio.Lock` serializes all requests to the boiler's resource-constrained Sevenstax embedded web server (`Connection: close`, `latin1` decoding, incremental `raw_decode` when `Content-Length` is omitted, write prioritization, `ACK` + read-back verification). Gateway lockout detection (`healthy`/`degraded`/`locked`) guards against the known Weishaupt slot exhaustion bug (`kraiz/hassio-weishaupt#15`) and never persists partial poll frames.
* **WEM Midnight Rollover & Counter-Reset Fix (`db.py`)**: A rollover guard window (`22:45–00:15` `Europe/Berlin`), plateau detection for mid-day boiler reboots, and VPT daily thermal integral cross-checks prevent corrupted daily heat energy totals when the boiler rolls over early.
* **Bus-Free Schedule Reconstruction (`schedule.py`)**: Derives effective weekly switching schedules (`HK1` & `WW`) in 15-minute slots purely from the last 28 days of persisted SQLite telemetry — requiring **zero extra bus requests**.
* **AI Markdown Export Engine (`exporter.py`)**: One-click dialog (optionally preceded by a fresh live poll) generating a structured Markdown report (4-bullet `Management Summary` + 7 sections including 45-register dump, weather-normalized Heating Efficiency Index `kWh/K`, 3-point median pressure filtering, and DHW standby night-loss analysis) ready to paste into an LLM chat.
* **Zero-Tailwind / Zero-Build Apple-Native PWA (`client/`)**: Plain HTML5, 7 CSS Cascade Layers, 10 ES6 modules, locally vendored `uPlot 1.6.31`, interactive 4-node hydraulic SVG, 13 contextual `ⓘ` help dialogs, W3C Web Push (`pywebpush`), and 180s alert debouncing (`alert_manager.py`).
* **Lean Read-Only Container (`Dockerfile`, `docker-compose.yml`)**: Single-process Python 3.12 (`aiohttp` + SQLite 3 WAL), ~30–42 MiB RSS (`mem_limit: 100m`, `pids_limit: 100`, `read_only: true`, `cap_drop: [ALL]`, non-root `appuser`, maintenance-safe `HEALTHCHECK`).

---

## Built-in Specifics (Intentionally Not Generalized)

This codebase reflects the exact house and boiler setup it was built for:

* **Boiler & Register Catalog**: Hard-wired to a Weishaupt **WTC-GW 15-B** + **WEM-SG** with **45 verified CAPI registers** (12 writable) for **1 heating circuit (`HK1`, `MI=02`)** and **1 domestic hot water tank (`MI=03`)**.
* **Water Pressure Guard for 4 Building Levels (~10 m Static Head)**: Calibrated for `1.50–1.85 bar` during heating, `1.30–1.85 bar` during DHW charging + `300 s` cooldown, short 3-way valve switching-impulse filtering (`0.85–1.29 bar` for `<= 2` samples), and low-pressure warnings (`< 1.20 bar`) to prevent air ingress at the attic automatic air vent.
* **Hydraulic Separator**: Baked into the 4-node hydraulic SVG and the separator offset (`ΔT` `0.0–2.0 K` optimal) KPIs.
* **Authentication Model**: Optional **Cloudflare Access** RS256 JWT verification (e.g. with Google OIDC, fail-closed when `REQUIRE_CF_ACCESS=1`) **or** local LAN mode (`REQUIRE_CF_ACCESS=0`) with open household controls and a **4-digit LAN-only Admin PIN** (gating heating curve edits and parameter rollback).
* **Frontend & UX**: Tuned for **iOS standalone PWA** usage (Liquid Glass chrome, `--ios-standalone-top-extra` safe-area clearance, Safari `<dialog>` and touch workarounds) plus a desktop sidebar layout (`>= 900 px`).
* **Language & Timezone**: The PWA interface, contextual help topics, and Markdown export are **in German** and target **`Europe/Berlin`** (`SCHEDULE_TZ` configures `schedule.py`; `db.py` and `exporter.py` use `Europe/Berlin`).

---

## Where You (or Your AI) Adapt First When Forking

| File(s) | What to adapt for your system |
|---|---|
| [`src/pwa_heizung/catalog.py`](src/pwa_heizung/catalog.py) | `PLANT_MASTER_DATA` (model, year, topology, maintenance log) and, for other Weishaupt models or `HK2`, the CAPI register table `PARAMETERS` and design outdoor temperature (`-14.0 °C`). |
| [`src/pwa_heizung/pressure_guard.py`](src/pwa_heizung/pressure_guard.py) & [`src/pwa_heizung/db.py`](src/pwa_heizung/db.py) | Water pressure thresholds (`1.50–1.85 bar` / `1.30–1.85 bar` / `1.20 bar`) to match your building's static head (e.g. ~0.2–0.3 bar lower for a 2-story house). |
| [`client/index.html`](client/index.html), [`client/assets/js/help.js`](client/assets/js/help.js) & [`client/assets/js/dialogs.js`](client/assets/js/dialogs.js) | Static fallback labels for plant metadata, nominal output (`15 kW`), pressure ranges, `<boiler-ip>:80` hint, and German UI/help copy. |
| `.env` (template: [`.env.example`](.env.example)) | `BOILER_HOST`, `BOILER_PASSWORD`, `NOMINAL_POWER_KW`/`MIN_POWER_KW`, plus auth mode (`REQUIRE_CF_ACCESS=0` + `ADMIN_PIN` for local LAN, or Cloudflare Access credentials). |
| [`docker-compose.yml`](docker-compose.yml) | Binds `127.0.0.1:3000:3000` by default; for reverse-proxy or `cloudflared` tunnel setups, uncomment the `expose` + external `proxy_net` block. |

---

## Boiler Prerequisites (Weishaupt WEM-SG)

The `WEM-SG` controller does **not** support running the WEM Cloud Portal and the local `CanApiJson` API simultaneously:

1. Open the **Installer level (`Fachmann`)** on the boiler display (default PIN: `11`).
2. Set `Inbetriebnahme` → `Netzwerk` → `WEM-Portal` to **`Aus` (Off)**.
3. Set `Inbetriebnahme` → `Netzwerk` → `JSON Schnittstelle` → parameter **`10.8.1`** to **`Ein` (On)**.

---

## Quick Start

### 1. Create configuration

```bash
cp .env.example .env
# For quick local LAN testing:
# BOILER_HOST=<your-boiler-ip>, BOILER_PASSWORD=..., REQUIRE_CF_ACCESS=0, ADMIN_PIN=1234
```

### 2. Run with Docker Compose

```bash
# On Linux hosts, ensure ./data is writable by the non-root container user (appuser, UID 10001):
mkdir -p data && sudo chown -R 10001:10001 data

docker compose up -d --build
# Reachable locally at http://127.0.0.1:3000
```

### 3. Local development & tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Full unit, API, DB, security, and frontend architecture test suite
.venv/bin/pytest -v

# Optional: Playwright E2E suite (requires `pip install -e ".[dev,e2e]"`)
.venv/bin/pytest -o addopts="" tests/test_e2e_playwright.py -v

# Local server (loads .env from repo root)
.venv/bin/python -m pwa_heizung.server
```

### Importing historical heat energy data (optional)

On startup, `TelemetryDB.init_schema()` automatically imports `data/waermemengen_monate.csv`, `data/waermemengen_jahre.csv`, `data/waermemengen_tage.csv`, or `data/DLOG_ACT.CSV` if present. A fictional format template is included at [`data/example_waermemengen_monate.csv`](data/example_waermemengen_monate.csv) (the `example_` prefix prevents automatic import).

---

## Project Structure

| Path | Contents |
|---|---|
| `src/pwa_heizung/` | Backend package (18 modules: `server.py`, `app.py`, `auth.py`, `capi.py`, `catalog.py`, `collector.py`, `config.py`, `db.py`, `pressure_guard.py`, `alert_manager.py`, `fault_codes.py`, `exporter.py`, `schedule.py`, `push.py`, `healthcheck.py`, `routes_*.py`). |
| `client/` | Standalone zero-Tailwind PWA (`index.html`, `manifest.json`, `service-worker.js`, `assets/app.css`, `assets/app.js`, `assets/theme-init.js`, 10 modules under `assets/js/`, `assets/vendor/uPlot.*`, `assets/icons/`). |
| `data/` | Local persistence directory (`.gitkeep` + fictional template `example_waermemengen_monate.csv`; real DBs, keys, and CSVs are gitignored). |
| `screenshots/` | Anonymized browser screenshots rendered against synthetic E2E mock data. |
| `scripts/` | Helper scripts (`e2e_server.py`, `generate_pwa_icons.py`, `discover_time_programs.py`). |
| `tests/` | Automated test suite (16 test modules including security and CSS architecture guards). |
| [`architecture.md`](architecture.md) | Detailed architecture, protocol, database, and security specification. |

---

## License

Released under the **MIT License** — see [`LICENSE`](LICENSE).
