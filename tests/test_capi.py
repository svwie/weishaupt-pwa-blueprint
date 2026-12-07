"""Unit and integration tests for Weishaupt CAPI protocol framing and priority bus."""
from __future__ import annotations

import asyncio
import json
import pytest

from pwa_heizung.catalog import PARAMETERS, get_param
from pwa_heizung.capi import (
    CMD_ACK,
    CMD_ERROR,
    CMD_GET,
    CMD_RESPONSE,
    CMD_SET,
    CanApiClient,
    CapiError,
    CapiReadbackMismatchError,
    decode_fault_block,
    decode_vg_frame,
    encode_vg_get,
    encode_vg_set,
)


def test_encode_vg_get_and_set_signed_and_unsigned():
    p_out = get_param("sg_aussentemperatur")
    assert encode_vg_get(p_out) == "01010026b10200020000"

    # Negative temperature: -5.5 °C -> -55 -> 0xFFC9
    vg_neg = encode_vg_set(p_out, -5.5)
    assert vg_neg == "03010026b1020002ffc9"

    # Positive temperature: 21.5 °C -> 215 -> 0x00D7
    p_room = get_param("hk1_raumsoll_normal")
    assert encode_vg_set(p_room, 21.5) == "030200253a02000200d7"

    # 1-byte unsigned push: 1 -> 0x01
    p_push = get_param("ww_push")
    assert encode_vg_set(p_push, 1) == "030300254902000101"


def test_decode_vg_sentinels_and_zero():
    # Sentinel 0x8000 (-32768) -> None
    f_sentinel = decode_vg_frame("02020025070200028000", signed=True, scale=0.1)
    assert f_sentinel.cm == CMD_RESPONSE
    assert f_sentinel.decoded is None

    # Sentinel 0x7FFF (32767) -> None
    f_sentinel2 = decode_vg_frame("02020025070200027fff", signed=True, scale=0.1)
    assert f_sentinel2.decoded is None

    # Sentinel 0xFFFF -> None
    f_sentinel3 = decode_vg_frame("0202002507020002ffff", signed=False, scale=0.1)
    assert f_sentinel3.decoded is None

    # Valid 0 -> 0.0 (not None!)
    f_zero = decode_vg_frame("02070025340000020000", signed=False, scale=0.01)
    assert f_zero.decoded == 0.0

    # Negative signed value 0xFFC9 -> -5.5
    f_neg = decode_vg_frame("02010026b1020002ffc9", signed=True, scale=0.1)
    assert f_neg.decoded == -5.5

    # Dynamic VS response (requested VS=4, boiler responded VS=2: 0x001E = 30 * 0.01 = 0.3)
    f_dyn = decode_vg_frame("0209012631020002001e", signed=False, scale=0.01)
    assert f_dyn.vs == 2
    assert f_dyn.decoded == 0.3


def test_decode_fault_block():
    # 1. Live boiler response: ffff010300010700 -> Weishaupt W1 Wartung fällig
    # Byte 0..1 = ffff (active entry)
    # Byte 2 = 01 (severity: warning W)
    # Byte 3 = 03 (source status/flag)
    # Bytes 4..5 = 0001 (code 1)
    # Byte 6 = 07 (MI=07, WTC Feuerungsmanager)
    # Byte 7 = 00 (MX=00)
    info = decode_fault_block("ffff010300010700")
    assert info["severity"] == "warning"
    assert info["message_type"] == "Warnung"
    assert info["active_fault_code"] == 0
    assert info["raw_code"] == 1
    assert info["code_formatted"] == "W1"
    assert info["module_mi"] == 7
    assert info["module_mx"] == 0
    assert info["module_name"] == "WTC Feuerungsmanager"
    assert "W1 Wartung fällig" in info["description"]

    # 2. "Kein Fehler" / Nominal operating state (SQLite DB null/zero representation)
    for no_err_hex in ("", "0000000000000000", "0" * 16, None):
        ok = decode_fault_block(no_err_hex or "")
        assert ok["severity"] == "ok"
        assert ok["message_type"] == "Keine Meldung"
        assert ok["active_fault_code"] == 0
        assert ok["raw_code"] == 0
        assert ok["code_formatted"] == "OK"
        assert ok["is_active"] is False

    # 3. Active boiler error (byte 2 = 0x02, F21 Übertemperatur Kesselvorlauf / STB)
    err = decode_fault_block("ffff020100150700")
    assert err["severity"] == "error"
    assert err["message_type"] == "Fehler"
    assert err["active_fault_code"] == 21
    assert err["code_formatted"] == "F21"
    assert "Übertemperatur Kesselvorlauf" in err["description"]
    assert err["module_name"] == "WTC Feuerungsmanager"

    # Legacy mock compatibility: ffff010100150700
    err_legacy = decode_fault_block("ffff010100150700")
    assert err_legacy["severity"] == "error"
    assert err_legacy["active_fault_code"] == 21
    assert err_legacy["code_formatted"] == "F21"

    # 4. Safe fallback for unknown fault/warning codes (never raise KeyError)
    unknown_w = decode_fault_block("ffff010300630700")  # Code 99 (0x0063)
    assert unknown_w["severity"] == "warning"
    assert unknown_w["code_formatted"] == "W99"
    assert "W?? (Code 99)" in unknown_w["title"]

    unknown_f = decode_fault_block("ffff020100580700")  # Code 88 (0x0058)
    assert unknown_f["severity"] == "error"
    assert unknown_f["code_formatted"] == "F88"
    assert "F?? (Code 88)" in unknown_f["title"]


async def test_bracket_framed_http10_server_without_content_length():
    """Verify HTTP/1.0 server that omits Content-Length and keeps socket open does not hang."""

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        data = await reader.read(4096)
        assert b"POST /ajax/CanApiJson.json HTTP/1.0" in data
        body = data.split(b"\r\n\r\n", 1)[1]
        req_json = json.loads(body.decode("ascii"))
        nn = req_json["CAPI"]["NN"]
        resp_capi = {"NN": nn}
        for i in range(1, nn + 1):
            vg = req_json["CAPI"][f"N{i:02d}"]["VG"]
            cm = int(vg[0:2], 16)
            if cm == CMD_GET:
                # Return 21.0 °C (0x00D2) for 2-byte or 1 for 1-byte
                vs = int(vg[12:16], 16)
                val_hex = "00d2" if vs == 2 else ("01" * vs)
                resp_capi[f"N{i:02d}"] = {"VG": "02" + vg[2:16] + val_hex}
            elif cm == CMD_SET:
                # Return ACK (04) with 0-byte payload
                resp_capi[f"N{i:02d}"] = {"VG": "04" + vg[2:12] + "0000"}
        resp_bytes = json.dumps({"ID": "12345678", "SRC": "SYS", "CAPI": resp_capi}).encode("ascii")
        # Deliberately omit Content-Length and keep socket open until client disconnects
        writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + resp_bytes)
        await writer.drain()
        try:
            await asyncio.wait_for(reader.read(1), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="testpassword",
        min_request_interval=0.01,
        request_timeout=1.5,
        post_data_timeout=0.04,
    )
    try:
        p = get_param("hk1_raumsoll_normal")
        res = await client.read_parameters([p])
        assert res["hk1_raumsoll_normal"].decoded == 21.0

        # Test write + readback
        write_res = await client.write_parameter(p, 21.0)
        assert write_res.verified_decoded == 21.0
    finally:
        server.close()
        await server.wait_closed()


async def test_write_priority_and_last_write_wins_coalescing():
    """Verify concurrent writes to the same parameter coalesce (last-write-wins) and verify read-back."""
    state_hex = {"0200253a02": "00d2"}  # 21.0 °C
    set_calls = []

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        data = await reader.read(4096)
        body = data.split(b"\r\n\r\n", 1)[1]
        req_json = json.loads(body.decode("ascii"))
        nn = req_json["CAPI"]["NN"]
        resp_capi = {"NN": nn}
        for i in range(1, nn + 1):
            vg = req_json["CAPI"][f"N{i:02d}"]["VG"]
            cm = int(vg[0:2], 16)
            addr = vg[2:12]
            if cm == CMD_SET:
                val_hex = vg[16:]
                state_hex[addr] = val_hex
                set_calls.append(val_hex)
                await asyncio.sleep(0.03)
                resp_capi[f"N{i:02d}"] = {"VG": f"04{addr}0000"}
            elif cm == CMD_GET:
                val_hex = state_hex.get(addr, "00d2")
                resp_capi[f"N{i:02d}"] = {"VG": f"02{addr}0002{val_hex}"}
        resp_bytes = json.dumps({"ID": "12345678", "SRC": "SYS", "CAPI": resp_capi}).encode("ascii")
        writer.write(b"HTTP/1.0 200 OK\r\n\r\n" + resp_bytes)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="pw",
        min_request_interval=0.01,
    )
    try:
        p = get_param("hk1_raumsoll_normal")
        # Hold bus lock briefly while queueing two rapid writes to the same parameter
        async with client._bus_lock:
            t1 = asyncio.create_task(client.write_parameter(p, 21.5))
            t2 = asyncio.create_task(client.write_parameter(p, 22.0))
            await asyncio.sleep(0.02)
        r1, r2 = await asyncio.gather(t1, t2)
        # Coalesced: both receive the final verified state (22.0 °C = 0x00DC) and only 1 SET was sent!
        assert r1.verified_decoded == 22.0
        assert r2.verified_decoded == 22.0
        assert len(set_calls) == 1
        assert set_calls[0] == "00dc"
    finally:
        server.close()
        await server.wait_closed()


async def test_write_parameter_raises_on_sentinel_readback():
    """MAJ-06 regression: sentinel read-back (0x8000 / decoded=None) must raise CapiReadbackMismatchError."""

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        data = await reader.read(4096)
        body = data.split(b"\r\n\r\n", 1)[1]
        req_json = json.loads(body.decode("ascii"))
        nn = req_json["CAPI"]["NN"]
        resp_capi = {"NN": nn}
        for i in range(1, nn + 1):
            vg = req_json["CAPI"][f"N{i:02d}"]["VG"]
            cm = int(vg[0:2], 16)
            addr = vg[2:12]
            if cm == CMD_SET:
                resp_capi[f"N{i:02d}"] = {"VG": f"04{addr}0000"}
            elif cm == CMD_GET:
                # Boiler responds with 2-byte sentinel 0x8000 -> decoded=None
                resp_capi[f"N{i:02d}"] = {"VG": f"02{addr}00028000"}
        resp_bytes = json.dumps({"ID": "12345678", "SRC": "SYS", "CAPI": resp_capi}).encode("ascii")
        writer.write(b"HTTP/1.0 200 OK\r\n\r\n" + resp_bytes)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="pw",
        min_request_interval=0.01,
    )
    try:
        p = get_param("hk1_raumsoll_normal")
        with pytest.raises(CapiReadbackMismatchError) as exc_info:
            await client.write_parameter(p, 21.5)
        assert exc_info.value.actual_value is None
    finally:
        server.close()
        await server.wait_closed()


async def test_maj05_cancelled_write_cleans_pending_writes_and_unblocks_coalesced_waiter():
    """MAJ-05 regression: cancelling write_parameter cleans _pending_writes and avoids hanging/orphaned futures."""
    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        data = await reader.read(4096)
        body = data.split(b"\r\n\r\n", 1)[1]
        req_json = json.loads(body.decode("ascii"))
        nn = req_json["CAPI"]["NN"]
        resp_capi = {"NN": nn}
        for i in range(1, nn + 1):
            vg = req_json["CAPI"][f"N{i:02d}"]["VG"]
            cm = int(vg[0:2], 16)
            addr = vg[2:12]
            if cm == CMD_SET:
                resp_capi[f"N{i:02d}"] = {"VG": f"04{addr}0000"}
            elif cm == CMD_GET:
                resp_capi[f"N{i:02d}"] = {"VG": f"02{addr}000200dc"}
        resp_bytes = json.dumps({"ID": "12345678", "SRC": "SYS", "CAPI": resp_capi}).encode("ascii")
        writer.write(b"HTTP/1.0 200 OK\r\n\r\n" + resp_bytes)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="pw",
        min_request_interval=0.01,
    )
    try:
        p = get_param("hk1_raumsoll_normal")
        # Acquire bus lock so t1 queues into _pending_writes and t2 coalesces onto t1's future
        await client._bus_lock.acquire()
        t1 = asyncio.create_task(client.write_parameter(p, 21.5))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(client.write_parameter(p, 22.0))
        await asyncio.sleep(0.01)

        # Cancel primary writer t1 while waiting for bus lock
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # _pending_writes must be empty (no orphaned entry slowing read_parameters / breaking next write)
        assert p.address_tuple not in client._pending_writes

        # Coalesced waiter t2 must fail fast rather than hanging forever
        with pytest.raises(CapiError):
            await asyncio.wait_for(t2, timeout=0.5)

        client._bus_lock.release()

        # Subsequent write on the same parameter must succeed cleanly
        res = await client.write_parameter(p, 22.0)
        assert res.verified_decoded == 22.0
    finally:
        if client._bus_lock.locked():
            client._bus_lock.release()
        server.close()
        await server.wait_closed()


async def test_min06_retry_failure_count_auth_no_retry_status_line_and_bad_hex(monkeypatch):
    """MIN-06 regressions: single failure count per call, no retry on 401/403, strict status line, hex->CapiError."""
    # 1. Malformed VG / ACK hex must raise CapiError (not ValueError)
    with pytest.raises(CapiError):
        decode_vg_frame("ZZZZ000000000002")
    with pytest.raises(CapiError):
        decode_vg_frame("0209012634020002GGGG")

    # 2. HTTP 401 must NOT retry 3 times and must increment consecutive_failures by exactly 1
    attempts = 0

    async def handle_401(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal attempts
        attempts += 1
        await reader.read(4096)
        writer.write(b"HTTP/1.0 401 Unauthorized\r\n\r\n{}")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle_401, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="pw",
        min_request_interval=0.0,
    )
    try:
        with pytest.raises(CapiError):
            await client.read_parameters([get_param("hk1_raumsoll_normal")])
        assert attempts == 1
        assert client.consecutive_failures == 1
    finally:
        server.close()
        await server.wait_closed()

    # 3. Spoofed "HTTP/1.0 500 200 OK" status line must be rejected (and retries count once overall)
    attempts_500 = 0

    async def handle_500_200(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal attempts_500
        attempts_500 += 1
        await reader.read(4096)
        writer.write(b"HTTP/1.0 500 200 OK\r\n\r\n{}")
        await writer.drain()
        writer.close()

    # Speed up retry sleep in unit test
    async def no_sleep(_secs: float):
        return None

    monkeypatch.setattr("pwa_heizung.capi.asyncio.sleep", no_sleep)
    server2 = await asyncio.start_server(handle_500_200, "127.0.0.1", 0)
    port2 = server2.sockets[0].getsockname()[1]
    client2 = CanApiClient(
        host="127.0.0.1",
        port=port2,
        username="admin",
        password="pw",
        min_request_interval=0.0,
    )
    try:
        with pytest.raises(CapiError):
            await client2.read_parameters([get_param("hk1_raumsoll_normal")])
        assert attempts_500 == 3
        assert client2.consecutive_failures == 1
    finally:
        server2.close()
        await server2.wait_closed()

    # 4. Non-hex ACK response raises CapiError instead of ValueError
    async def handle_bad_ack(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await reader.read(4096)
        resp_bytes = json.dumps({"ID": "1", "SRC": "SYS", "CAPI": {"NN": 1, "N01": {"VG": "ZZ020000"}}}).encode("ascii")
        writer.write(b"HTTP/1.0 200 OK\r\n\r\n" + resp_bytes)
        await writer.drain()
        writer.close()

    server3 = await asyncio.start_server(handle_bad_ack, "127.0.0.1", 0)
    port3 = server3.sockets[0].getsockname()[1]
    client3 = CanApiClient(
        host="127.0.0.1",
        port=port3,
        username="admin",
        password="pw",
        min_request_interval=0.0,
    )
    try:
        with pytest.raises(CapiError):
            await client3.write_parameter(get_param("hk1_raumsoll_normal"), 21.5)
    finally:
        server3.close()
        await server3.wait_closed()


async def test_maj19_http_connection_close_content_length_braces_and_timeout():
    """MAJ-19 regressions: Connection: close, Content-Length framing, JSON string braces, default post_data_timeout."""
    seen_requests: list[bytes] = []
    mode = "content_length"

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        req = await reader.read(4096)
        seen_requests.append(req)
        if mode == "content_length":
            body = json.dumps(
                {"ID": "1", "SRC": "SYS", "CAPI": {"NN": 1, "N01": {"VG": "02010026b102000200dc"}}}
            ).encode("ascii")
            writer.write(
                f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
            await writer.drain()
            # Intentionally keep socket open briefly to verify Content-Length returns immediately
            await asyncio.sleep(0.5)
            writer.close()
        elif mode == "split_braces":
            # First chunk has equal '{'/'}' counts and ends with '}}' due to braces inside strings
            part1 = b'HTTP/1.0 200 OK\r\n\r\n{"A":"}","CAPI":{"NN":1,"X":{"Y":"a}}'
            part2 = b'"},"N01":{"VG":"02010026b102000200dc"}}}'
            writer.write(part1)
            await writer.drain()
            await asyncio.sleep(0.02)
            writer.write(part2)
            await writer.drain()
            writer.close()
        else:
            # Slow body chunk after headers (100ms > old 50ms post_data_timeout)
            writer.write(b"HTTP/1.0 200 OK\r\n\r\n{")
            await writer.drain()
            await asyncio.sleep(0.10)
            writer.write(
                b'"ID":"1","SRC":"SYS","CAPI":{"NN":1,"N01":{"VG":"02010026b102000200dc"}}}'
            )
            await writer.drain()
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = CanApiClient(
        host="127.0.0.1",
        port=port,
        username="admin",
        password="pw",
        min_request_interval=0.0,
    )
    assert client.post_data_timeout >= 0.2
    try:
        # 1. Connection: close header + Content-Length returns without hitting 2s post_data_timeout
        client.post_data_timeout = 2.0
        p = get_param("sg_aussentemperatur")
        res = await asyncio.wait_for(client.read_parameters([p]), timeout=0.35)
        assert res["sg_aussentemperatur"].decoded == 22.0
        assert b"Connection: close\r\n" in seen_requests[-1]
        assert b"Connection: keep-alive" not in seen_requests[-1]

        # 2. Unframed JSON containing '}' in string + split right at '}}' parses completely
        mode = "split_braces"
        client.post_data_timeout = 0.25
        res2 = await client.read_parameters([p])
        assert res2["sg_aussentemperatur"].decoded == 22.0

        # 3. Default post_data_timeout tolerates 100ms Sevenstax mid-body pause
        mode = "slow_body"
        client_default = CanApiClient(
            host="127.0.0.1",
            port=port,
            username="admin",
            password="pw",
            min_request_interval=0.0,
        )
        res3 = await client_default.read_parameters([p])
        assert res3["sg_aussentemperatur"].decoded == 22.0
    finally:
        server.close()
        await server.wait_closed()


def test_decode_sg_aussentemperatur_signed_int16_edge_values():
    """Regression: 0xFFFF on signed int16 (sg_aussentemperatur) is -0.1 °C, not missing sentinel."""
    p = get_param("sg_aussentemperatur")
    assert p.vs == 2
    assert p.signed is True
    assert p.scale == 0.1
    prefix = f"02{p.mi_hex}{p.mx_hex}{p.ox_hex}{p.os_hex}0002"

    cases = [
        ("0001", 1, 0.1),
        ("0000", 0, 0.0),
        ("ffff", -1, -0.1),
        ("fff7", -9, -0.9),
        ("8000", -32768, None),
        ("7fff", 32767, None),
    ]
    for va_hex, expected_raw_int, expected_decoded in cases:
        frame = decode_vg_frame(prefix + va_hex, signed=p.signed, scale=p.scale)
        assert frame.cm == CMD_RESPONSE
        assert frame.raw_hex == va_hex
        assert frame.raw_int == expected_raw_int
        assert frame.decoded == expected_decoded


def test_decode_sentinels_signed_vs_unsigned_2b_and_4b():
    """Verify sentinel filtering respects signed vs unsigned for 2-byte and 4-byte frames."""
    # Unsigned uint16: 0xFFFF is missing sentinel, 0x8000 (32768) and 0x7FFF (32767) are valid counts
    assert decode_vg_frame("0209012920000002ffff", signed=False, scale=1.0).decoded is None
    assert decode_vg_frame("02090129200000028000", signed=False, scale=1.0).decoded == 32768.0
    assert decode_vg_frame("02090129200000027fff", signed=False, scale=1.0).decoded == 32767.0

    # Signed int32: 0xFFFFFFFF is -1 (valid), 0x80000000 / 0x7FFFFFFF are sentinels
    assert decode_vg_frame("02010026b1020004ffffffff", signed=True, scale=0.1).decoded == -0.1
    assert decode_vg_frame("02010026b102000480000000", signed=True, scale=0.1).decoded is None
    assert decode_vg_frame("02010026b10200047fffffff", signed=True, scale=0.1).decoded is None

    # Unsigned uint32: 0xFFFFFFFF is missing sentinel, 0x80000000 / 0x7FFFFFFF are valid values
    assert decode_vg_frame("0209012628020004ffffffff", signed=False, scale=0.01).decoded is None
    assert decode_vg_frame("020901262802000400000000", signed=False, scale=0.01).decoded == 0.0
    assert decode_vg_frame("020901262802000480000000", signed=False, scale=1.0).decoded == 2147483648.0



