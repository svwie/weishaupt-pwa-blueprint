# pwa-heizung — Weishaupt Smart Heating PWA (As-is Blueprint)

> [!IMPORTANT]
> **As-is Blueprint (Fork & Adapt with AI):** Dieses Repository ist eine bereinigte Kopie eines persönlichen Haus-Setups — veröffentlicht als ehrliche Vorlage zum Forken und schnellen Anpassen an die eigene Anlage (z. B. mit einem Coding-Agenten). Es gibt **keinen Support**, **keine Feature-Requests** und bewusst **keine generische Konfigurations-UI**. Die Nutzung erfolgt auf eigene Gefahr — insbesondere bei schreibenden Bus-Zugriffen auf die Heizungsanlage und Änderungen in der Fachmann-Ebene.

Schlanke, lokal eigenständige Progressive Web App (PWA) und Telemetrie-Daemon zur Überwachung, Analyse und Steuerung einer Weishaupt Gas-Brennwertheizung (**WTC-GW 15-B** mit **WEM-SG**) über die lokale `CanApiJson`-Schnittstelle — ganz ohne Home Assistant oder Cloud-Zwang.

Ausführliche System-, Protokoll-, Datenbank- und Sicherheits-Details stehen in [`architecture.md`](architecture.md).

---

## Technische Highlights

* **Raw-TCP-HTTP/1.0-CAPI-Client & `CM=0x05`-Lockout-Schutz (`capi.py`, `collector.py`)**: Ein einzelnes `asyncio.Lock` serialisiert alle Anfragen an den empfindlichen Sevenstax-Embedded-Webserver des Kessels (inkl. `Connection: close`, `latin1`-Decoding, inkrementellem `raw_decode` bei fehlender `Content-Length`, Priorisierung von Schreibbefehlen, `ACK` + Read-Back-Verifikation). Eine Gateway-Sperrerkennung (`healthy`/`degraded`/`locked`) schützt gegen den bekannten Weishaupt-Slot-Lockout (`kraiz/hassio-weishaupt#15`) und speichert niemals unvollständige Frames.
* **WEM-Mitternachts- & Reset-Bugfix (`db.py`)**: Eine Schutzzone (`22:45–00:15` Uhr `Europe/Berlin`), Plateau-Erkennung für untertägige Kessel-Neustarts und VPT-Tagesintegral-Plausibilisierung verhindern korrupte Tageswärmemengen beim vorgehenden Kessel-Tageswechsel.
* **Bus-freie Zeitprogramm-Rekonstruktion (`schedule.py`)**: Leitet die effektiven Wochen-Zeitprogramme (`HK1` & `WW`) im 15-Minuten-Raster rein aus den letzten 28 Tagen SQLite-Historie ab — mit **0 zusätzlichen Bus-Requests**.
* **KI-Markdown-Export-Engine (`exporter.py`)**: Erzeugt per Ein-Klick-Dialog (optional nach frischem Live-Poll) einen strukturierten Markdown-Report (4-Bullet-`Management Summary` + 7 Sektionen inkl. 45-Register-Dump, witterungsbereinigtem Effizienz-Index `kWh/K`, 3P-Median-Druckbereinigung und WW-Nachtverlust) zum direkten Copy-Paste in KI-Chats.
* **Zero-Tailwind / Zero-Build Apple-Native PWA (`client/`)**: Reines HTML5, 7 CSS Cascade Layers, 10 ES6-Module, lokal gebündeltes `uPlot 1.6.31`, interaktives 4-Knoten-Hydraulik-SVG, 13 kontextuelle `ⓘ`-Hilfethemen, Web-Push (`pywebpush`) und 180s-Alert-Entprellung (`alert_manager.py`).
* **Schlanker Read-Only-Container (`Dockerfile`, `docker-compose.yml`)**: Single-Process Python 3.12 (`aiohttp` + SQLite 3 WAL), ~30–42 MiB RSS (`mem_limit: 100m`, `pids_limit: 100`, `read_only: true`, `cap_drop: [ALL]`, Non-Root `appuser`, wartungssicherer `HEALTHCHECK`).

---

## Fest eingebaute Spezialitäten (bewusst nicht generalisiert)

Dieses Projekt spiegelt exakt das zugrunde liegende Haus- und Anlagen-Setup wider:

* **Kessel & Registerkatalog**: Weishaupt **WTC-GW 15-B** + **WEM-SG**, fest auf **45 Register** (12 beschreibbar) für **1 Heizkreis (`HK1`, `MI=02`)** und **1 Warmwasserspeicher (`MI=03`)** zugeschnitten.
* **Druckwächter für 4 Gebäudeebenen (~10 m Wassersäule)**: Fest kalibriert auf `1,50–1,85 bar` im Heizbetrieb, `1,30–1,85 bar` im WW-Betrieb inkl. `300 s`-Cooldown sowie Filterung kurzer 3-Wege-Ventil-Umschaltimpulse (`0,85–1,29 bar` für `<= 2` Samples) und Schutz vor Luftziehen am Automatikentlüfter im Dachgeschoss (`< 1,20 bar`).
* **Hydraulische Weiche**: Fest im 4-Knoten-Hydraulik-SVG und in der Weichen-ΔT-Bewertung (`0,0–2,0 K` optimal) abgebildet.
* **Auth-Modell**: Optional **Cloudflare Access** (RS256-JWT gegen JWKS, z. B. mit Google OIDC) für Remote-Zugriff (`REQUIRE_CF_ACCESS=1`, fail-closed) **oder** lokaler LAN-Modus (`REQUIRE_CF_ACCESS=0`) mit unauthentifiziertem Haushaltszugriff und **4-stelliger Admin-PIN** (nur für Heizkurve & Rollback).
* **Frontend & UX**: Optimiert für **iOS-PWA** (Standalone-Safe-Area-Token `--ios-standalone-top-extra`, Liquid-Glass-Chrome, Safari-`<dialog>`- & Touch-Workarounds) und Desktop-Sidebar (`>= 900 px`).
* **Sprache & Zeitzone**: UI, Hilfetexte, Export und Metriken sind durchgehend auf **Deutsch** und **`Europe/Berlin`** ausgelegt (`SCHEDULE_TZ` greift für `schedule.py`; `db.py` und `exporter.py` verwenden `Europe/Berlin`).

---

## Wo du (oder deine KI) beim Forken zuerst anpasst

| Datei(en) | Was du für deine Anlage anpasst |
|---|---|
| [`src/pwa_heizung/catalog.py`](src/pwa_heizung/catalog.py) | `PLANT_MASTER_DATA` (Modell, Baujahr, Topologie, Wartungsdaten) sowie bei anderem Kessel/HK2 die CAPI-Register in `PARAMETERS` und ggf. Norm-Außentemperatur (`-14.0 °C`). |
| [`src/pwa_heizung/pressure_guard.py`](src/pwa_heizung/pressure_guard.py) & [`src/pwa_heizung/db.py`](src/pwa_heizung/db.py) | Solldruck-Schwellen (`1.50–1.85 bar` / `1.30–1.85 bar` / `1.20 bar`) auf deine statische Gebäudehöhe abstimmen (bei 2 Ebenen z. B. ~0,2–0,3 bar niedriger). |
| [`client/index.html`](client/index.html), [`client/assets/js/help.js`](client/assets/js/help.js) & [`client/assets/js/dialogs.js`](client/assets/js/dialogs.js) | Statische Fallback-Werte für Stammdaten, Nennleistung (`15 kW`), Druckbereiche, `<boiler-ip>:80`-Hinweis und Hilfetexte anpassen. |
| `.env` (Vorlage: [`.env.example`](.env.example)) | `BOILER_HOST`, `BOILER_PASSWORD`, `NOMINAL_POWER_KW`/`MIN_POWER_KW` sowie Auth-Modus (`REQUIRE_CF_ACCESS=0` + `ADMIN_PIN` für LAN oder Cloudflare-Access-Werte). |
| [`docker-compose.yml`](docker-compose.yml) | Läuft standardmäßig auf `127.0.0.1:3000:3000`; für Reverse-Proxy oder `cloudflared`-Tunnel einfach den auskommentierten `expose`/`proxy_net`-Block aktivieren. |

---

## Kessel-Voraussetzungen (Weishaupt WEM-SG)

Das WEM-SG unterstützt **keinen Parallelbetrieb** von WEM-Portal (Cloud) und lokaler `CanApiJson`-Schnittstelle:

1. Am Display in die **Fachmann-Ebene** (Standard-PIN: `11`) wechseln.
2. `Inbetriebnahme` → `Netzwerk` → `WEM-Portal` auf **`Aus`** stellen.
3. `Inbetriebnahme` → `Netzwerk` → `JSON Schnittstelle` → Parameter **`10.8.1`** auf **`Ein`** stellen.

---

## Schnellstart

### 1. Konfiguration anlegen

```bash
cp .env.example .env
# Für schnellen lokalen LAN-Test:
# BOILER_HOST=<deine-kessel-ip>, BOILER_PASSWORD=..., REQUIRE_CF_ACCESS=0, ADMIN_PIN=1234
```

### 2. Start mit Docker Compose

```bash
docker compose up -d --build
# Erreichbar lokal unter http://127.0.0.1:3000
```

### 3. Lokale Entwicklung & Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Vollständige Unit-, API-, DB-, Security- & Frontend-Architektur-Suite
.venv/bin/pytest -v

# Optional: Playwright-E2E-Suite (benötigt `pip install -e ".[dev,e2e]"`)
.venv/bin/pytest -o addopts="" tests/test_e2e_playwright.py -v

# Lokaler Serverstart (lädt .env aus dem Repo-Root)
.venv/bin/python -m pwa_heizung.server
```

### Historische Wärmemengen importieren (optional)

Beim Start importiert `TelemetryDB.init_schema()` automatisch vorhandene CSV-Dateien unter `data/waermemengen_monate.csv`, `data/waermemengen_jahre.csv`, `data/waermemengen_tage.csv` oder `data/DLOG_ACT.CSV`. Als Formatvorlage liegt [`data/example_waermemengen_monate.csv`](data/example_waermemengen_monate.csv) mit fiktiven Beispieldaten bei (durch das `example_`-Präfix wird sie **nicht** automatisch importiert).

---

## Projektstruktur

| Pfad | Inhalt |
|---|---|
| `src/pwa_heizung/` | Backend-Paket (18 Module: `server.py`, `app.py`, `auth.py`, `capi.py`, `catalog.py`, `collector.py`, `config.py`, `db.py`, `pressure_guard.py`, `alert_manager.py`, `fault_codes.py`, `exporter.py`, `schedule.py`, `push.py`, `healthcheck.py`, `routes_*.py`). |
| `client/` | Autarke Zero-Tailwind-PWA (`index.html`, `manifest.json`, `service-worker.js`, `assets/app.css`, `assets/app.js`, `assets/theme-init.js`, 10 Module in `assets/js/`, `assets/vendor/uPlot.*`, `assets/icons/`). |
| `data/` | Lokaler Persistenz-Ordner (`.gitkeep` + fiktive Vorlage `example_waermemengen_monate.csv`; reale DBs/Keys/CSVs sind per `.gitignore` ausgeschlossen). |
| `scripts/` | Hilfsskripte (`e2e_server.py`, `generate_pwa_icons.py`, `discover_time_programs.py`). |
| `tests/` | Automatisierte Testsuite (16 Testdateien inkl. Security- & CSS-Architektur-Guards). |
| [`architecture.md`](architecture.md) | Vollständige Architektur-, Protokoll-, Datenbank- und Sicherheits-Spezifikation. |

---

## Lizenz

Veröffentlicht unter der **MIT-Lizenz** — siehe [`LICENSE`](LICENSE).
