"""Unit tests for the Docker container healthcheck module."""
from __future__ import annotations

import email.message
import io
import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from pwa_heizung.healthcheck import DEFAULT_HEALTH_URL, DEFAULT_TIMEOUT_S, check_health, main


class _DummyResponse:
    """Minimal context-manager HTTP response stub for urlopen."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _DummyResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def _make_http_error(code: int, body: bytes, url: str = DEFAULT_HEALTH_URL) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=email.message.Message(),
        fp=io.BytesIO(body),
    )


def test_http_200_db_ok_true_returns_zero() -> None:
    payload = json.dumps({"status": "ok", "db_ok": True, "boiler_online": True}).encode("utf-8")
    with patch("urllib.request.urlopen", return_value=_DummyResponse(200, payload)) as mock_open:
        rc = check_health()

    assert rc == 0
    mock_open.assert_called_once_with(DEFAULT_HEALTH_URL, timeout=DEFAULT_TIMEOUT_S)


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"status": "error", "db_ok": False}).encode("utf-8"),
        json.dumps({"status": "ok", "db_ok": 1}).encode("utf-8"),
        json.dumps({"status": "ok"}).encode("utf-8"),
        json.dumps(["not", "a", "dict"]).encode("utf-8"),
        b"not-json",
        b"",
    ],
)
def test_http_200_invalid_or_db_not_ok_returns_one(body: bytes) -> None:
    with patch("urllib.request.urlopen", return_value=_DummyResponse(200, body)):
        assert check_health() == 1


def test_http_503_db_ok_true_returns_zero() -> None:
    payload = json.dumps(
        {"status": "degraded", "db_ok": True, "boiler_online": False}
    ).encode("utf-8")
    err = _make_http_error(503, payload)
    with patch("urllib.request.urlopen", side_effect=err):
        assert check_health() == 0


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"status": "error", "db_ok": False}).encode("utf-8"),
        json.dumps({"status": "error", "db_ok": "true"}).encode("utf-8"),
        json.dumps({"status": "degraded"}).encode("utf-8"),
        json.dumps(["list"]).encode("utf-8"),
        b"{malformed-json",
        b"",
        b"\xff\xfe\xfd",
    ],
)
def test_http_503_db_not_ok_or_malformed_returns_one(body: bytes) -> None:
    err = _make_http_error(503, body)
    with patch("urllib.request.urlopen", side_effect=err):
        assert check_health() == 1


@pytest.mark.parametrize("status_code", [404, 500, 502])
def test_http_non_200_503_errors_return_one(status_code: int) -> None:
    payload = json.dumps({"status": "error", "db_ok": True}).encode("utf-8")
    err = _make_http_error(status_code, payload)
    with patch("urllib.request.urlopen", side_effect=err):
        assert check_health() == 1


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
        OSError("network unreachable"),
    ],
)
def test_network_error_or_timeout_returns_one(exc: BaseException) -> None:
    with patch("urllib.request.urlopen", side_effect=exc):
        assert check_health() == 1


def test_main_returns_check_health_exit_code() -> None:
    with patch("pwa_heizung.healthcheck.check_health", return_value=0):
        assert main() == 0
    with patch("pwa_heizung.healthcheck.check_health", return_value=1):
        assert main() == 1


def test_module_entrypoint_exits_one_when_unreachable() -> None:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; "
            "from unittest.mock import patch; "
            "import urllib.error; "
            "with patch('urllib.request.urlopen', side_effect=urllib.error.URLError('down')): "
            "runpy.run_module('pwa_heizung.healthcheck', run_name='__main__')",
        ],
        env={"PYTHONPATH": src_dir},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
