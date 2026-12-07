"""Application configuration loaded from environment variables."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re

from .alert_manager import DEFAULT_DEBOUNCE_SECONDS

_PIN_4DIGIT_RE = re.compile(r"^\d{4}$")


def normalize_admin_pin(raw_pin: str) -> str:
    """Enforce a strict 4-digit numeric PIN; fail closed to empty string otherwise."""
    cleaned = (raw_pin or "").strip()
    return cleaned if _PIN_4DIGIT_RE.fullmatch(cleaned) else ""


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration for pwa-heizung."""

    boiler_host: str = "192.168.51.2"
    boiler_port: int = 80
    boiler_user: str = "admin"
    boiler_password: str = ""
    db_path: Path = field(
        default_factory=lambda: Path(__file__).resolve().parents[2] / "data" / "telemetry.db"
    )
    static_dir: Path = field(
        default_factory=lambda: Path(__file__).resolve().parents[2] / "client"
    )
    host: str = "0.0.0.0"
    port: int = 3000
    poll_interval_s: int = 60
    stale_threshold_s: int = 180
    admin_email: str = ""
    allowed_emails: tuple[str, ...] = ()
    admin_pin: str = ""
    cf_team_domain: str = ""
    cf_expected_aud: str = ""
    require_cf_access: bool = False
    nominal_power_kw: float = 15.0
    min_power_kw: float = 2.0
    enable_background_poller: bool = True
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:owner@example.com"
    alert_debounce_seconds: int = DEFAULT_DEBOUNCE_SECONDS
    schedule_tz: str = "Europe/Berlin"

    def __post_init__(self) -> None:
        object.__setattr__(self, "admin_pin", normalize_admin_pin(self.admin_pin))
        if self.poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        if self.stale_threshold_s < self.poll_interval_s:
            raise ValueError("stale_threshold_s must be >= poll_interval_s")
        if self.alert_debounce_seconds < 0:
            raise ValueError("alert_debounce_seconds must be non-negative")
        if self.require_cf_access and (
            not self.cf_team_domain.strip() or not self.cf_expected_aud.strip()
        ):
            raise ValueError(
                "require_cf_access=True requires both cf_team_domain and cf_expected_aud"
            )

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> AppConfig:
        repo_root = Path(__file__).resolve().parents[2]
        dotenv_vals: dict[str, str] = {}
        env_file = dotenv_path if dotenv_path is not None else (repo_root / ".env")
        if env_file.exists():
            for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                dotenv_vals[k.strip()] = v.strip().strip('"').strip("'")

        def env_str(key: str, default: str) -> str:
            return os.environ.get(key, dotenv_vals.get(key, default))

        admin_email = env_str("ADMIN_EMAIL", "").strip().lower()
        raw_allowed = env_str("ALLOWED_EMAILS", admin_email)
        allowed_emails = tuple(
            dict.fromkeys(e.strip().lower() for e in raw_allowed.split(",") if e.strip())
        )
        cf_team_domain = env_str("CF_TEAM_DOMAIN", "").strip().lower()
        cf_expected_aud = env_str("CF_EXPECTED_AUD", "").strip()
        require_cf_raw = env_str("REQUIRE_CF_ACCESS", "1" if cf_expected_aud else "0").strip()
        vapid_private_key = env_str("VAPID_PRIVATE_KEY", "").strip()
        vapid_subject = env_str("VAPID_SUBJECT", "").strip() or "mailto:owner@example.com"
        debounce_raw = env_str("ALERT_DEBOUNCE_SECONDS", "").strip()
        alert_debounce_seconds = (
            int(debounce_raw) if debounce_raw else DEFAULT_DEBOUNCE_SECONDS
        )
        schedule_tz = env_str("SCHEDULE_TZ", "").strip() or "Europe/Berlin"

        return cls(
            boiler_host=env_str("BOILER_HOST", "192.168.51.2").strip(),
            boiler_port=int(env_str("BOILER_PORT", "80")),
            boiler_user=env_str("BOILER_USER", "admin").strip(),
            boiler_password=env_str("BOILER_PASSWORD", ""),
            db_path=Path(env_str("DB_PATH", str(repo_root / "data" / "telemetry.db"))),
            static_dir=Path(env_str("STATIC_DIR", str(repo_root / "client"))),
            host=env_str("HOST", "0.0.0.0"),
            port=int(env_str("PORT", "3000")),
            poll_interval_s=max(15, int(env_str("POLL_INTERVAL_S", "60"))),
            stale_threshold_s=max(60, int(env_str("STALE_THRESHOLD_S", "180"))),
            admin_email=admin_email,
            allowed_emails=allowed_emails,
            admin_pin=normalize_admin_pin(env_str("ADMIN_PIN", "")),
            cf_team_domain=cf_team_domain,
            cf_expected_aud=cf_expected_aud,
            require_cf_access=require_cf_raw not in ("0", "false", "False", ""),
            nominal_power_kw=float(env_str("NOMINAL_POWER_KW", "15.0")),
            min_power_kw=float(env_str("MIN_POWER_KW", "2.0")),
            enable_background_poller=env_str("ENABLE_BACKGROUND_POLLER", "1")
            not in ("0", "false", "False"),
            vapid_private_key=vapid_private_key,
            vapid_subject=vapid_subject,
            alert_debounce_seconds=alert_debounce_seconds,
            schedule_tz=schedule_tz,
        )
