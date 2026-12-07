"""Docker container healthcheck probe for the local `/api/health` endpoint."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

DEFAULT_HEALTH_URL = "http://127.0.0.1:3000/api/health"
DEFAULT_TIMEOUT_S = 4.0


def _is_db_healthy(body: bytes) -> bool:
    """Return True iff *body* decodes to a JSON object with ``db_ok is True``."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(data, dict) and data.get("db_ok") is True


def check_health(
    url: str = DEFAULT_HEALTH_URL,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> int:
    """Probe ``/api/health`` and return a Docker HEALTHCHECK exit code (0 or 1).

    Returns ``0`` on HTTP 200 or HTTP 503 when the JSON payload confirms
    ``db_ok is True`` (allowing planned boiler offline/maintenance periods to
    keep the container healthy as long as the HTTP server and SQLite work).
    Returns ``1`` on any other HTTP status, ``db_ok != True``, invalid JSON,
    network error, or timeout.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if getattr(resp, "status", None) != 200:
                return 1
            body = resp.read()
    except urllib.error.HTTPError as err:
        try:
            if err.code != 503:
                return 1
            body = err.read()
        except OSError:
            return 1
        finally:
            err.close()
    except (urllib.error.URLError, OSError, TimeoutError):
        return 1

    return 0 if _is_db_healthy(body) else 1


def main() -> int:
    """CLI entrypoint for ``python3 -m pwa_heizung.healthcheck``."""
    return check_health()


if __name__ == "__main__":
    raise SystemExit(main())
