# Architecture Specification: `pwa-heizung` (Weishaupt Smart Heating PWA)

> **Technical Architecture Reference** for the local Weishaupt telemetry, analytics, and control PWA (`WTC-GW 15-B` with `WEM-SG`).

---

## Table of Contents

1. [System Context & Network Topology](#1-system-context--network-topology)
2. [Backend & Module Architecture (`src/pwa_heizung/`)](#2-backend--module-architecture-srcpwa_heizung)
3. [CanApiJson Protocol, Bus Coordination & SG Slot Budget](#3-canapijson-protocol-bus-coordination--sg-slot-budget)
4. [Persistence, Retention & Analytics (`SQLite WAL`)](#4-persistence-retention--analytics-sqlite-wal)
5. [Frontend & PWA Architecture (`client/`, `pwa-heizung-v37`)](#5-frontend--pwa-architecture-client-pwa-heizung-v37)
6. [Security, Authentication & Alerting](#6-security-authentication--alerting)
7. [Deployment, Container Hardening & Backup](#7-deployment-container-hardening--backup)

---

## 1. System Context & Network Topology

`pwa-heizung` is a hardened **single-process lean stack** (Python 3.12 + `aiohttp` + SQLite 3 WAL + zero-Tailwind Vanilla ES6 PWA) with a `mem_limit: 100m` memory ceiling (typically ~30–42 MiB RSS) and zero external runtime CDN dependencies.

Because the local Weishaupt `CanApiJson` interface uses plaintext HTTP Basic Auth, isolating the boiler network is strongly recommended in production (for example, a dedicated VLAN or a direct `/30` point-to-point Ethernet link with IP forwarding disabled).

```mermaid
flowchart TD
  subgraph Boiler["Weishaupt Boiler (Isolated Link / LAN)"]
    WTC["Weishaupt WTC-GW 15-B + WEM-SG<br/>BOILER_HOST:80<br/>HTTP/1.0 CanApiJson (WEM Portal Off)"]
  end

  subgraph Host["Docker Host"]
    APP["Container: pwa-heizung (:3000)<br/>Non-Root appuser (10001) · read_only · 100m · 100 PIDs<br/>• aiohttp Micro-API & Static PWA<br/>• 60s TelemetryCollector & Priority CAPI Lock<br/>• AlertManager (180s Debounce) & Web Push"]
    PROXY["Optional: Reverse Proxy / Cloudflare Tunnel<br/>(e.g. cloudflared on internal network)"]
    DATA[("Host Bind ./data -> /app/data<br/>• telemetry.db (SQLite 3 WAL, 0600)<br/>• vapid_private_key.pem (0600)<br/>• optional: waermemengen_*.csv")]
  end

  subgraph Edge["Optional: Zero Trust Edge"]
    CF_EDGE["Cloudflare Access<br/>(OIDC + RS256 JWT)"]
  end

  subgraph Clients["Client Devices & Push Relays"]
    PWA["iOS PWA (< 900 px) / Desktop (>= 900 px)"]
    PUSH["Browser Push Gateways<br/>(Apple / FCM / Mozilla / WNS)"]
  end

  WTC <-->|"HTTP/1.0 CanApiJson"| APP
  APP <-->|"SQLite WAL I/O"| DATA
  APP -->|"HTTPS Web Push (SSRF Allowlist)"| PUSH
  PUSH --> PWA
  PWA <-->|"HTTPS (optional via Edge)"| CF_EDGE
  CF_EDGE <-->|"Tunnel / Proxy"| PROXY
  PROXY <-->|"http://pwa-heizung:3000"| APP
```

### Reference Plant Context (`PLANT_MASTER_DATA`)

| Attribute | Blueprint Reference |
|---|---|
| **Boiler** | Weishaupt `WTC-GW 15-B` (Version W, nominal `15.0 kW`, minimum `2.0 kW`) |
| **System Controller** | Weishaupt `WEM-SG` (WEM Portal disabled, parameter `10.8.1` JSON interface enabled) |
| **Hydraulics** | Hydraulic separator, autonomous HK1 pump (Grundfos UPM3 AUTO), 4 building levels (~10 m static head, automatic air vent in attic) |
| **Container Ingress** | Defaults to `127.0.0.1:3000:3000` (local / reverse proxy); alternatively `expose: ["3000"]` on a dedicated proxy network |

---

## 2. Backend & Module Architecture (`src/pwa_heizung/`)

The backend (`19` Python modules including `__init__.py`) runs as a single Python `asyncio` process (`python3 -m pwa_heizung.server`) combining the HTTP API, static PWA serving, 60-second background poller, alert debouncing, and Web Push delivery without auxiliary daemons. All blocking SQLite and JWKS calls are offloaded from the event loop via `asyncio.to_thread()`.

| Module | Responsibility |
|---|---|
| [`server.py`](src/pwa_heizung/server.py) | Process entrypoint, structured JSON logging to `stdout`, starts `aiohttp.web.run_app`. |
| [`app.py`](src/pwa_heizung/app.py) | `create_app()` wiring, middleware stack, startup/cleanup hooks, 18 API routes, and static PWA routes (`Cache-Control: no-cache` on `/` and `/service-worker.js`). |
| [`config.py`](src/pwa_heizung/config.py) | Immutable `AppConfig` loaded from environment / `.env`, bounds checks, strict 4-digit `ADMIN_PIN` validation, and fail-closed validation when `REQUIRE_CF_ACCESS=1`. |
| [`auth.py`](src/pwa_heizung/auth.py) | Security headers (CSP, HSTS, `X-Frame-Options: DENY`), CSRF/`Content-Type` enforcement, fail-closed Cloudflare Access RS256 JWT/JWKS verification (`cryptography`), LAN PIN lockout, and sliding-window rate limiters. |
| [`capi.py`](src/pwa_heizung/capi.py) | Raw-TCP HTTP/1.0 client (`CanApiClient`), `_bus_lock` serialization, last-write-wins coalescing queue, `SET` → `ACK` → `GET` verification, and 8-byte CANopen fault block decoder (`decode_fault_block`). |
| [`catalog.py`](src/pwa_heizung/catalog.py) | Verified 45-register catalog (`PARAMETERS`, 12 writable `WRITABLE_PARAMETERS`), enum mappings, heating curve math, and immutable `PLANT_MASTER_DATA`. |
| [`collector.py`](src/pwa_heizung/collector.py) | 60s background poller (`TelemetryCollector`), single-flight `poll_once()`, gateway lockout detection (`healthy`/`degraded`/`locked`), daily retention trigger, and `AlertManager` integration. |
| [`db.py`](src/pwa_heizung/db.py) | `TelemetryDB` (SQLite 3 WAL, thread-local connections, `0o600` file permissions), 9 tables, 90d/730d retention, midnight rollover & reset plateau protection, single-pass pressure analytics, and Heating Efficiency Index SSOT with intra-day cache. |
| [`pressure_guard.py`](src/pwa_heizung/pressure_guard.py) | Mode-aware 4-level pressure evaluation (`Mode A` heating/idle vs. `Mode B` DHW charging with `300 s` cooldown and switching-impulse filtering). |
| [`alert_manager.py`](src/pwa_heizung/alert_manager.py) | Overall status synthesis (`build_system_status`), 180s debouncing (`AlertManager`), auto-clear tracking, acknowledgment handling, and recovery push notifications. |
| [`fault_codes.py`](src/pwa_heizung/fault_codes.py) | Weishaupt lookup tables for CAN modules (`MODULE_NAMES`), faults (`F_CODES`), and warnings (`W_CODES`) with safe fallbacks. |
| [`exporter.py`](src/pwa_heizung/exporter.py) | Stateless full-telemetry Markdown export engine (`Management Summary` + 7 sections including 45-register dump, maintenance protocol, and historical context; output in German). |
| [`schedule.py`](src/pwa_heizung/schedule.py) | Bus-free reconstruction of effective weekly schedules (`hk1`, `ww`) from the last 28 days of persisted telemetry in 15-minute slots. |
| [`push.py`](src/pwa_heizung/push.py) | W3C Web Push service (`pywebpush`), local VAPID EC key management (`data/vapid_private_key.pem`, `0o600`), SSRF domain allowlist, and automatic 404/410 subscription pruning. |
| [`healthcheck.py`](src/pwa_heizung/healthcheck.py) | Docker `HEALTHCHECK` probe (`python3 -m pwa_heizung.healthcheck`), returning exit code `0` on HTTP `200` and on HTTP `503` as long as `db_ok === true`. |
| [`routes_telemetry.py`](src/pwa_heizung/routes_telemetry.py) | Endpoints `/api/health`, `/api/live`, `/api/history`, `/api/energy`, `/api/efficiency`, `/api/schedule`, `/api/diagnostics`, `/api/events` (`GET`/`POST`), `/api/export`, and `/api/poll`. |
| [`routes_control.py`](src/pwa_heizung/routes_control.py) | Endpoints `/api/admin/verify`, `/api/control` (`dhw_push`, `mode`, `room_temp`, `heating_curve`), and `/api/rollback` with immediate post-write functional group reads. |
| [`routes_push.py`](src/pwa_heizung/routes_push.py) | Endpoints `/api/alerts/ack`, `/api/push/vapid-public-key`, `/api/push/subscribe`, and `/api/push/test`. |

---

## 3. CanApiJson Protocol, Bus Coordination & SG Slot Budget

The embedded Sevenstax HTTP/1.0 web server inside the Weishaupt `WEM-SG` is heavily resource-constrained and sensitive to concurrent sockets or unknown register queries.

```mermaid
sequenceDiagram
  autonumber
  participant C as PWA Client
  participant API as aiohttp API (routes_control)
  participant BUS as CanApiClient (_bus_lock)
  participant WEM as WEM-SG (BOILER_HOST:80)
  participant DB as SQLite WAL (telemetry.db)

  C->>API: POST /api/control (JSON, Same-Origin)
  API->>API: Auth, rate-limit & physical bounds check
  API->>BUS: write_parameter(param, target_val) [priority over poll]
  BUS->>WEM: POST /ajax/CanApiJson.json (CM=03 SET, Connection: close)
  WEM-->>BUS: HTTP/1.0 200 OK (CM=04 ACK)
  BUS->>WEM: POST /ajax/CanApiJson.json (CM=01 GET Read-Back)
  WEM-->>BUS: HTTP/1.0 200 OK (CM=02 Response)
  BUS->>WEM: POST /ajax/CanApiJson.json (Functional Group Read)
  WEM-->>BUS: HTTP/1.0 200 OK (Updated Group)
  BUS-->>API: WriteVerificationResult + group frames
  API->>DB: upsert_baseline + update_latest_telemetry + log_control_audit
  API-->>C: HTTP 200 OK (message + refreshed live payload)
```

### Bus & Protocol Invariants

* **Serialization, Timing & Sentinel Decoding (`capi.py`)**: A single `asyncio.Lock` (`_bus_lock`), `min_request_interval = 0.35 s`, max `5` parameters per request (`max_params_per_request`, hard cap `6`), `request_timeout = 4.0 s`, and `post_data_timeout = 0.25 s` after the first body byte. The client uses raw `asyncio` TCP sockets with explicit `Connection: close`, honors `Content-Length`, and incrementally parses responses lacking a length header via `json.JSONDecoder().raw_decode()`. Sign-aware sentinel tables (`SENTINELS_SIGNED_2B = {0x8000, 0x7FFF}`, `SENTINELS_UNSIGNED_2B = {0xFFFF}`, and 4-byte equivalents) ensure `0xFFFF` on signed `int16` registers (e.g. outdoor temperature) decodes to `-1` (`-0.1 °C`) rather than being discarded as missing.
* **Priority & Coalescing**: Write commands (`write_parameter`) preempt the 60s background poll and coalesce concurrent writes to the same `(MI, MX, OX, OS)` register using last-write-wins semantics. HTTP `401`/`403` errors abort immediately without retry loops under the lock.
* **Verified CAN Module IDs (`MI/MX`)**:
  * `01/00`: System controller (`SG`)
  * `02/00`: Heating circuit 1 (`HK1`)
  * `03/00`: Domestic hot water (`WW`)
  * `07/00`: WTC burner controller (`WTC`)
  * `09/01`: Gateway / flow & thermal energy sensors (`WTC`/`VPT`)
* **SG Slot Budget (Critical Safety Rule)**: The `WEM-SG` maintains only ~10 internal slots for unanswered CAN queries (`kraiz/hassio-weishaupt#15`). Each `CM=0x05` error response for a non-existent address can permanently occupy a slot until the boiler is power-cycled. Normal operation therefore queries **only the 45 verified registers in `catalog.py`**.
* **Gateway Lockout Detection (`collector.py`)**: Incomplete poll cycles (`answered < 45`) are never written to SQLite (preventing bogus `0.0 bar` samples and false alarms). The collector transitions to `degraded` (`0 < answered < 45`) or `locked` (`answered == 0`, backing off to a single probe frame every `300 s`).

---

## 4. Persistence, Retention & Analytics (`SQLite WAL`)

The database is stored at `data/telemetry.db` (`/app/data/telemetry.db` inside the container) with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=5000`, and tightened `0o600` file permissions (`db`, `-wal`, `-shm`).

> **Single-Kernel WAL Rule:** On VM-backed Docker runtimes (such as macOS or Windows with VirtioFS), do not open `data/telemetry.db` directly from the host OS while the container is running to avoid `-shm` index divergence across kernels. Run queries or backups via the HTTP API or inside the container (`docker exec pwa-heizung ...`).

### Database Schema (9 Tables)

| Table | Purpose & Behavior |
|---|---|
| `telemetry` | 53 columns (`TELEMETRY_COLUMNS`, covering all 45 CAPI registers + derived fields), `timestamp INTEGER PRIMARY KEY`. |
| `parameter_baseline` | Immutable initial register snapshot (`initial_raw_hex`, `initial_decoded`) + latest values (`last_*`) for the 12 writable parameters; powers `POST /api/rollback`. |
| `control_audit` | Full write & PIN audit trail (`actor`, `action`, `param_key`, `old_value`, `requested_value`, `verified_value`, `status`, `latency_ms`), sanitized via `sanitize_audit_text`. |
| `waermemenge_tag` | Daily thermal energy (`Heizung`, `Warmwasser`, `Gesamt`) from yesterday counters `09/01/2626..2628`, attributed to `T-1`. |
| `waermemenge_monat` | Monthly thermal energy totals (optional auto-import from `data/waermemengen_monate.csv` + daily rollup). |
| `waermemenge_jahr` | Yearly thermal energy totals (optional auto-import from `data/waermemengen_jahre.csv` + ongoing rollup). |
| `alert_acknowledgements` | Manually acknowledged/muted warnings (e.g. `W1`, `P_LOW`). |
| `push_subscriptions` | Active W3C Web Push endpoints per `device_id` (`endpoint`, `p256dh`, `auth`, `active`). |
| `system_events` | Maintenance and system logbook (`maintenance`, `refill`, `inspection`, `note`) with automatic live metric snapshot (`pressure_bar`, `fan_rpm`, `operating_hours`, `starts`). |

### Core Data & Analytics Engines

* **Tiered Retention (`TelemetryDB.apply_retention()`)**: Full `60 s` resolution for `90 days`, daily compaction for days `90–730` into `15-minute` buckets (`ROUND(AVG(...), 2)` for analog values, `MAX(...)` for counters/phases/faults), deletion after `730 days`. `waermemenge_*`, `parameter_baseline`, `control_audit`, and `system_events` are retained indefinitely.
* **Midnight Rollover & Counter-Reset Protection**: A guard window (`22:45–00:14` `Europe/Berlin`, `minute < 15`) unconditionally drops transition polls in `_upsert_daily_energy_conn()` (even when no row exists yet) so an unrolled `00:00` value cannot latch via `MAX()` over a smaller next-day total; `_persist_day_energy_with_midnight_repair_conn()` and `import_wem_csv_exports()` self-heal existing rollover corruptions by exact value match against observed midnight samples. `_extract_stable_day_plateaus()` detects mid-day boiler reboots, filters 1-poll bus glitches, requires 2-poll confirmation in live operation, and cross-checks sums against the physical VPT daily thermal integral.
* **Mode-Aware Water Pressure Guard (`pressure_guard.py`)**:
  * **Mode A (Heating / Idle)**: Optimal `1.50–1.85 bar`, Tolerance `1.86–2.10 bar`, Low/Refill `1.20–1.49 bar`, Elevated `2.11–2.35 bar`, Critical `< 1.20 bar` (`>= 3` consecutive samples, or immediately `< 0.85 bar`) or `> 2.35 bar`.
  * **Mode B (DHW Charging, `300 s` Cooldown, or Boiler `>= 55 °C`)**: Optimal `1.30–1.85 bar`, short 3-way valve suction impulses (`0.85–1.29 bar` for `<= 2` samples / `<= 120 s`) are classified as `switching_impulse` (`severity="ok"`) and trigger neither `P_CRIT_LOW` nor HTTP `503` on `/api/health`.
* **Weather-Normalized Heating Efficiency Index (`kWh/K`)**: Shared helper `TelemetryDB._compute_daily_heating_efficiency()` computes `waermemenge_tag(Heizung) / max(2.0, T_room - avg_outdoor)` for completed `Europe/Berlin` calendar days. `GET /api/efficiency` uses an in-memory signature cache and returns `7d`/`30d`/`Season` KPIs (season starting September 1), monthly aggregations, and maintenance markers.
* **Bus-Free Schedule Derivation (`schedule.py`)**: Reconstructs effective 15-minute weekly switching schedules for `hk1` and `ww` from 28 days of persisted telemetry (5-minute API cache, `0` extra bus reads).
* **Full Telemetry Markdown Export (`exporter.py`)**: `GET /api/export?format=markdown` (optional `&fresh=1`) and `POST /api/poll` render a structured report tailored for pasting into AI chats: 4-bullet `Management Summary` (free of raw CAPI hex) plus 7 sections (operating modes, temperatures/hydraulics, burner/pumps, heating curve, energy & maintenance log, 45-register dump, SQLite history & cleaned `8h`/`24h`/`7d` pressure analytics, plus 4 DHW standby analytics rows in Section 7: `WW-Temperatur-Bandbreite`, `WW-Nachtverlust`, `WW-Ladezyklen`, and `WW-Wärmemenge`).

---

## 5. Frontend & PWA Architecture (`client/`, `pwa-heizung-v37`)

The frontend is completely **zero-Tailwind** and **zero-build** — plain HTML5, modern Vanilla CSS with 7 Cascade Layers, 10 cycle-free ES6 modules, and locally vendored `uPlot 1.6.31`. All UI labels and help topics are written in German.

```mermaid
flowchart LR
  subgraph Shell["Adaptive Dual-Platform App Shell"]
    MOB["Mobile (< 900 px)<br/>• .mobile-header (2 icon buttons)<br/>• --ios-standalone-top-extra: 1.5rem<br/>• Floating .mobile-tab-bar (4 tabs)"]
    DESK["Desktop (>= 900 px)<br/>• 248 px .desktop-sidebar<br/>• Live mini ticker (#sb-*)<br/>• 2-column workspace"]
  end

  subgraph Views["4 Views (client/index.html)"]
    V1["1. Übersicht<br/>Thermal Dial · 2x2 Widgets<br/>4-Node Hydraulics SVG + Inspector"]
    V2["2. Heizkurve<br/>Multi-Preset SVG · Steppers<br/>Derived Weekly Schedule"]
    V3["3. Analyse<br/>uPlot Time Series · Condensing<br/>Heating Efficiency (kWh/K) · Energy Archive"]
    V4["4. Diagnose<br/>Inset Lists · Plant Info<br/>Logbook · Web Push · Theme"]
  end

  subgraph Layers["CSS Cascade Layers (app.css)"]
    L["reset -> tokens -> layout -> components -> charts -> dialogs -> accessibility"]
  end

  Shell --> Views
  Layers --> Views
```

### Frontend Architecture Invariants (Guarded by `tests/test_ui_assets.py`)

* **CSS Cascade Layers (`client/assets/app.css`)**: Strictly ordered `@layer reset, tokens, layout, components, charts, dialogs, accessibility;` without Tailwind utilities or `!important` dark-mode overrides.
* **Two-Layer Liquid Glass**: `backdrop-filter` is restricted to functional chrome (`.glass-chrome`, `.toast`, `dialog.app-dialog::backdrop`) and disallowed on content cards.
* **Theme Engine (`theme-init.js`, `js/theme.js`)**: Anti-FOUC boot before first paint; syncs `System` / `Dark` / `Light`, `<meta name="theme-color">`, and WebKit-safe SVG gradients.
* **10 Modular ES6 Files (`client/assets/js/*.js`)**: `state.js`, `theme.js`, `dialogs.js`, `help.js` (13 `HELP_TOPICS`), `hydraulics.js`, `curve.js`, `schedule.js`, `analytics.js`, `push.js`, and `live.js`, orchestrated by `client/assets/app.js`.
* **Guarded Writes via `<dialog closedby="any">`**: Mode switches, `1x WW-Push`, and baseline rollbacks require confirmation via `#mode-confirm-dialog` with `autofocus` on *Cancel* (no `window.confirm()`).
* **Asset Cache Parity (`pwa-heizung-v37`)**: `client/service-worker.js`, `client/index.html`, `app.js`, and all `js/*.js` imports share the `?v=37` cache-busting query string.

---

## 6. Security, Authentication & Alerting

* **Fail-Closed Cloudflare Access (`auth.py`)**: With `REQUIRE_CF_ACCESS=1`, `AppConfig` refuses to start unless both `CF_TEAM_DOMAIN` and `CF_EXPECTED_AUD` are set. Every request (except local `/api/health` without Cloudflare headers) requires an RS256-signed `Cf-Access-Jwt-Assertion` JWT (or `CF_Authorization` cookie), verified against Cloudflare JWKS via `cryptography` and checked against `ALLOWED_EMAILS`.
* **Two-Tier Authorization**:
  * **Household**: Read access to all views/exports plus `dhw_push`, `mode`, `room_temp` (`16.0–25.0 °C` in `0.5 °C` steps), `POST /api/events`, `POST /api/alerts/ack`, and Web Push.
  * **Admin (`ADMIN_EMAIL` in verified JWT or LAN-only `X-Admin-Pin`)**: `heating_curve` (`komfort`/`normal`/`absenk`, slope `0.2–3.5`, offset `-10..+10 K`, design flow `25.0–75.0 °C`) and `POST /api/rollback`. The 4-digit Admin PIN is strictly limited to local LAN requests (`REQUIRE_CF_ACCESS=0` and no Cloudflare proxy headers) and brute-force protected (`5` failed attempts / `15 min` lockout).
* **Transport & Application Hardening**:
  * Baseline security headers applied even on `HTTPException` (`CSP`, `X-Frame-Options: DENY`, `HSTS`, `Cache-Control: no-store` on `/api/*`).
  * All mutating `/api/*` routes enforce `Content-Type: application/json` (`HTTP 415`) and same-origin `Sec-Fetch-Site`/`Origin` checks (`HTTP 403`).
  * Rate limits & capacity caps: `20 req/60 s` on `/api/control`, `/api/rollback`, `/api/events`, and `/api/push/subscribe` (`HTTP 429` + `Retry-After`, plus a hard cap of `MAX_ACTIVE_PUSH_SUBSCRIPTIONS = 32` active subscriptions in `db.py`); `10 req/60 s` on `/api/push/test`; `10 s` cooldown on `POST /api/poll` and `GET /api/export?fresh=1`.
  * Raw CAPI hex injection fields (`vg`/`raw_hex`) are rejected with `HTTP 400`.
* **Alert Debouncing & Web Push (`alert_manager.py`, `push.py`)**: New faults/warnings are debounced for `180 s` (`ALERT_DEBOUNCE_SECONDS`); self-clearing boiler glitches are suppressed and logged as auto-cleared. Sustained unmuted alerts and recovery events are dispatched via W3C Web Push strictly to allowlisted browser push gateways (`web.push.apple.com`, `fcm.googleapis.com`, `updates.push.services.mozilla.com`, `notify.windows.com`).

---

## 7. Deployment, Container Hardening & Backup

* **Hardened Multi-Stage Container & Supply Chain (`Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.github/dependabot.yml`)**: Multi-stage build pinned to `python:3.12.16-alpine@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7` with `apk upgrade --no-cache` in both stages, exact runtime pins in `requirements.txt` installed via `pip install --no-cache-dir --no-deps` in the builder stage, `pip`/`ensurepip` stripped from the final runtime image, `.dockerignore` excluding `.env`/`data/`/`*.pem`/`*.db*`/`.git/`/`.venv/`/`tests/`/`scripts/`, and weekly grouped Dependabot minor/patch updates (`7d` cooldown). Runtime hardening: non-root `appuser` (`UID 10001`), `read_only: true`, `/tmp` mounted as `32m` `noexec,nosuid` `tmpfs`, `cap_drop: [ALL]`, `no-new-privileges:true`, `mem_limit: 100m`, and `pids_limit: 100`.
* **Maintenance-Safe Docker `HEALTHCHECK` (`healthcheck.py`)**: Runs `python3 -m pwa_heizung.healthcheck` against `http://127.0.0.1:3000/api/health` every `30 s`. Both HTTP `200` and HTTP `503` with `db_ok === true` return exit code `0`, preventing scheduled boiler maintenance from marking the container `unhealthy`.
* **Recommended Backup Pattern**: Take an atomic in-container SQLite snapshot via `sqlite3.Connection.backup()` and back it up encrypted together with `.env` and `data/vapid_private_key.pem` so Web Push subscriptions survive restores.
