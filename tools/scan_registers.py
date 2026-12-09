#!/usr/bin/env python3
"""READ-ONLY register scan for a Growatt SPH inverter. Never writes anything.

Run this first, before letting the app write. Straight on the USB-RS485 adapter (stop the
app first: only one program may have the serial port open):

    python tools/scan_registers.py --serial /dev/ttyUSB0
    python tools/scan_registers.py --serial /dev/ttyUSB0 --json scan.json

or through mbusd (Modbus-TCP):

    python tools/scan_registers.py --host 127.0.0.1 --port 5020

`--soak MIN` polls continuously and counts errors, to judge the bus/cabling.

Needs only pymodbus with pyserial (pip install "pymodbus[serial]>=3.10").
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from pymodbus.client import ModbusSerialClient, ModbusTcpClient

HOLDING_RANGES = [(1000, 1125)]
INPUT_RANGES = [(0, 125), (1000, 1125)]
CHUNK = 60

KEY_HOLDING = {
    1044: "Priority mode (0 Load First, 1 Battery First, 2 Grid First)",
    1070: "Discharge power rate %",
    1071: "Discharge stop SOC %",
    1080: "Grid First slot 1 start", 1081: "Grid First slot 1 slut", 1082: "Grid First slot 1 enable",
    1090: "AC charge power rate %",
    1091: "AC charge stop SOC %",
    1092: "AC charge enable  <- appen skriver denne",
    1100: "Battery First slot 1 start", 1101: "Battery First slot 1 slut",
    1102: "Battery First slot 1 enable  <- appen skriver denne",
}
TIME_REGS = {1080, 1081, 1100, 1101, 1103, 1104, 1106, 1107, 1083, 1084, 1086, 1087}
KEY_INPUT = {
    0: "Inverter status",
    1: "PV effekt (hi, x0.1 W)", 2: "PV effekt (lo)",
    1009: "Batteri afladning (hi, x0.1 W)", 1010: "Batteri afladning (lo)",
    1011: "Batteri opladning (hi, x0.1 W)", 1012: "Batteri opladning (lo)",
    1013: "Batterispænding (x0.1 V)",
    1014: "SOC %",
    1021: "Net-import total (hi, x0.1 W)", 1022: "Net-import total (lo)",
    1029: "Net-eksport total (hi, x0.1 W)", 1030: "Net-eksport total (lo)",
    1037: "Husforbrug total (hi, x0.1 W)", 1038: "Husforbrug total (lo)",
}


def tstr(word: int) -> str:
    return f"{word >> 8:02d}:{word & 0xFF:02d}"


def read_block(client, fn, start: int, end: int, unit: int) -> dict[int, int | None]:
    out: dict[int, int | None] = {}
    for a in range(start, end, CHUNK):
        n = min(CHUNK, end - a)
        rr = fn(a, count=n, device_id=unit)
        if rr.isError():
            out.update({r: None for r in range(a, a + n)})
        else:
            out.update({a + i: v for i, v in enumerate(rr.registers)})
    return out


def scan(client, unit: int) -> tuple[dict, dict]:
    holding: dict[int, int | None] = {}
    inputs: dict[int, int | None] = {}
    for s, e in HOLDING_RANGES:
        holding.update(read_block(client, client.read_holding_registers, s, e, unit))
    for s, e in INPUT_RANGES:
        inputs.update(read_block(client, client.read_input_registers, s, e, unit))
    return holding, inputs


def report(holding: dict, inputs: dict) -> int:
    print("\n== Holding-registre til styring ==")
    for reg, name in KEY_HOLDING.items():
        v = holding.get(reg)
        extra = f"  ({tstr(v)})" if v is not None and reg in TIME_REGS else ""
        print(f"  {reg:5d} = {v!s:>6}{extra}   {name}")

    print("\n== Input-registre til live-status ==")
    for reg, name in KEY_INPUT.items():
        print(f"  {reg:5d} = {inputs.get(reg)!s:>6}   {name}")

    def u32(hi: int) -> str:
        a, b = inputs.get(hi), inputs.get(hi + 1)
        return "?" if a is None or b is None else f"{((a << 16) | b) / 10:.0f} W"

    print(f"\n  Afkodet: PV {u32(1)}, husforbrug {u32(1037)}, import {u32(1021)}, "
          f"eksport {u32(1029)}, batteri ud {u32(1009)} / ind {u32(1011)}, SOC {inputs.get(1014)} %")

    problems = 0
    print("\n== Tjek ==")
    for reg in (1044, 1092, 1100, 1101, 1102):
        if holding.get(reg) is None:
            print(f"  FEJL: holding {reg} kunne ikke læses")
            problems += 1
    start, end, en = holding.get(1100), holding.get(1101), holding.get(1102)
    if None not in (start, end):
        if start == 0 and ((end >> 8) * 60 + (end & 0xFF)) >= 23 * 60 + 59:
            print("  OK: Battery First slot 1 dækker hele døgnet (00:00–23:59)")
        else:
            print(f"  ADVARSEL: Battery First slot 1 er {tstr(start)}–{tstr(end)}. Hold/Lad virker kun "
                  "inden for vinduet. Brug knappen i appen eller sæt det på inverterens display.")
            problems += 1
    if holding.get(1082) == 1:
        print(f"  ADVARSEL: Grid First slot 1 er aktiv ({tstr(holding[1080])}–{tstr(holding[1081])}). "
              "Overlap med Battery First giver Modbus exception 4.")
        problems += 1
    if en is not None and en not in (0, 1):
        print(f"  ADVARSEL: 1102 = {en}, forventede 0 eller 1")
        problems += 1
    soc = inputs.get(1014)
    if soc is None or not 0 <= soc <= 100:
        print(f"  ADVARSEL: SOC (input 1014) = {soc} ser forkert ud – automatik vil ikke netlade")
        problems += 1
    print(f"\n  {problems} problem(er) fundet." if problems else "\n  Alt ser fornuftigt ud.")
    return problems


def soak(client, unit: int, minutes: float) -> int:
    """Poll continuously for `minutes`, counting errors."""
    end = time.monotonic() + minutes * 60
    ok = errors = 0
    print(f"Soak-test i {minutes} min: læser input 1009–1038 og holding 1092/1102 hele tiden …")
    while time.monotonic() < end:
        for fn, a, n in ((client.read_input_registers, 1009, 30),
                         (client.read_holding_registers, 1092, 1),
                         (client.read_holding_registers, 1100, 3)):
            try:
                rr = fn(a, count=n, device_id=unit)
                if rr.isError():
                    errors += 1
                else:
                    ok += 1
            except Exception:
                errors += 1
                client.close()
                client.connect()
        time.sleep(0.5)
        print(f"\r  ok {ok}  fejl {errors}", end="", flush=True)
    print(f"\n\nResultat: {ok} ok, {errors} fejl. "
          + ("Bussen er stabil." if errors == 0 else
             "Der er fejl – tjek kabling, A/B-ledere og baudrate (se README)."))
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", metavar="DEVICE", help="USB-RS485-adapter, fx /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=9600, help="baudrate for --serial (default 9600)")
    ap.add_argument("--host", default="127.0.0.1", help="Modbus-TCP (mbusd), hvis ikke --serial")
    ap.add_argument("--port", type=int, default=5020)
    ap.add_argument("--unit", type=int, default=1, help="Modbus slave-id (default 1)")
    ap.add_argument("--json", help="gem det fulde dump som JSON i denne fil")
    ap.add_argument("--soak", type=float, metavar="MIN", help="læs uafbrudt i MIN minutter og tæl fejl")
    args = ap.parse_args()

    if args.serial:
        client = ModbusSerialClient(args.serial, baudrate=args.baud, bytesize=8, parity="N",
                                    stopbits=1, timeout=1)
        where = f"{args.serial} ({args.baud} baud). Bruger appen eller et andet program porten?"
    else:
        client = ModbusTcpClient(args.host, port=args.port, timeout=3)
        where = f"{args.host}:{args.port}. Kører mbusd?"
    if not client.connect():
        print(f"Kan ikke forbinde til {where}", file=sys.stderr)
        return 2
    try:
        if args.soak:
            return 1 if soak(client, args.unit, args.soak) else 0
        holding, inputs = scan(client, args.unit)
        problems = report(holding, inputs)
        if args.json:
            with open(args.json, "w") as f:
                json.dump({"holding": holding, "input": inputs}, f, indent=1)
            print(f"  Fuldt dump gemt i {args.json}")
        return 1 if problems else 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
