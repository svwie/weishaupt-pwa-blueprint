# Architecture Specification: `pwa-heizung` (Weishaupt Smart Heating PWA)

> **Technische Architektur-Referenz** für die lokale Weishaupt-Telemetrie-, Analyse- und Steuerungs-PWA (`WTC-GW 15-B` mit `WEM-SG`).

---

## Inhaltsverzeichnis

1. [Systemkontext & Netzwerk-Topologie](#1-systemkontext--netzwerk-topologie)
2. [Backend- & Modul-Architektur (`src/pwa_heizung/`)](#2-backend---modul-architektur-srcpwa_heizung)
3. [CanApiJson-Protokoll, Bus-Koordination & SG-Slot-Budget](#3-canapijson-protokoll-bus-koordination--sg-slot-budget)
4. [Persistenz, Retention & Analytik (`SQLite WAL`)](#4-persistenz-retention--analytik-sqlite-wal)
5. [Frontend- & PWA-Architektur (`client/`, `pwa-heizung-v37`)](#5-frontend---pwa-architektur-client-pwa-heizung-v37)
6. [Sicherheit, Authentifizierung & Alerting](#6-sicherheit-authentifizierung--alerting)
7. [Deployment, Container-Hardening & Backup](#7-deployment-container-hardening--backup)

---

## 1. Systemkontext & Netzwerk-Topologie

`pwa-heizung` ist ein gehärteter **Single-Process Lean Stack** (Python 3.12 + `aiohttp` + SQLite 3 WAL + Zero-Tailwind Vanilla-ES6-PWA) mit einem Speicherbudget von `mem_limit: 100m` (typisch ~30–42 MiB RSS) und null externen Laufzeit-CDNs.

Da die lokale Weishaupt-`CanApiJson`-Schnittstelle Klartext-HTTP-Basic-Auth nutzt, empfiehlt sich im Produktivbetrieb eine isolierte Netzanbindung des Kessels (z. B. separates VLAN oder dediziertes `/30`-Punkt-zu-Punkt-Patchkabel ohne IP-Forwarding).

```mermaid
flowchart TD
  subgraph Boiler["Weishaupt Heizung (isoliertes Netz / LAN)"]
    WTC["Weishaupt WTC-GW 15-B + WEM-SG\nBOILER_HOST:80\nHTTP/1.0 CanApiJson (WEM-Portal Aus)"]
  end

  subgraph Host["Docker Host"]
    APP["Container: pwa-heizung (:3000)\nNon-Root appuser (10001) · read_only · 100m · 100 PIDs\n• aiohttp Micro-API & Static PWA\n• 60s TelemetryCollector & Priority CAPI Lock\n• AlertManager (180s Debounce) & Web-Push"]
    PROXY["Optional: Reverse Proxy / Cloudflare Tunnel\n(z. B. cloudflared im internen Netz)"]
    DATA[("Host-Bind ./data -> /app/data\n• telemetry.db (SQLite 3 WAL, 0600)\n• vapid_private_key.pem (0600)\n• optional: waermemengen_*.csv")]
  end

  subgraph Edge["Optional: Zero Trust Edge"]
    CF_EDGE["Cloudflare Access\n(OIDC + RS256 JWT)"]
  end

  subgraph Clients["Endgeräte & Push-Gateways"]
    PWA["iOS PWA (< 900 px) / Desktop (>= 900 px)"]
    PUSH["Browser Push Gateways\n(Apple / FCM / Mozilla / WNS)"]
  end

  WTC <-->|"HTTP/1.0 CanApiJson"| APP
  APP <-->|"SQLite WAL I/O"| DATA
  APP -->|"HTTPS Web-Push (SSRF-Allowlist)"| PUSH
  PUSH --> PWA
  PWA <-->|"HTTPS (optional via Edge)"| CF_EDGE
  CF_EDGE <-->|"Tunnel / Proxy"| PROXY
  PROXY <-->|"http://pwa-heizung:3000"| APP
```

### Referenz-Anlagenkontext (`PLANT_MASTER_DATA`)

| Merkmal | Blueprint-Referenz |
|---|---|
| **Kessel** | Weishaupt `WTC-GW 15-B` (Ausführung W, Nennleistung `15,0 kW`, Mindestleistung `2,0 kW`) |
| **Systembediengerät** | Weishaupt `WEM-SG` (WEM-Portal deaktiviert, Parameter `10.8.1` JSON-Schnittstelle aktiviert) |
| **Hydraulik** | Hydraulische Weiche, autarke HK1-Pumpe (Grundfos UPM3 AUTO), 4 Gebäudeebenen (~10 m statische Höhe, Automatikentlüfter DG) |
| **Container-Ingress** | Standardmäßig `127.0.0.1:3000:3000` (lokal/Reverse-Proxy); alternativ nur `expose: ["3000"]` in einem separaten Proxy-Netz |

---

## 2. Backend- & Modul-Architektur (`src/pwa_heizung/`)

Das Backend läuft als einzelner Python-`asyncio`-Prozess (`python3 -m pwa_heizung.server`), der HTTP-API, statische PWA-Auslieferung, 60-Sekunden-Poller, Alert-Entprellung und Web-Push-Versand ohne zusätzliche Daemon-Prozesse vereint. Alle blockierenden SQLite- und JWKS-Operationen werden über `asyncio.to_thread()` vom Event-Loop entkoppelt.

| Modul | Verantwortung |
|---|---|
| [`server.py`](src/pwa_heizung/server.py) | Prozess-Entrypoint, strukturiertes JSON-Logging auf `stdout`, Start von `aiohttp.web.run_app`. |
| [`app.py`](src/pwa_heizung/app.py) | `create_app()`-Verdrahtung, Middleware-Kette, Startup-/Cleanup-Hooks, 18 API-Routen und statische PWA-Routen (`Cache-Control: no-cache` auf `/` und `/service-worker.js`). |
| [`config.py`](src/pwa_heizung/config.py) | Unveränderliche `AppConfig` aus Umgebungsvariablen / `.env`, Bounds-Prüfung, strikte 4-stellige `ADMIN_PIN`-Validierung und Fail-Closed-Prüfung für `REQUIRE_CF_ACCESS=1`. |
| [`auth.py`](src/pwa_heizung/auth.py) | Security-Header (CSP, HSTS, `X-Frame-Options: DENY`), CSRF-/`Content-Type`-Prüfung, Fail-Closed Cloudflare-Access-RS256-JWT/JWKS-Verifikation (`cryptography`), LAN-PIN-Lockout und Sliding-Window-Rate-Limiter. |
| [`capi.py`](src/pwa_heizung/capi.py) | Raw-TCP HTTP/1.0-Client (`CanApiClient`), `_bus_lock`-Serialisierung, Last-Write-Wins-Queue, `SET` → `ACK` → `GET`-Verifikation und 8-Byte-CANopen-Fehlerblock-Decoder (`decode_fault_block`). |
| [`catalog.py`](src/pwa_heizung/catalog.py) | Verifizierter 45-Register-Katalog (`PARAMETERS`, 12 beschreibbare `WRITABLE_PARAMETERS`), Enum-Mappings, Heizkurven-Arithmetik und unveränderliche `PLANT_MASTER_DATA`. |
| [`collector.py`](src/pwa_heizung/collector.py) | 60s-Hintergrund-Poller (`TelemetryCollector`), Single-Flight-`poll_once()`, Gateway-Sperrerkennung (`healthy`/`degraded`/`locked`), tägliche Retention-Ausführung und `AlertManager`-Anbindung. |
| [`db.py`](src/pwa_heizung/db.py) | `TelemetryDB` (SQLite 3 WAL, thread-lokale Connections, `0o600`-Dateirechte), 9 Tabellen, 90d/730d-Retention, Mitternachts- & Reset-Plateau-Schutz, Single-Pass-Druckanalyse und Heiz-Effizienz-Index-SSOT mit Intra-Day-Cache. |
| [`pressure_guard.py`](src/pwa_heizung/pressure_guard.py) | Modus-abhängige 4-Ebenen-Druckbewertung (`Modus A` Heizbetrieb/Ruhe vs. `Modus B` WW-Ladung inkl. `300 s`-Cooldown & Schaltimpuls-Filterung). |
| [`alert_manager.py`](src/pwa_heizung/alert_manager.py) | Gesamtstatus-Synthese (`build_system_status`), 180s-Entprellung (`AlertManager`), Auto-Clear-Protokollierung, Quittierungs-Respektierung und Recovery-Push. |
| [`fault_codes.py`](src/pwa_heizung/fault_codes.py) | Weishaupt-Lookup-Tabellen für CAN-Module (`MODULE_NAMES`), Störungen (`F_CODES`) und Warnungen (`W_CODES`) mit sicheren Fallbacks. |
| [`exporter.py`](src/pwa_heizung/exporter.py) | Zustandslose Voll-Telemetrie-Markdown-Export-Engine (`Management Summary` + 7 Sektionen inkl. 45-Register-Dump, Wartungsprotokoll und historischem Kontext). |
| [`schedule.py`](src/pwa_heizung/schedule.py) | Bus-freie Ableitung der effektiven Wochen-Zeitprogramme (`hk1`, `ww`) aus den letzten 28 Tagen persistierter Telemetrie im 15-Minuten-Raster. |
| [`push.py`](src/pwa_heizung/push.py) | W3C-Web-Push-Dienst (`pywebpush`), VAPID-EC-Key-Management (`data/vapid_private_key.pem`, `0o600`), SSRF-Domain-Allowlist und 404/410-Abo-Bereinigung. |
| [`healthcheck.py`](src/pwa_heizung/healthcheck.py) | Docker-`HEALTHCHECK`-Probe (`python3 -m pwa_heizung.healthcheck`), akzeptiert HTTP `200` und HTTP `503` solange `db_ok === true`. |
| [`routes_telemetry.py`](src/pwa_heizung/routes_telemetry.py) | Endpunkte `/api/health`, `/api/live`, `/api/history`, `/api/energy`, `/api/efficiency`, `/api/schedule`, `/api/diagnostics`, `/api/events` (`GET`/`POST`), `/api/export` und `/api/poll`. |
| [`routes_control.py`](src/pwa_heizung/routes_control.py) | Endpunkte `/api/admin/verify`, `/api/control` (`dhw_push`, `mode`, `room_temp`, `heating_curve`) und `/api/rollback` inkl. sofortigem Post-Write-Funktionsgruppen-Read. |
| [`routes_push.py`](src/pwa_heizung/routes_push.py) | Endpunkte `/api/alerts/ack`, `/api/push/vapid-public-key`, `/api/push/subscribe` und `/api/push/test`. |

---

## 3. CanApiJson-Protokoll, Bus-Koordination & SG-Slot-Budget

Der eingebettete Sevenstax-HTTP/1.0-Webserver des WEM-SG ist ressourcenbeschränkt und reagiert empfindlich auf parallele Verbindungen oder unbekannte Parameterabfragen.

```mermaid
sequenceDiagram
  autonumber
  participant C as PWA Client
  participant API as aiohttp API (routes_control)
  participant BUS as CanApiClient (_bus_lock)
  participant WEM as WEM-SG (BOILER_HOST:80)
  participant DB as SQLite WAL (telemetry.db)

  C->>API: POST /api/control (JSON, Same-Origin)
  API->>API: Auth-, Rate-Limit- & Bounds-Prüfung
  API->>BUS: write_parameter(param, target_val) [Priorität vor Poll]
  BUS->>WEM: POST /ajax/CanApiJson.json (CM=03 SET, Connection: close)
  WEM-->>BUS: HTTP/1.0 200 OK (CM=04 ACK)
  BUS->>WEM: POST /ajax/CanApiJson.json (CM=01 GET Read-Back)
  WEM-->>BUS: HTTP/1.0 200 OK (CM=02 Response)
  BUS->>WEM: POST /ajax/CanApiJson.json (Funktionsgruppen-Read)
  WEM-->>BUS: HTTP/1.0 200 OK (aktuelle Gruppe)
  BUS-->>API: WriteVerificationResult + Gruppen-Frames
  API->>DB: upsert_baseline + update_latest_telemetry + log_control_audit
  API-->>C: HTTP 200 OK (message + aktualisiertes live-Payload)
```

### Verbindliche Bus- & Protokoll-Invarianten

* **Serialisierung & Timing (`capi.py`)**: Genau ein `asyncio.Lock` (`_bus_lock`), `min_request_interval = 0.35 s`, maximal `5` Parameter pro Request (`max_params_per_request`, Hard-Cap `6`), `request_timeout = 4.0 s`, `post_data_timeout = 0.25 s` nach erstem Body-Byte. Der Client nutzt rohe `asyncio`-TCP-Sockets mit explizitem `Connection: close`, wertet `Content-Length` aus und parst fehlende Längenangaben inkrementell über `json.JSONDecoder().raw_decode()`.
* **Priorisierung & Coalescing**: Schreibbefehle (`write_parameter`) erhalten Vorrang vor dem 60s-Poll und fassen parallele Schreibanforderungen auf dieselbe `(MI, MX, OX, OS)`-Adresse nach dem Last-Write-Wins-Prinzip zusammen. HTTP `401`/`403` lösen keine Lock-Retries aus.
* **Verifizierte CAN-Modul-IDs (`MI/MX`)**:
  * `01/00`: Systemgerät (`SG`)
  * `02/00`: Heizkreis 1 (`HK1`)
  * `03/00`: Warmwasser (`WW`)
  * `07/00`: WTC Feuerungsmanager (`WTC`)
  * `09/01`: Gateway / Volumenstrom- & Wärmemengen-Sensorik (`WTC`/`VPT`)
* **SG-Slot-Budget (wichtige Sicherheitsregel)**: Das WEM-SG verwaltet nur ~10 Slots für unbeantwortete CAN-Anfragen (`kraiz/hassio-weishaupt#15`). Jede `CM=0x05`-Antwort auf eine nicht existierende Adresse kann einen Slot bis zum stromlosen Neustart des Kessels belegen. Deshalb werden im Regelbetrieb **ausschließlich die 45 verifizierten Register aus `catalog.py`** abgefragt.
* **Gateway-Sperrerkennung (`collector.py`)**: Unvollständige Zyklen (`answered < 45`) werden niemals in SQLite persistiert (verhindert falsche `0,0 bar`-Werte). Der Zustand wechselt auf `degraded` (`0 < answered < 45`) oder `locked` (`answered == 0`, reduziert Polling auf einen einzelnen Prüf-Frame alle `300 s`).

---

## 4. Persistenz, Retention & Analytik (`SQLite WAL`)

Die Datenbank liegt unter `data/telemetry.db` (`/app/data/telemetry.db` im Container) mit `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=5000` und automatisch gehärteten `0o600`-Dateiberechtigungen (`db`, `-wal`, `-shm`).

> **Single-Kernel-WAL-Hinweis:** Bei Container-Betrieb auf VM-basierten Docker-Runtimes (z. B. unter macOS/Windows mit VirtioFS) sollte `data/telemetry.db` nicht gleichzeitig direkt vom Host aus geöffnet werden, um `-shm`-Index-Divergenzen auszuschließen. Backups/Queries im laufenden Betrieb über die HTTP-API oder innerhalb des Containers (`docker exec pwa-heizung ...`) ausführen.

### Tabellen-Übersicht (9 Tabellen)

| Tabelle | Zweck & Besonderheiten |
|---|---|
| `telemetry` | 53 Spalten (`TELEMETRY_COLUMNS`, alle 45 CAPI-Register + abgeleitete Werte), `timestamp INTEGER PRIMARY KEY`. |
| `parameter_baseline` | Unveränderliche Erstwerte (`initial_raw_hex`, `initial_decoded`) + aktueller Stand (`last_*`) für die 12 beschreibbaren Parameter; Basis für `POST /api/rollback`. |
| `control_audit` | Vollständiges Schreib- & PIN-Audit (`actor`, `action`, `param_key`, `old_value`, `requested_value`, `verified_value`, `status`, `latency_ms`), `sanitize_audit_text`-bereinigt. |
| `waermemenge_tag` | Tägliche Wärmemengen (`Heizung`, `Warmwasser`, `Gesamt`) aus den Vortagesregistern `09/01/2626..2628`, gebucht auf `T-1`. |
| `waermemenge_monat` | Monatliche Wärmemengen-Bilanz (optionaler Auto-Import aus `data/waermemengen_monate.csv` + automatisches Tages-Rollup). |
| `waermemenge_jahr` | Jährliche Wärmemengen-Bilanz (optionaler Auto-Import aus `data/waermemengen_jahre.csv` + laufendes Rollup). |
| `alert_acknowledgements` | Manuell quittierte/gemutete Warnungen (z. B. `W1`, `P_LOW`). |
| `push_subscriptions` | Aktive W3C-Web-Push-Endpunkte pro `device_id` (`endpoint`, `p256dh`, `auth`, `active`). |
| `system_events` | Wartungs- und Anlagen-Logbuch (`maintenance`, `refill`, `inspection`, `note`) mit automatischem Ist-Metrik-Snapshot (`pressure_bar`, `fan_rpm`, `operating_hours`, `starts`). |

### Zentrale Daten- & Analyse-Engines

* **Gestaffelte Retention (`TelemetryDB.apply_retention()`)**: Volle `60 s`-Auflösung für `90 Tage`, tägliche Verdichtung für Tag `90–730` auf `15-Minuten`-Buckets (`ROUND(AVG(...), 2)` für analoge Messwerte, `MAX(...)` für Zähler/Phasen/Fehler), Löschung nach `730 Tagen`. `waermemenge_*`, `parameter_baseline`, `control_audit` und `system_events` bleiben dauerhaft erhalten.
* **Mitternachts- & Reset-Schutz bei Wärmemengen**: Eine Schutzzone (`22:45–00:15` Uhr `Europe/Berlin`) verhindert Überschreibungen durch den vorgehenden Kessel-Tageswechsel. `_extract_stable_day_plateaus()` erkennt untertägige Kessel-Neustarts, filtert 1-Poll-Glitches, verlangt eine 2-Poll-Bestätigung im Echtzeitbetrieb und plausibilisiert gegen das physikalische VPT-Tagesintegral.
* **Modus-abhängiger Anlagendruck-Wächter (`pressure_guard.py`)**:
  * **Modus A (Heizbetrieb / Ruhe)**: Optimal `1,50–1,85 bar`, Toleranz `1,86–2,10 bar`, Nachfüllbereich `1,20–1,49 bar`, Erhöht `2,11–2,35 bar`, Kritisch `< 1,20 bar` (ab `>= 3` zusammenhängenden Samples bzw. sofort `< 0,85 bar`) oder `> 2,35 bar`.
  * **Modus B (WW-Ladung, `300 s`-Cooldown oder Kessel `>= 55 °C`)**: Optimal `1,30–1,85 bar` (`Optimal (WW-Betrieb)`), Saugimpulse `0,85–1,29 bar` für `<= 2` Samples (`<= 120 s`) werden als `switching_impulse` (`severity="ok"`) klassifiziert und lösen weder `P_CRIT_LOW` noch HTTP `503` auf `/api/health` aus.
* **Witterungsbereinigter Heiz-Effizienz-Index (`kWh/K`)**: Gemeinsamer Helper `TelemetryDB._compute_daily_heating_efficiency()` berechnet für abgeschlossene `Europe/Berlin`-Kalendertage `waermemenge_tag(Heizung) / max(2.0, T_raum - Ø_Außen)`. `GET /api/efficiency` nutzt einen In-Memory-Signatur-Cache, liefert `7d`/`30d`/`Saison`-KPIs (Saisonstart 1. September), monatliche Aggregation und Wartungsmarker.
* **Bus-freies Zeitprogramm (`schedule.py`)**: Rekonstruiert aus 28 Tagen SQLite-Historie das effektive 15-Minuten-Schaltprogramm für `hk1` und `ww` (5-Minuten-API-Cache, `0` zusätzliche CAPI-Bus-Requests).
* **Voll-Telemetrie-Markdown-Export (`exporter.py`)**: Generiert über `GET /api/export?format=markdown` (optional `&fresh=1`) oder `POST /api/poll` ein strukturiertes Dokument für KI-Auswertungen mit 4-Punkt-`Management Summary` (ohne CAPI-Hex) und 7 Sektionen (Betriebsmodi, Temperaturen/Hydraulik, Brenner/Pumpen, Heizkurve, Energie & Wartungsprotokoll, 45-Register-Dump, SQLite-Historie & bereinigte `8h`/`24h`/`7d`-Druckanalytik).

---

## 5. Frontend- & PWA-Architektur (`client/`, `pwa-heizung-v37`)

Das Frontend ist vollständig **Zero-Tailwind** und **Zero-Build** — reines HTML5, modernes Vanilla-CSS mit 7 Cascade Layers und 10 zyklenfreie ES6-Module plus lokal gebündeltem `uPlot 1.6.31`.

```mermaid
flowchart LR
  subgraph Shell["Adaptive Dual-Platform App Shell"]
    MOB["Mobile (< 900 px)\n• .mobile-header (2 Icon-Buttons)\n• --ios-standalone-top-extra: 1.5rem\n• Floating .mobile-tab-bar (4 Tabs)"]
    DESK["Desktop (>= 900 px)\n• 248 px .desktop-sidebar\n• Live-Mini-Ticker (#sb-*)\n• 2-Spalten-Workspace"]
  end

  subgraph Views["4 Produktiv-Ansichten (client/index.html)"]
    V1["1. Übersicht\nThermischer Dial · 2x2 Widgets\n4-Knoten-Hydraulik-SVG + Inspektor"]
    V2["2. Heizkurve\nMulti-Preset-SVG · Stepper\nAbgeleitetes Zeitprogramm"]
    V3["3. Analyse\nuPlot Zeitreihen · Brennwert\nHeiz-Effizienz (kWh/K) · WEM-Archiv"]
    V4["4. Diagnose\nInset-Listen · Stammdaten\nLogbuch · Web-Push · Theme"]
  end

  subgraph Layers["CSS Cascade Layers (app.css)"]
    L["reset -> tokens -> layout -> components -> charts -> dialogs -> accessibility"]
  end

  Shell --> Views
  Layers --> Views
```

### Zentrale Frontend-Prinzipien (durch `tests/test_ui_assets.py` abgesichert)

* **CSS Cascade Layers (`client/assets/app.css`)**: Strikt geordnete Layer `@layer reset, tokens, layout, components, charts, dialogs, accessibility;` ohne Tailwind-Utilities und ohne `!important`-Dark-Mode-Overrides.
* **Zwei-Schichten-Liquid-Glass**: `backdrop-filter` ist ausschließlich auf funktionalem Chrome erlaubt (`.glass-chrome`, `.toast`, `dialog.app-dialog::backdrop`) und auf Inhalts-Karten verboten.
* **Theme-Engine (`theme-init.js`, `js/theme.js`)**: Anti-FOUC-Initialisierung vor First Paint; synchronisiert `System` / `Dunkel` / `Hell`, `<meta name="theme-color">` und WebKit-sichere SVG-Gradienten.
* **10 modulare ES6-Dateien (`client/assets/js/*.js`)**: `state.js`, `theme.js`, `dialogs.js`, `help.js` (13 `HELP_TOPICS`), `hydraulics.js`, `curve.js`, `schedule.js`, `analytics.js`, `push.js`, `live.js`, orchestriert durch `client/assets/app.js`.
* **Guarded Writes über `<dialog closedby="any">`**: Betriebsmodus-Wechsel, `1× WW-Push` und Baseline-Rollback laufen über `#mode-confirm-dialog` mit `autofocus` auf *Abbrechen* — kein `window.confirm()`.
* **Asset-Parität (`pwa-heizung-v37`)**: `client/service-worker.js`, `client/index.html`, `app.js` und alle `js/*.js`-Importe teilen die Cache-Version `?v=37`.

---

## 6. Sicherheit, Authentifizierung & Alerting

* **Fail-Closed Cloudflare Access (`auth.py`)**: Bei `REQUIRE_CF_ACCESS=1` verweigert `AppConfig` den Start ohne `CF_TEAM_DOMAIN` und `CF_EXPECTED_AUD`. Jede Anfrage (außer lokalem `/api/health` ohne Cloudflare-Header) erfordert ein RS256-signiertes `Cf-Access-Jwt-Assertion`-JWT (bzw. `CF_Authorization`-Cookie), das gegen die Cloudflare-JWKS via `cryptography` sowie gegen `ALLOWED_EMAILS` geprüft wird.
* **Zweistufiges Rollenmodell**:
  * **Haushalt**: Lesen aller Ansichten/Exporte, `dhw_push`, `mode`, `room_temp` (`16,0–25,0 °C` in `0,5 °C`-Schritten), `POST /api/events`, `POST /api/alerts/ack`, Web-Push.
  * **Admin (`ADMIN_EMAIL` im verifizierten JWT oder LAN-only `X-Admin-Pin`)**: `heating_curve` (`komfort`/`normal`/`absenk`, Steilheit `0,2–3,5`, Verschiebung `-10..+10 K`, Vorlauf `25,0–75,0 °C`) und `POST /api/rollback`. Die 4-stellige Admin-PIN ist ausschließlich im lokalen LAN (`REQUIRE_CF_ACCESS=0` und ohne Cloudflare-Header) erlaubt und gegen Brute-Force geschützt (`5` Fehlversuche / `15 Min.` Lockout).
* **Transport- & Anwendungs-Härtung**:
  * Security-Header auch auf `HTTPException` (`CSP`, `X-Frame-Options: DENY`, `HSTS`, `Cache-Control: no-store` auf `/api/*`).
  * Alle schreibenden `/api/*`-Routen erzwingen `Content-Type: application/json` (`HTTP 415`) und Same-Origin-`Sec-Fetch-Site`/`Origin`-Prüfung (`HTTP 403`).
  * Rate-Limits: `20 Req/60 s` auf `/api/control`, `/api/rollback` und `/api/events`; `10 Req/60 s` auf `/api/push/test`; `10 s` Cooldown auf `POST /api/poll` und `GET /api/export?fresh=1`.
  * Rohe CAPI-Hex-Injektionen (`vg`/`raw_hex`) werden mit `HTTP 400` abgelehnt.
* **Alert-Entprellung & Web-Push (`alert_manager.py`, `push.py`)**: Neue Warnungen/Störungen werden `180 s` (`ALERT_DEBOUNCE_SECONDS`) beobachtet; selbst-quittierte Glitches lösen keinen Push aus. Anhaltende Alarme sowie deren Behebung (*Recovery*) werden parallel über W3C Web-Push an erlaubte Browser-Gateways (`web.push.apple.com`, `fcm.googleapis.com`, `updates.push.services.mozilla.com`, `notify.windows.com`) zugestellt.

---

## 7. Deployment, Container-Hardening & Backup

* **Gehärteter Container (`Dockerfile`, `docker-compose.yml`)**: `python:3.12-alpine` per SHA-256-Digest gepinnt, Laufzeitpakete in `requirements.txt` fixiert, Ausführung als `appuser` (`UID 10001`), `read_only: true`, `/tmp` als `32m` `noexec,nosuid`-`tmpfs`, `cap_drop: [ALL]`, `no-new-privileges:true`, `mem_limit: 100m`, `pids_limit: 100`.
* **Wartungssicherer Docker-`HEALTHCHECK` (`healthcheck.py`)**: Führt alle `30 s` `python3 -m pwa_heizung.healthcheck` gegen `http://127.0.0.1:3000/api/health` aus. HTTP `200` **und** HTTP `503` mit `db_ok === true` liefern Exit-Code `0`, sodass geplante Kesselwartungen den Container nicht fälschlich als `unhealthy` markieren.
* **Empfohlenes Backup-Muster**: Im laufenden Container einen atomaren SQLite-Snapshot via `sqlite3.Connection.backup()` erstellen und gemeinsam mit `.env` sowie `data/vapid_private_key.pem` verschlüsselt sichern, damit Web-Push-Abos nach einem Restore erhalten bleiben.
