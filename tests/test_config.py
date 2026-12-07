"""Unit tests for centralized AppConfig.from_env() parsing and app/route wiring."""
from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import Vapid
import pytest

from pwa_heizung.app import ALERT_MANAGER_KEY, PUSH_SERVICE_KEY, create_app
from pwa_heizung.config import AppConfig
from pwa_heizung.db import TelemetryDB
from pwa_heizung.push import get_public_key_b64


def _make_raw_vapid_b64() -> tuple[str, str]:
    priv = ec.generate_private_key(ec.SECP256R1())
    raw = priv.private_numbers().private_value.to_bytes(32, "big")
    priv_b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    pub_b64 = get_public_key_b64(Vapid(priv))
    return priv_b64, pub_b64


def test_appconfig_from_env_reads_dotenv_optional_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in (
        "VAPID_PRIVATE_KEY",
        "VAPID_SUBJECT",
        "ALERT_DEBOUNCE_SECONDS",
        "SCHEDULE_TZ",
        "NOMINAL_POWER_KW",
        "MIN_POWER_KW",
        "ENABLE_BACKGROUND_POLLER",
        "REQUIRE_CF_ACCESS",
        "CF_TEAM_DOMAIN",
        "CF_EXPECTED_AUD",
    ):
        monkeypatch.delenv(key, raising=False)

    vapid_b64, _ = _make_raw_vapid_b64()
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                f"VAPID_PRIVATE_KEY={vapid_b64}",
                "VAPID_SUBJECT=mailto:alerts@example.com",
                "ALERT_DEBOUNCE_SECONDS=90",
                "SCHEDULE_TZ=UTC",
                "NOMINAL_POWER_KW=18.5",
                "MIN_POWER_KW=2.5",
                "ENABLE_BACKGROUND_POLLER=0",
            ]
        ),
        encoding="utf-8",
    )

    cfg = AppConfig.from_env(dotenv_path=dotenv_file)
    assert cfg.vapid_private_key == vapid_b64
    assert cfg.vapid_subject == "mailto:alerts@example.com"
    assert cfg.alert_debounce_seconds == 90
    assert cfg.schedule_tz == "UTC"
    assert cfg.nominal_power_kw == 18.5
    assert cfg.min_power_kw == 2.5
    assert cfg.enable_background_poller is False


def test_appconfig_from_env_os_environ_overrides_dotenv_and_empty_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    for key in (
        "VAPID_PRIVATE_KEY",
        "VAPID_SUBJECT",
        "ALERT_DEBOUNCE_SECONDS",
        "SCHEDULE_TZ",
        "REQUIRE_CF_ACCESS",
        "CF_TEAM_DOMAIN",
        "CF_EXPECTED_AUD",
    ):
        monkeypatch.delenv(key, raising=False)

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                "VAPID_PRIVATE_KEY=",
                "VAPID_SUBJECT=",
                "ALERT_DEBOUNCE_SECONDS=",
                "SCHEDULE_TZ=",
            ]
        ),
        encoding="utf-8",
    )

    cfg_defaults = AppConfig.from_env(dotenv_path=dotenv_file)
    assert cfg_defaults.vapid_private_key == ""
    assert cfg_defaults.vapid_subject == "mailto:owner@example.com"
    assert cfg_defaults.alert_debounce_seconds == 180
    assert cfg_defaults.schedule_tz == "Europe/Berlin"

    monkeypatch.setenv("VAPID_SUBJECT", "mailto:override@example.com")
    monkeypatch.setenv("ALERT_DEBOUNCE_SECONDS", "45")
    monkeypatch.setenv("SCHEDULE_TZ", "Europe/Vienna")

    cfg_override = AppConfig.from_env(dotenv_path=dotenv_file)
    assert cfg_override.vapid_subject == "mailto:override@example.com"
    assert cfg_override.alert_debounce_seconds == 45
    assert cfg_override.schedule_tz == "Europe/Vienna"


def test_appconfig_rejects_negative_alert_debounce_seconds():
    with pytest.raises(ValueError, match="alert_debounce_seconds"):
        AppConfig(alert_debounce_seconds=-1, enable_background_poller=False)


async def test_create_app_and_schedule_route_use_appconfig_not_ad_hoc_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vapid_b64, expected_pub_b64 = _make_raw_vapid_b64()
    ambient_priv_b64, _ = _make_raw_vapid_b64()
    # Set conflicting ambient environment variables to prove create_app and handle_schedule
    # use AppConfig values rather than ad-hoc os.environ.get() calls.
    monkeypatch.setenv("VAPID_PRIVATE_KEY", ambient_priv_b64)
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:ambient-ignored@example.com")
    monkeypatch.setenv("ALERT_DEBOUNCE_SECONDS", "999")
    monkeypatch.setenv("SCHEDULE_TZ", "America/New_York")

    db = TelemetryDB(tmp_path / "cfg_test.db")
    db.init_schema()
    cfg = AppConfig(
        db_path=tmp_path / "cfg_test.db",
        enable_background_poller=False,
        vapid_private_key=vapid_b64,
        vapid_subject="mailto:configured@example.com",
        alert_debounce_seconds=60,
        schedule_tz="Europe/Zurich",
    )

    app = create_app(cfg, db=db)
    assert app[PUSH_SERVICE_KEY].subject == "mailto:configured@example.com"
    assert app[PUSH_SERVICE_KEY].public_key_b64 == expected_pub_b64
    assert app[ALERT_MANAGER_KEY].debounce_seconds == 60
    # Because vapid_private_key was passed via AppConfig, no auto-generated PEM file was needed
    assert not (tmp_path / "vapid_private_key.pem").exists()

    captured_tz: list[str] = []

    def _spy_derive_schedule(circuit: str, rows, now_ts: int, tz_name: str = "Europe/Berlin"):
        captured_tz.append(tz_name)
        return {"circuit": circuit, "days": [], "next_switch": None}

    with patch("pwa_heizung.routes_telemetry.derive_schedule", side_effect=_spy_derive_schedule):
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/schedule?circuit=hk1")
            assert resp.status == 200
    assert captured_tz == ["Europe/Zurich"]
