# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Add `.github/dependabot.yml` for weekly grouped `pip` minor/patch dependency updates with a 7-day cooldown.
- Add concise HTTP API summary and Environment Variable reference tables to `README.md`.
- Add this `CHANGELOG.md` following Keep a Changelog 1.1.0.

### Changed
- Refresh both stages of `Dockerfile` (and `architecture.md`) to the `linux/arm64`-verified patch digest `python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc` (matching `pwa-heizung`).
- Adopt Dependabot PR #1 updating pinned Python runtime dependencies in `requirements.txt`: `http_ece` (`1.2.2` → `1.2.3`), `multidict` (`7.2.1` → `7.3.0`), and `urllib3` (`2.8.0` → `2.8.1`).
- Sync Python runtime dependencies in `requirements.txt`: `cryptography` (`50.0.2` → `51.0.1`), `certifi` (`2026.10.23` → `2026.11.20`), `charset-normalizer` (`3.5.2` → `3.5.3`), `http_ece` (`1.2.1` → `1.2.2`), and `idna` (`3.20` → `3.22`).
- Update `architecture.md` and `README.md` to document multi-stage `Dockerfile` hardening (`apk upgrade --no-cache`, `--no-deps`, `pip`/`ensurepip` removal, `.dockerignore`, Dependabot), `POST /api/push/subscribe` rate limiting (`20 req/60 s`) and `32`-subscription cap (`MAX_ACTIVE_PUSH_SUBSCRIPTIONS`), Export Section 7's 4 DHW standby analytics rows, sign-aware `int16` `0xFFFF` sentinel decoding (`SENTINELS_SIGNED_2B`), the `22:45–00:14` (`minute < 15`) rollover guard with self-healing repair, and the exact backend module count (`19` modules including `__init__.py`).

### Security
- Harmonize both stages of `Dockerfile` to the `linux/arm64`-verified patch digest `python:3.12.16-alpine@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7`.

## [0.1.0] - 2026-12-08

### Added
- Initial scrubbed, anonymized blueprint release of `pwa-heizung`: single-process Python 3.12 (`aiohttp` + SQLite 3 WAL) telemetry daemon, raw-TCP HTTP/1.0 Weishaupt `CanApiJson` client with `_bus_lock` priority queue and `CM=0x05` lockout guard, 45 verified CAPI registers, mode-aware water pressure guard, bus-free weekly schedule derivation, 7-section AI Markdown export with DHW standby analytics and Heating Efficiency Index (`kWh/K`), zero-Tailwind Apple-native PWA (`pwa-heizung-v37`), W3C Web Push, fail-closed Cloudflare Access / LAN PIN two-tier auth, hardened multi-stage container, English documentation, anonymized screenshots, and automated test suite.
