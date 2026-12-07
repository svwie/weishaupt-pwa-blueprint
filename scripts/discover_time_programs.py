#!/usr/bin/env python3
"""Read-only, bus-friendly CAPI discovery for Weishaupt time programs (Zeitprogramme).

Design: design/ZEITPROGRAMM-DISCOVERY-PLAN.md

WARNING: Every CM=0x05 answer for an object no module answers may permanently occupy
one of ~10 Systemgeraet slots until power-cycle (kraiz/hassio-weishaupt#15).
Never sweep unknown OX ranges. Only probe a short allowlist.

Safety guarantees:
  * Only GET frames (CM=0x01) can be built; every frame is asserted before sending.
  * MI restricted to 0x02 (HK1) and 0x03 (WW), MX fixed to 0x00 unless overridden.
  * Health-check read of a known address every N requests; abort on first failure.
  * Rate limit (default 0.2 request/s), small batches (default 3), request budget,
    and abort after N consecutive transport errors.

Modes:
  scan    python scripts/discover_time_programs.py scan --mi 0x02 --ox 0x2500-0x25FF --os 0x02 --out a.jsonl
  diff    python scripts/discover_time_programs.py diff a.jsonl b.jsonl
  decode  python scripts/discover_time_programs.py decode a.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pwa_heizung.capi import CanApiClient  # noqa: E402

CMD_GET = 0x01
ALLOWED_MI = {0x02, 0x03}
CM_NAMES = {0x02: "RESPONSE", 0x05: "ERROR"}


def parse_range(text: str) -> list[int]:
    """'0x2500-0x2510' or '0x02,0x03' or '2' -> list of ints."""
    out: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = (int(p, 0) for p in part.split("-", 1))
            out.extend(range(lo, hi + 1))
        elif part:
            out.append(int(part, 0))
    return out


def build_get_vg(mi: int, mx: int, ox: int, os_: int, vs: int) -> str:
    if mi not in ALLOWED_MI:
        raise ValueError(f"MI 0x{mi:02x} not allowed for discovery")
    vg = f"{CMD_GET:02x}{mi:02x}{mx:02x}{ox:04x}{os_:02x}{vs:04x}" + "00" * vs
    assert_read_only(vg)
    return vg


def assert_read_only(vg: str) -> None:
    if not vg.lower().startswith("01"):
        raise RuntimeError(f"Refusing to send non-GET frame: {vg}")


def parse_resp(vg: str) -> dict:
    vg = (vg or "").strip().lower()
    if len(vg) < 14:
        return {"cm": None, "raw": vg}
    vs = int(vg[12:16], 16) if len(vg) >= 16 else 0
    return {"cm": int(vg[0:2], 16), "vs": vs, "va": vg[16 : 16 + vs * 2], "raw": vg}


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


async def scan(args: argparse.Namespace) -> int:
    env = load_env()
    client = CanApiClient(
        host=args.host or env.get("BOILER_HOST", "192.168.51.2"),
        port=int(env.get("BOILER_PORT", "80")),
        username=env.get("BOILER_USER", "admin"),
        password=env.get("BOILER_PASSWORD", ""),
        min_request_interval=1.0 / args.rate,
    )
    targets = [
        (mi, args.mx, ox, os_, vs)
        for mi in parse_range(args.mi)
        for ox in parse_range(args.ox)
        for os_ in parse_range(args.os)
        for vs in parse_range(args.vs)
    ]
    n_req = -(-len(targets) // args.batch)
    if n_req > args.budget:
        print(f"Refusing: {n_req} requests exceed budget {args.budget}", file=sys.stderr)
        return 2
    print(f"{len(targets)} addresses, {n_req} requests, ~{n_req / args.rate:.0f}s", file=sys.stderr)

    out = open(args.out, "w") if args.out else sys.stdout
    errors_in_row = hits = err05 = 0
    try:
        for i in range(0, len(targets), args.batch):
            batch = targets[i : i + args.batch]
            vgs = [build_get_vg(*t) for t in batch]
            for vg in vgs:
                assert_read_only(vg)
            try:
                async with client._bus_lock:
                    resp = await client._send_raw_capi_unlocked(vgs)
                errors_in_row = 0
            except Exception as exc:  # transport failure
                errors_in_row += 1
                print(f"transport error ({errors_in_row}): {exc}", file=sys.stderr)
                if errors_in_row >= args.max_errors:
                    print("Aborting: too many consecutive errors", file=sys.stderr)
                    return 3
                await asyncio.sleep(5)
                continue
            for (mi, mx, ox, os_, vs), req, rvg in zip(batch, vgs, resp):
                r = parse_resp(rvg)
                rec = {"ts": round(time.time(), 1), "mi": mi, "mx": mx, "ox": f"0x{ox:04x}",
                       "os": os_, "vs_req": vs, "req": req, **r}
                if r["cm"] == 0x02:
                    hits += 1
                elif r["cm"] == 0x05:
                    # An unanswered object can permanently occupy one of ~10 SG slots
                    # (kraiz/hassio-weishaupt#15); stop long before that budget.
                    err05 += 1
                    if err05 >= args.max_err05:
                        print(f"Aborting: {err05} CM=0x05 answers (slot budget)", file=sys.stderr)
                        return 5
                if r["cm"] == 0x02 or args.all:
                    out.write(json.dumps(rec) + "\n")
                    out.flush()
            if (i // args.batch + 1) % args.health_every == 0:
                hvg = build_get_vg(0x02, 0x00, 0x2533, 0x02, 1)
                async with client._bus_lock:
                    hr = parse_resp((await client._send_raw_capi_unlocked([hvg]))[0])
                if hr["cm"] != 0x02:
                    print(f"Aborting: health check failed ({hr['raw']})", file=sys.stderr)
                    return 4
            await asyncio.sleep(random.uniform(0, 0.2))
    finally:
        if out is not sys.stdout:
            out.close()
    print(f"done: {hits} responding addresses", file=sys.stderr)
    return 0


def load(path: str) -> dict[tuple, dict]:
    recs = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            recs[(r["mi"], r["mx"], r["ox"], r["os"], r["vs_req"])] = r
    return recs


def diff(args: argparse.Namespace) -> int:
    a, b = load(args.a), load(args.b)
    for k in sorted(set(a) | set(b)):
        va, vb = a.get(k, {}).get("va"), b.get(k, {}).get("va")
        if va != vb:
            print(f"MI=0x{k[0]:02x} OX={k[2]} OS=0x{k[3]:02x} VS={k[4]}: {va} -> {vb}")
    return 0


def interpretations(va: str) -> str:
    if not va:
        return ""
    raw = bytes.fromhex(va)
    n = int.from_bytes(raw, "big")
    parts = [f"u={n}"]
    if n < 1440 and len(raw) == 2:
        parts.append(f"min={n // 60:02d}:{n % 60:02d}")
    if len(raw) == 1:
        if n < 144:
            parts.append(f"10m={n * 10 // 60:02d}:{n * 10 % 60:02d}")
        if n < 96:
            parts.append(f"15m={n * 15 // 60:02d}:{n * 15 % 60:02d}")
    if len(raw) == 2 and raw[0] < 24 and raw[1] < 60:
        parts.append(f"hhmm={raw[0]:02d}:{raw[1]:02d}")
    return " ".join(parts)


def decode(args: argparse.Namespace) -> int:
    for k, r in sorted(load(args.file).items()):
        print(f"MI=0x{k[0]:02x} OX={k[2]} OS=0x{k[3]:02x} VS={r.get('vs')} va={r.get('va')}  {interpretations(r.get('va', ''))}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--host")
    s.add_argument("--mi", default="0x02")
    s.add_argument("--mx", type=lambda x: int(x, 0), default=0)
    s.add_argument("--ox", required=True)
    s.add_argument("--os", default="0x02")
    s.add_argument("--vs", default="1")
    s.add_argument("--rate", type=float, default=0.2, help="requests per second (max 0.5)")
    s.add_argument("--health-every", type=int, default=5, help="health-check read of HK1 0x2533 every N requests")
    s.add_argument("--batch", type=int, default=3)
    s.add_argument("--budget", type=int, default=600)
    s.add_argument("--max-errors", type=int, default=3)
    s.add_argument("--max-err05", type=int, default=2, help="abort after N CM=0x05 answers (max 3)")
    s.add_argument("--all", action="store_true", help="also log non-responding addresses")
    s.add_argument("--out")
    d = sub.add_parser("diff")
    d.add_argument("a")
    d.add_argument("b")
    de = sub.add_parser("decode")
    de.add_argument("file")
    args = p.parse_args()
    if args.cmd == "scan":
        args.rate = min(args.rate, 0.5)
        args.max_err05 = max(1, min(args.max_err05, 3))
        args.batch = max(1, min(args.batch, 6))
        return asyncio.run(scan(args))
    return diff(args) if args.cmd == "diff" else decode(args)


if __name__ == "__main__":
    raise SystemExit(main())

