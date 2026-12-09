"""Growatt SPH register map and the three-state control model.

Control uses exactly two holding registers, in the write order proven on an
SPH 10000TL3 BH-UP (github.com/crishoj/growatt-peak-shaver):

    state    1102 (battery-first slot 1 enable)   1092 (AC charge enable)
    NORMAL   0                                     0     battery may discharge
    HOLD     1                                     0     discharge blocked
    CHARGE   1                                     1     charge battery from grid

Register 1044 (priority mode) is deliberately never written: on SPH firmware a
write to it also flips the matching slot's enable bit.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum
from typing import Callable
from zoneinfo import ZoneInfo

from .modbus import ModbusError, Transport
from .store import Store

# --- holding registers -------------------------------------------------------
REG_PRIORITY = 1044          # 0 load first, 1 battery first, 2 grid first  (read only)
REG_DISCHARGE_RATE = 1070    # read only
REG_DISCHARGE_STOP_SOC = 1071
REG_GRID_FIRST_1 = 1080      # 1080 start, 1081 end, 1082 enable  (read only)
REG_AC_CHARGE_RATE = 1090    # read only
REG_AC_CHARGE_STOP_SOC = 1091
REG_AC_CHARGE = 1092         # written
REG_BF1_START = 1100
REG_BF1_END = 1101
REG_BF1_ENABLE = 1102        # written

PRIORITY_NAMES = {0: "Load First", 1: "Battery First", 2: "Grid First"}


class State(str, Enum):
    NORMAL = "NORMAL"
    HOLD = "HOLD"
    CHARGE = "CHARGE"


# target values as (1102, 1092)
TARGETS: dict[State, tuple[int, int]] = {
    State.NORMAL: (0, 0),
    State.HOLD: (1, 0),
    State.CHARGE: (1, 1),
}

STATE_LABELS = {State.NORMAL: "Normal", State.HOLD: "Hold", State.CHARGE: "Lad fra net"}


def encode_time(hour: int, minute: int) -> int:
    """Growatt time slot word: high byte = hour, low byte = minute."""
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"ugyldigt tidspunkt {hour}:{minute}")
    return hour * 256 + minute


def decode_time(word: int) -> tuple[int, int]:
    return word >> 8, word & 0xFF


def fmt_time(word: int) -> str:
    h, m = decode_time(word)
    return f"{h:02d}:{m:02d}"


FULL_DAY = (encode_time(0, 0), encode_time(23, 59))


def state_from_regs(enable: int, ac_charge: int) -> State | None:
    for state, target in TARGETS.items():
        if target == (enable, ac_charge):
            return state
    return None  # AC charge on with the window off: not one of ours


def plan_writes(enable: int, ac_charge: int, target: State) -> list[tuple[int, int]]:
    """Ordered (register, value) writes to go from the current registers to `target`.

    AC charge is always switched off before the window is touched, and the window is
    always enabled before AC charge is switched on. Registers already right are skipped.
    """
    want_enable, want_ac = TARGETS[target]
    writes: list[tuple[int, int]] = []
    if want_ac == 0:
        if ac_charge != 0:
            writes.append((REG_AC_CHARGE, 0))
        if enable != want_enable:
            writes.append((REG_BF1_ENABLE, want_enable))
    else:
        if enable != 1:
            writes.append((REG_BF1_ENABLE, 1))
        if ac_charge != 1:
            writes.append((REG_AC_CHARGE, 1))
    return writes


def is_safety_write(register: int, value: int) -> bool:
    """Switching grid charging off is never blocked by the write budget."""
    return register == REG_AC_CHARGE and value == 0


def _u32(hi: int, lo: int) -> int:
    return (hi << 16) | lo


def decode_live(at: Callable[[int], int]) -> dict:
    """The live figures from input registers 0-2 and 1009-1038; `at(reg)` gives one register.
    Shared by the controller's own read and the fast poller in telemetry.py."""
    def watts(reg: int) -> float:
        return round(_u32(at(reg), at(reg + 1)) / 10.0)

    soc = at(1014)
    return {
        "soc": soc if 0 <= soc <= 100 else None,
        "pv_w": watts(1),
        "battery_discharge_w": watts(1009),
        "battery_charge_w": watts(1011),
        "battery_v": at(1013) / 10.0,
        "grid_import_w": watts(1021),
        "grid_export_w": watts(1029),
        "load_w": watts(1037),
        "inverter_status": at(0),
    }


@dataclass
class InverterState:
    state: State | None
    enable: int
    ac_charge: int
    priority: int
    window_start: int
    window_end: int
    warnings: list[str] = field(default_factory=list)

    @property
    def window_covers_full_day(self) -> bool:
        sh, sm = decode_time(self.window_start)
        eh, em = decode_time(self.window_end)
        return sh * 60 + sm == 0 and eh * 60 + em >= 23 * 60 + 59

    def as_dict(self) -> dict:
        return {
            "state": self.state.value if self.state else None,
            "registers": {
                str(REG_BF1_ENABLE): self.enable,
                str(REG_AC_CHARGE): self.ac_charge,
                str(REG_PRIORITY): self.priority,
            },
            "priority": PRIORITY_NAMES.get(self.priority, f"ukendt ({self.priority})"),
            "window": f"{fmt_time(self.window_start)}–{fmt_time(self.window_end)}",
            "window_full_day": self.window_covers_full_day,
            "warnings": self.warnings,
        }


@dataclass
class SetResult:
    ok: bool
    message: str
    writes: list[tuple[int, int]] = field(default_factory=list)


class Inverter:
    def __init__(self, transport: Transport, store: Store, tz: ZoneInfo,
                 budget_limit: Callable[[], int], dry_run: bool = True,
                 settle_seconds: float = 2.0):
        self.t = transport
        self.store = store
        self.tz = tz
        self.budget_limit = budget_limit
        self.dry_run = dry_run
        self.settle = settle_seconds
        self._shadow: dict[int, int] = {}  # dry-run: what we "wrote"
        self._lock = asyncio.Lock()

    # --- reading -------------------------------------------------------------
    async def _holding(self, address: int, count: int = 1) -> list[int]:
        values = await self.t.read_holding(address, count)
        return [self._shadow.get(address + i, v) for i, v in enumerate(values)]

    async def read_state(self) -> InverterState:
        priority = (await self._holding(REG_PRIORITY))[0]
        ac_charge = (await self._holding(REG_AC_CHARGE))[0]
        start, end, enable = await self._holding(REG_BF1_START, 3)
        gf_start, gf_end, gf_enable = await self._holding(REG_GRID_FIRST_1, 3)
        st = InverterState(state_from_regs(enable, ac_charge), enable, ac_charge,
                           priority, start, end)
        if st.state is None:
            st.warnings.append(
                f"Uventet registerkombination: 1102={enable}, 1092={ac_charge}. "
                "Næste skift retter det.")
        if not st.window_covers_full_day:
            st.warnings.append(
                f"Battery-First slot 1 dækker kun {fmt_time(start)}–{fmt_time(end)}. "
                "Hold og Lad virker kun inden for det vindue.")
        if gf_enable == 1:
            st.warnings.append(
                f"Grid-First slot 1 er aktiv ({fmt_time(gf_start)}–{fmt_time(gf_end)}). "
                "Overlappende vinduer får inverteren til at afvise skrivninger.")
        return st

    async def read_live(self) -> dict:
        r0 = await self.t.read_input(0, 3)
        r1 = await self.t.read_input(1009, 30)  # 1009..1038
        return decode_live(lambda reg: r0[reg] if reg < 3 else r1[reg - 1009])

    # --- budget --------------------------------------------------------------
    def budget_used(self, now: datetime | None = None) -> int:
        now = (now or datetime.now(self.tz)).astimezone(self.tz)
        midnight = datetime.combine(now.date(), time(0), tzinfo=self.tz)
        return self.store.writes_since(midnight)

    def budget_left(self) -> int:
        return max(0, self.budget_limit() - self.budget_used())

    # --- writing -------------------------------------------------------------
    async def _write(self, register: int, value: int, reason: str) -> SetResult:
        if not is_safety_write(register, value) and self.budget_left() <= 0:
            msg = (f"Skrivning {register}={value} blokeret: dagens write-budget "
                   f"({self.budget_limit()}) er brugt. Nulstilles ved midnat.")
            self.store.log("blocked", msg, register, value, False)
            return SetResult(False, msg)

        if self.dry_run:
            self._shadow[register] = value
            self.store.log("dry-write", f"[DRY RUN] {register}={value} – {reason}",
                           register, value, True)
            return SetResult(True, "ok")

        try:
            await self.t.write_register(register, value)
            await asyncio.sleep(self.settle)
            readback = (await self.t.read_holding(register))[0]
        except ModbusError as exc:
            msg = f"Skrivning {register}={value} fejlede: {exc}"
            self.store.log("error", msg, register, value, False)
            return SetResult(False, msg)

        if readback != value:
            msg = (f"{register}={value} skrevet, men værdien rullede tilbage til {readback} "
                   "(muligt cloud-override – er AI Schedule slået fra i ShinePhone?)")
            self.store.log("write", msg, register, value, False)
            return SetResult(False, msg)
        self.store.log("write", f"{register}={value} – {reason}", register, value, True)
        return SetResult(True, "ok")

    async def set_state(self, target: State, reason: str) -> SetResult:
        async with self._lock:
            current = await self.read_state()
            writes = plan_writes(current.enable, current.ac_charge, target)
            if not writes:
                return SetResult(True, "allerede i den tilstand")
            done: list[tuple[int, int]] = []
            for i, (register, value) in enumerate(writes):
                if i and not self.dry_run:
                    await asyncio.sleep(self.settle)
                res = await self._write(register, value, f"{STATE_LABELS[target]}: {reason}")
                if not res.ok:
                    return SetResult(False, res.message, done)
                done.append((register, value))
            return SetResult(True, f"skiftet til {STATE_LABELS[target]}", done)

    async def set_full_day_window(self) -> SetResult:
        """One-time setup: battery-first slot 1 = 00:00–23:59, keeping its enable bit."""
        async with self._lock:
            enable = (await self._holding(REG_BF1_ENABLE))[0]
            values = [FULL_DAY[0], FULL_DAY[1], enable]
            if self.budget_left() < 3:
                return SetResult(False, "Ikke nok write-budget tilbage i dag (kræver 3).")
            if self.dry_run:
                for i, v in enumerate(values):
                    self._shadow[REG_BF1_START + i] = v
                    self.store.log("dry-write", f"[DRY RUN] {REG_BF1_START + i}={v} – vindue "
                                   "00:00–23:59", REG_BF1_START + i, v, True)
                return SetResult(True, "[DRY RUN] vindue sat til 00:00–23:59")
            try:
                await self.t.write_registers(REG_BF1_START, values)
                await asyncio.sleep(self.settle)
                readback = await self.t.read_holding(REG_BF1_START, 3)
            except ModbusError as exc:
                msg = f"Kunne ikke skrive tidsvindue: {exc}"
                self.store.log("error", msg, REG_BF1_START, None, False)
                return SetResult(False, msg)
            ok = readback == values
            for i, v in enumerate(values):
                self.store.log("write", f"{REG_BF1_START + i}={v} – vindue 00:00–23:59",
                               REG_BF1_START + i, v, ok)
            if not ok:
                return SetResult(False, (
                    f"Inverteren holdt ikke vinduet (læste {fmt_time(readback[0])}–"
                    f"{fmt_time(readback[1])}). Sæt det manuelt på inverterens display – se README."))
            return SetResult(True, "Battery-First slot 1 sat til 00:00–23:59")
