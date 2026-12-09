"""Modbus transports: USB-RS485 (RTU, the default), Modbus-TCP (e.g. via mbusd) and an
in-memory simulator.

Everything above this module talks to the small `Transport` interface, so the
control logic and the tests never need hardware.
"""
from __future__ import annotations

import asyncio
from typing import Protocol, Sequence

from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient


class ModbusError(RuntimeError):
    pass


class Transport(Protocol):
    async def read_holding(self, address: int, count: int = 1) -> list[int]: ...
    async def read_input(self, address: int, count: int = 1) -> list[int]: ...
    async def write_register(self, address: int, value: int) -> None: ...
    async def write_registers(self, address: int, values: Sequence[int]) -> None: ...
    async def close(self) -> None: ...


class _PymodbusTransport:
    """One connection, one request at a time (asyncio lock), reconnect on demand.

    The lock matters most on the serial line: RTU is single-master, and the telemetry
    poller and the controller share this one transport.
    """

    def __init__(self, client, device_id: int, where: str):
        self._client = client
        self.device_id = device_id
        self.where = where
        self._lock = asyncio.Lock()

    async def _ensure(self) -> None:
        if not self._client.connected:
            await self._client.connect()
            if not self._client.connected:
                raise ModbusError(f"Kan ikke forbinde til {self.where}")

    async def _call(self, what: str, fn, *args, **kwargs):
        async with self._lock:
            try:
                await self._ensure()
                rr = await fn(*args, device_id=self.device_id, **kwargs)
            except ModbusError:
                raise
            except Exception as exc:  # pymodbus raises a variety of exceptions
                self._client.close()
                raise ModbusError(f"{what}: {exc}") from exc
            if rr.isError():
                raise ModbusError(f"{what}: {rr}")
            return rr

    async def read_holding(self, address: int, count: int = 1) -> list[int]:
        rr = await self._call(f"læs holding {address}", self._client.read_holding_registers,
                              address, count=count)
        return list(rr.registers)

    async def read_input(self, address: int, count: int = 1) -> list[int]:
        rr = await self._call(f"læs input {address}", self._client.read_input_registers,
                              address, count=count)
        return list(rr.registers)

    async def write_register(self, address: int, value: int) -> None:
        await self._call(f"skriv {address}={value}", self._client.write_register, address, value)

    async def write_registers(self, address: int, values: Sequence[int]) -> None:
        await self._call(f"skriv {address}={list(values)}", self._client.write_registers,
                         address, list(values))

    async def close(self) -> None:
        self._client.close()


class ModbusSerialTransport(_PymodbusTransport):
    """USB-RS485 adapter straight on the inverter's RS485 port (Modbus RTU)."""

    def __init__(self, device: str, baudrate: int = 9600, device_id: int = 1,
                 timeout: float = 1.0):
        client = AsyncModbusSerialClient(device, baudrate=baudrate, bytesize=8, parity="N",
                                         stopbits=1, timeout=timeout, retries=2)
        super().__init__(client, device_id, f"seriel port {device} ({baudrate} baud)")


class ModbusTcpTransport(_PymodbusTransport):
    """Modbus-TCP, e.g. through mbusd when another program must share the bus."""

    def __init__(self, host: str, port: int, device_id: int = 1, timeout: float = 3.0):
        self.host, self.port = host, port
        client = AsyncModbusTcpClient(host, port=port, timeout=timeout, retries=2)
        super().__init__(client, device_id, f"Modbus-TCP {host}:{port}")


class SimTransport:
    """A crude SPH simulator: enough registers to drive the UI and the tests.

    Battery SOC rises while grid charging is on and falls in NORMAL, so the
    SOC guards can be watched working without hardware.
    """

    def __init__(self) -> None:
        self.holding: dict[int, int] = {
            1044: 0,  # priority: load first
            1070: 100, 1071: 10,
            1090: 100, 1091: 100,
            1092: 0,  # AC charge off
            1100: 0, 1101: 23 * 256 + 59, 1102: 0,  # battery-first slot 1 00:00-23:59, off
        }
        self.soc = 55.0
        self.writes: list[tuple[int, int]] = []
        # Registers listed here snap back to this value after a write (simulates cloud override).
        self.revert: dict[int, int] = {}

    def _step(self) -> None:
        charging = self.holding.get(1102) == 1 and self.holding.get(1092) == 1
        holding = self.holding.get(1102) == 1
        if charging:
            self.soc = min(100.0, self.soc + 0.5)
        elif not holding:
            self.soc = max(5.0, self.soc - 0.1)

    async def read_holding(self, address: int, count: int = 1) -> list[int]:
        return [self.holding.get(a, 0) for a in range(address, address + count)]

    async def read_input(self, address: int, count: int = 1) -> list[int]:
        self._step()
        charging = self.holding.get(1102) == 1 and self.holding.get(1092) == 1
        holding = self.holding.get(1102) == 1
        load_w, pv_w = 650, 1200
        batt_dis = 0 if (charging or holding) else max(0, load_w - pv_w)
        batt_chg = 3000 if charging else (max(0, pv_w - load_w) if self.soc < 100 else 0)
        grid_in = max(0, load_w + batt_chg - pv_w - batt_dis)
        grid_out = max(0, pv_w + batt_dis - load_w - batt_chg)
        values = {
            0: 1,
            1: 0, 2: pv_w * 10,
            5: 0, 6: pv_w * 4,          # PV1 40 %
            9: 0, 10: pv_w * 6,         # PV2 60 %
            35: 0, 36: (pv_w + batt_dis) * 10,
            37: 5000, 38: 2300,         # 50.00 Hz, 230.0 V
            1009: 0, 1010: batt_dis * 10,
            1011: 0, 1012: batt_chg * 10,
            1013: 2016,
            1014: int(self.soc),
            1021: 0, 1022: grid_in * 10,
            1029: 0, 1030: grid_out * 10,
            1037: 0, 1038: load_w * 10,
        }
        return [values.get(a, 0) for a in range(address, address + count)]

    async def write_register(self, address: int, value: int) -> None:
        self.writes.append((address, value))
        self.holding[address] = self.revert.get(address, value)

    async def write_registers(self, address: int, values: Sequence[int]) -> None:
        for i, v in enumerate(values):
            await self.write_register(address + i, v)

    async def close(self) -> None:
        pass
