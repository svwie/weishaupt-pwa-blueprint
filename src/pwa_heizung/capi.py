"""Weishaupt CanApiJson HTTP/1.0 bracket-framed client and priority bus coordinator."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import logging
import math
import time
from typing import Any

from .catalog import CapiParameter
from .fault_codes import (
    F_CODES,
    W_CODES,
    format_fault_code,
    get_module_name,
    resolve_fault_details,
)


def _parse_content_length(header_bytes: bytes) -> int | None:
    for line in header_bytes.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-length":
            try:
                parsed_len = int(value.strip())
                return parsed_len if parsed_len >= 0 else None
            except ValueError:
                return None
    return None

logger = logging.getLogger(__name__)

CMD_GET = 0x01
CMD_RESPONSE = 0x02
CMD_SET = 0x03
CMD_ACK = 0x04
CMD_ERROR = 0x05

SENTINELS_SIGNED_2B = frozenset({0x8000, 0x7FFF})
SENTINELS_UNSIGNED_2B = frozenset({0xFFFF})
SENTINELS_SIGNED_4B = frozenset({0x80000000, 0x7FFFFFFF})
SENTINELS_UNSIGNED_4B = frozenset({0xFFFFFFFF})


class CapiError(Exception):
    """Raised when the boiler returns CMD_ERROR (0x05) or invalid CAPI framing."""


class CapiReadbackMismatchError(CapiError):
    """Raised when immediate read-back after SET does not match requested value."""

    def __init__(self, message: str, actual_value: float | None = None):
        super().__init__(message)
        self.actual_value = actual_value


@dataclass(frozen=True)
class DecodedFrame:
    """Decoded CAPI VG response frame."""

    cm: int
    mi: int
    mx: int
    ox: int
    os: int
    vs: int
    raw_hex: str
    raw_int: int | None
    decoded: float | None


@dataclass(frozen=True)
class WriteVerificationResult:
    """Result of a verified CAPI SET + ACK + GET read-back cycle."""

    param_key: str
    requested_value: float
    sent_raw_hex: str
    verified_raw_hex: str
    verified_decoded: float | None
    latency_ms: int


def encode_raw_value_hex(param: CapiParameter, value: float) -> str:
    """Encode a physical numeric value into big-endian two's complement hex."""
    scaled = int(round(value / param.scale))
    raw_bytes = scaled.to_bytes(param.vs, byteorder="big", signed=param.signed)
    return raw_bytes.hex()


def encode_vg_get(param: CapiParameter) -> str:
    """Build a CAPI GET (0x01) VG hex string."""
    return (
        f"{CMD_GET:02x}{param.mi:02x}{param.mx:02x}"
        f"{param.ox:04x}{param.os:02x}{param.vs:04x}"
        + ("00" * param.vs)
    )


def encode_vg_set(
    param: CapiParameter,
    value: float,
    raw_hex_override: str | None = None,
) -> str:
    """Build a CAPI SET (0x03) VG hex string."""
    va_hex = raw_hex_override.lower() if raw_hex_override else encode_raw_value_hex(param, value)
    if len(va_hex) != param.vs * 2:
        raise ValueError(f"Invalid raw hex length for {param.key}: {va_hex}")
    return (
        f"{CMD_SET:02x}{param.mi:02x}{param.mx:02x}"
        f"{param.ox:04x}{param.os:02x}{param.vs:04x}{va_hex}"
    )


def decode_vg_frame(
    vg: str,
    signed: bool = False,
    scale: float = 1.0,
) -> DecodedFrame:
    """Decode a CAPI VG hex string into a structured DecodedFrame."""
    vg_clean = vg.strip().lower()
    if len(vg_clean) < 16:
        raise CapiError(f"VG frame too short: {vg!r}")

    try:
        cm = int(vg_clean[0:2], 16)
        mi = int(vg_clean[2:4], 16)
        mx = int(vg_clean[4:6], 16)
        ox = int(vg_clean[6:10], 16)
        os_ = int(vg_clean[10:12], 16)
        vs = int(vg_clean[12:16], 16)
    except ValueError as exc:
        raise CapiError(f"Malformed VG header hex in {vg!r}: {exc}") from exc
    va_hex = vg_clean[16 : 16 + vs * 2]

    if cm != CMD_RESPONSE or vs == 0 or len(va_hex) < vs * 2:
        return DecodedFrame(
            cm=cm,
            mi=mi,
            mx=mx,
            ox=ox,
            os=os_,
            vs=vs,
            raw_hex=va_hex,
            raw_int=None,
            decoded=None,
        )

    try:
        raw_bytes = bytes.fromhex(va_hex)
    except ValueError as exc:
        raise CapiError(f"Malformed VG payload hex in {vg!r}: {exc}") from exc
    raw_int = int.from_bytes(raw_bytes, byteorder="big", signed=signed)
    raw_uint = int.from_bytes(raw_bytes, byteorder="big", signed=False)

    sentinels = (
        (SENTINELS_SIGNED_2B if signed else SENTINELS_UNSIGNED_2B)
        if vs == 2
        else (SENTINELS_SIGNED_4B if signed else SENTINELS_UNSIGNED_4B)
        if vs == 4
        else ()
    )
    if raw_uint in sentinels:
        return DecodedFrame(
            cm=cm,
            mi=mi,
            mx=mx,
            ox=ox,
            os=os_,
            vs=vs,
            raw_hex=va_hex,
            raw_int=raw_int,
            decoded=None,
        )

    return DecodedFrame(
        cm=cm,
        mi=mi,
        mx=mx,
        ox=ox,
        os=os_,
        vs=vs,
        raw_hex=va_hex,
        raw_int=raw_int,
        decoded=round(raw_int * scale, 4),
    )


def decode_fault_block(va_hex: str) -> dict[str, Any]:
    """Decode the 8-byte CANopen fault block (01/00/263F/00).

    Byte structure:
    - Bytes 0..1 (b[0]..b[1]): Header/status mask (0xFFFF = active entry)
    - Byte 2 (b[2]): Severity/type (0x00 = OK, 0x01 = Warning W, 0x02 = Fault F)
    - Byte 3 (b[3]): Source status / flag
    - Bytes 4..5 (b[4]..b[5]): Numeric code (uint16 big-endian)
    - Byte 6 (b[6]): CAN Node MI (0x01=SG, 0x02=HK1, 0x03=WW, 0x07=WTC, 0x09=VPT)
    - Byte 7 (b[7]): Module index MX
    """
    clean = (va_hex or "").strip().lower()
    if len(clean) < 16 or clean.startswith("0000") or clean == "0" * 16:
        return {
            "raw_hex": clean,
            "header_mask": 0,
            "is_active": False,
            "severity": "ok",
            "type_code": 0,
            "message_type": "Keine Meldung",
            "source_flag": 0,
            "raw_code": 0,
            "code_formatted": "OK",
            "title": "Keine Störung",
            "description": "Normalbetrieb (Keine Meldung)",
            "active_fault_code": 0,
            "module_mi": 0,
            "module_mx": 0,
            "module_name": "System",
            "status_word": 0,
        }

    try:
        header_mask = int(clean[0:4], 16)
        type_code = int(clean[4:6], 16)
        source_flag = int(clean[6:8], 16)
        raw_code = int(clean[8:12], 16)
        module_mi = int(clean[12:14], 16)
        module_mx = int(clean[14:16], 16)
    except ValueError:
        return {
            "raw_hex": clean,
            "header_mask": 0,
            "is_active": False,
            "severity": "ok",
            "type_code": 0,
            "message_type": "Keine Meldung",
            "source_flag": 0,
            "raw_code": 0,
            "code_formatted": "OK",
            "title": "Keine Störung",
            "description": "Normalbetrieb (Keine Meldung)",
            "active_fault_code": 0,
            "module_mi": 0,
            "module_mx": 0,
            "module_name": "System",
            "status_word": 0,
        }

    status_word = int(clean[4:8], 16)

    # Classify severity
    if header_mask != 0xFFFF or raw_code == 0:
        severity = "ok"
        message_type = "Keine Meldung"
    elif type_code == 2 or (type_code == 1 and source_flag == 1 and raw_code in F_CODES and raw_code not in W_CODES):
        # Fault (F)
        severity = "error"
        message_type = "Fehler"
    elif type_code == 1:
        # Warning (W)
        severity = "warning"
        message_type = "Warnung"
    else:
        severity = "ok"
        message_type = "Keine Meldung"

    code_formatted = format_fault_code(severity, raw_code)
    title, desc = resolve_fault_details(severity, raw_code)
    module_name = get_module_name(module_mi)

    return {
        "raw_hex": clean,
        "header_mask": header_mask,
        "is_active": severity in ("warning", "error") and header_mask == 0xFFFF,
        "severity": severity,
        "type_code": type_code,
        "message_type": message_type,
        "source_flag": source_flag,
        "raw_code": raw_code,
        "code_formatted": code_formatted,
        "title": title,
        "description": desc,
        "active_fault_code": raw_code if severity == "error" else 0,
        "module_mi": module_mi,
        "module_mx": module_mx,
        "module_name": module_name,
        "status_word": status_word,
    }


class _NonRetriableCapiError(CapiError):
    """Protocol/authentication failure that must not be retried under _bus_lock."""


@dataclass
class _PendingWrite:
    param: CapiParameter
    value: float
    raw_hex_override: str | None
    future: asyncio.Future[WriteVerificationResult]
    waiters: int = 0


class CanApiClient:
    """Serialized, bracket-framed HTTP/1.0 client for Weishaupt CanApiJson.json."""

    def __init__(
        self,
        host: str = "192.168.51.2",
        port: int = 80,
        username: str = "admin",
        password: str = "",
        min_request_interval: float = 0.35,
        max_params_per_request: int = 5,
        request_timeout: float = 4.0,
        post_data_timeout: float = 0.25,
    ) -> None:
        self.host = host
        self.port = port
        self._auth_b64 = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        self.min_request_interval = min_request_interval
        self.max_params_per_request = max(1, min(6, max_params_per_request))
        self.request_timeout = request_timeout
        self.post_data_timeout = post_data_timeout

        self._bus_lock = asyncio.Lock()
        self._last_request_ts: float = 0.0
        self._pending_writes: dict[tuple[int, int, int, int], _PendingWrite] = {}
        self.last_latency_ms: int = 0
        self.consecutive_failures: int = 0
        self.last_error: str | None = None

    async def _respect_rate_limit(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_request_ts
        if elapsed < self.min_request_interval:
            await asyncio.sleep(self.min_request_interval - elapsed)

    async def _send_raw_capi_unlocked(self, vgs: list[str]) -> list[str]:
        """Execute a single HTTP/1.0 POST to /ajax/CanApiJson.json (caller must hold _bus_lock)."""
        await self._respect_rate_limit()
        capi_obj: dict[str, Any] = {"NN": len(vgs)}
        for idx, vg in enumerate(vgs, start=1):
            capi_obj[f"N{idx:02d}"] = {"VG": vg}
        payload_bytes = json.dumps(
            {"ID": "12345678", "SRC": "DDC", "CAPI": capi_obj},
            separators=(",", ":"),
        ).encode("ascii")

        request_bytes = (
            f"POST /ajax/CanApiJson.json HTTP/1.0\r\n"
            f"Host: {self.host}\r\n"
            f"Authorization: Basic {self._auth_b64}\r\n"
            f"Referer: http://{self.host}/\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload_bytes)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload_bytes

        last_exc: Exception | None = None
        for attempt in range(3):
            t0 = time.monotonic()
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port),
                    timeout=self.request_timeout,
                )
                writer.write(request_bytes)
                await asyncio.wait_for(writer.drain(), timeout=self.request_timeout)

                buf = bytearray()
                header_end = -1
                content_length: int | None = None
                parsed_early: dict[str, Any] | None = None
                decoder = json.JSONDecoder()
                body_received = False
                while True:
                    read_timeout = self.post_data_timeout if body_received else self.request_timeout
                    try:
                        chunk = await asyncio.wait_for(reader.read(4096), timeout=read_timeout)
                    except asyncio.TimeoutError:
                        if body_received:
                            break
                        raise
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if header_end < 0:
                        header_end = buf.find(b"\r\n\r\n")
                        if header_end >= 0:
                            content_length = _parse_content_length(bytes(buf[:header_end]))
                    if header_end >= 0:
                        body_bytes = bytes(buf[header_end + 4 :])
                        if content_length is not None:
                            if len(body_bytes) > 0:
                                body_received = True
                            if len(body_bytes) >= content_length:
                                break
                        else:
                            stripped = body_bytes.strip()
                            if len(stripped) > 0:
                                body_received = True
                                decoded_body = stripped.decode("latin1")
                                try:
                                    obj, end_idx = decoder.raw_decode(decoded_body)
                                except json.JSONDecodeError:
                                    pass
                                else:
                                    if end_idx == len(decoded_body) and isinstance(obj, dict):
                                        parsed_early = obj
                                        break

                self._last_request_ts = time.monotonic()
                self.last_latency_ms = int((self._last_request_ts - t0) * 1000)

                if header_end < 0:
                    raise CapiError("Missing HTTP header separator from boiler")
                header_bytes = bytes(buf[:header_end])
                body_bytes = bytes(buf[header_end + 4 :])
                if content_length is not None:
                    body_bytes = body_bytes[:content_length]
                status_line = (
                    header_bytes.split(b"\r\n", 1)[0].decode("latin1", errors="replace").strip()
                )
                status_parts = status_line.split(None, 2)
                if (
                    len(status_parts) < 2
                    or not status_parts[0].startswith("HTTP/")
                    or status_parts[1] != "200"
                ):
                    if len(status_parts) >= 2 and status_parts[1] in ("401", "403"):
                        raise _NonRetriableCapiError(f"Boiler HTTP auth error: {status_line}")
                    raise CapiError(f"Boiler HTTP status error: {status_line}")

                parsed = parsed_early if parsed_early is not None else json.loads(body_bytes.decode("latin1"))
                capi_resp = parsed.get("CAPI", {})
                out_vgs = [
                    str(capi_resp.get(f"N{idx:02d}", {}).get("VG", ""))
                    for idx in range(1, len(vgs) + 1)
                ]
                self.consecutive_failures = 0
                self.last_error = None
                return out_vgs

            except _NonRetriableCapiError as exc:
                self._last_request_ts = time.monotonic()
                last_exc = exc
                break
            except Exception as exc:
                self._last_request_ts = time.monotonic()
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.4 * (attempt + 1))
            finally:
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:
                        pass

        self.consecutive_failures += 1
        self.last_error = str(last_exc)
        raise CapiError(f"Failed CAPI request to {self.host}:{self.port}: {last_exc}") from last_exc

    async def read_parameters(
        self,
        params: list[CapiParameter] | tuple[CapiParameter, ...],
    ) -> dict[str, DecodedFrame]:
        """Read a list of parameters in batches of <= max_params_per_request, yielding to pending writes."""
        results: dict[str, DecodedFrame] = {}
        for i in range(0, len(params), self.max_params_per_request):
            # Yield briefly if a priority write is waiting
            if self._pending_writes:
                await asyncio.sleep(0.01)
            batch = params[i : i + self.max_params_per_request]
            vgs = [encode_vg_get(p) for p in batch]
            async with self._bus_lock:
                resp_vgs = await self._send_raw_capi_unlocked(vgs)
            for param, resp_vg in zip(batch, resp_vgs):
                if resp_vg:
                    results[param.key] = decode_vg_frame(
                        resp_vg,
                        signed=param.signed,
                        scale=param.scale,
                    )
        return results

    async def write_parameter(
        self,
        param: CapiParameter,
        value: float,
        raw_hex_override: str | None = None,
    ) -> WriteVerificationResult:
        """Priority CAPI write with last-write-wins coalescing, ACK check, and immediate read-back."""
        if not param.writable:
            raise CapiError(f"Parameter {param.key} is read-only and cannot be written")
        if raw_hex_override is None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"Invalid non-finite value for {param.key}: {value!r}")
            fval = float(value)
            if param.min_value is not None and fval < param.min_value - 1e-6:
                raise ValueError(
                    f"Value {fval} below catalog minimum {param.min_value} for {param.key}"
                )
            if param.max_value is not None and fval > param.max_value + 1e-6:
                raise ValueError(
                    f"Value {fval} above catalog maximum {param.max_value} for {param.key}"
                )

        addr = param.address_tuple
        existing = self._pending_writes.get(addr)
        if existing is not None and not existing.future.done():
            # Last-write-wins coalescing before bus acquisition
            existing.value = value
            existing.raw_hex_override = raw_hex_override
            existing.waiters += 1
            return await existing.future

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[WriteVerificationResult] = loop.create_future()
        pending = _PendingWrite(
            param=param,
            value=value,
            raw_hex_override=raw_hex_override,
            future=fut,
        )
        self._pending_writes[addr] = pending

        try:
            async with self._bus_lock:
                # Pop from pending map now that we hold the bus lock
                current = self._pending_writes.pop(addr, pending)
                if current.future.done():
                    return await current.future

                t0 = time.monotonic()
                try:
                    target_val = current.value
                    set_vg = encode_vg_set(param, target_val, current.raw_hex_override)
                    sent_raw_hex = set_vg[16:]

                    # 1. Send SET (0x03) and verify ACK (0x04)
                    ack_vgs = await self._send_raw_capi_unlocked([set_vg])
                    if not ack_vgs or not ack_vgs[0] or len(ack_vgs[0].strip()) < 2:
                        raise CapiError(f"Empty ACK response for {param.key}")
                    try:
                        ack_cm = int(ack_vgs[0].strip()[0:2], 16)
                    except ValueError as exc:
                        raise CapiError(
                            f"Malformed ACK frame {ack_vgs[0]!r} for {param.key}: {exc}"
                        ) from exc
                    if ack_cm == CMD_ERROR:
                        raise CapiError(f"Boiler rejected SET for {param.key} with CMD_ERROR (0x05)")
                    if ack_cm != CMD_ACK:
                        raise CapiError(f"Unexpected CAPI ACK command 0x{ack_cm:02x} for {param.key}")

                    # 2. Immediate read-back GET (0x01) -> RESPONSE (0x02)
                    get_vg = encode_vg_get(param)
                    read_vgs = await self._send_raw_capi_unlocked([get_vg])
                    if not read_vgs or not read_vgs[0]:
                        raise CapiError(f"Empty read-back response for {param.key}")
                    decoded_frame = decode_vg_frame(
                        read_vgs[0],
                        signed=param.signed,
                        scale=param.scale,
                    )
                    if decoded_frame.cm != CMD_RESPONSE:
                        raise CapiError(f"Read-back failed with CM=0x{decoded_frame.cm:02x}")

                    # One-shot triggers (like ww_push) may reset to 0 or stay 1; normal registers must match
                    if param.key != "ww_push":
                        if decoded_frame.decoded is None:
                            raise CapiReadbackMismatchError(
                                f"Read-back returned sentinel/unreadable value (0x{decoded_frame.raw_hex}) for {param.key}",
                                actual_value=None,
                            )
                        tol = max(param.scale * 1.1, 0.05)
                        if abs(decoded_frame.decoded - target_val) > tol:
                            raise CapiReadbackMismatchError(
                                f"Read-back mismatch for {param.key}: requested {target_val}, got {decoded_frame.decoded}",
                                actual_value=decoded_frame.decoded,
                            )

                    total_ms = int((time.monotonic() - t0) * 1000)
                    result = WriteVerificationResult(
                        param_key=param.key,
                        requested_value=target_val,
                        sent_raw_hex=sent_raw_hex,
                        verified_raw_hex=decoded_frame.raw_hex,
                        verified_decoded=(
                            target_val if param.key == "ww_push" else decoded_frame.decoded
                        ),
                        latency_ms=total_ms,
                    )
                    if not current.future.done():
                        current.future.set_result(result)
                    return result
                except Exception as exc:
                    if not current.future.done():
                        if current.waiters > 0:
                            current.future.set_exception(exc)
                        else:
                            current.future.cancel()
                    raise
                except BaseException:
                    if not current.future.done():
                        if current.waiters > 0:
                            current.future.set_exception(
                                CapiError(f"Write for {param.key} cancelled before completion")
                            )
                        else:
                            current.future.cancel()
                    raise
        except BaseException:
            if self._pending_writes.get(addr) is pending:
                self._pending_writes.pop(addr, None)
            if not pending.future.done():
                if pending.waiters > 0:
                    pending.future.set_exception(
                        CapiError(f"Pending write for {param.key} cancelled")
                    )
                else:
                    pending.future.cancel()
            raise
        finally:
            if self._pending_writes.get(addr) is pending:
                self._pending_writes.pop(addr, None)
