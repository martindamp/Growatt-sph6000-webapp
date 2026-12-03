"""Decision engine (pure) and the controller loop that applies it.

Priority, highest first:
  1. manual override from the UI (optionally time-limited)
  2. spot-price automation (unless in suggest-only mode)
  3. fixed weekly time windows
  4. NORMAL
then the state-of-charge guards on top:
  - charge ceiling: never CHARGE at or above charge_stop_soc (applies to manual too)
  - reserve:        automation never allows discharge at or below reserve_soc
  - unknown SOC:    automation never starts grid charging
Both SOC guards latch with hysteresis so the state doesn't flap around a limit.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import ConfigStore, UserConfig, parse_hhmm
from .inverter import STATE_LABELS, Inverter, State
from .modbus import ModbusError
from .prices import PriceService
from .store import Store

log = logging.getLogger(__name__)

RETRY_BACKOFF = timedelta(minutes=10)


@dataclass(frozen=True)
class Override:
    state: State
    until: datetime | None  # None = until changed

    def active(self, now: datetime) -> bool:
        return self.until is None or now < self.until


@dataclass(frozen=True)
class Latches:
    full: bool = False      # SOC reached the charge ceiling
    reserve: bool = False   # SOC reached the reserve floor


@dataclass(frozen=True)
class Decision:
    state: State
    source: str   # manuel | spotpris | tidsvindue | standard | soc-loft | soc-reserve | soc-ukendt
    reason: str
    suggestion: tuple[State, str] | None = None


def window_state(now: datetime, cfg: UserConfig) -> tuple[State, str] | None:
    """First enabled fixed window that covers `now` (local time)."""
    minute = now.hour * 60 + now.minute
    weekday = now.weekday()
    for w in cfg.windows:
        if not w.enabled:
            continue
        start, end = parse_hhmm(w.start), parse_hhmm(w.end)
        if start < end:
            active = weekday in w.days and start <= minute < end
        else:  # runs past midnight; belongs to the day it starts on
            active = ((weekday in w.days and minute >= start)
                      or ((weekday - 1) % 7 in w.days and minute < end))
        if active:
            label = w.label or f"{w.start}–{w.end}"
            return State(w.state), f"tidsvindue {label}"
    return None


def update_latches(latches: Latches, soc: float | None, cfg: UserConfig) -> Latches:
    if soc is None:
        return latches
    full, reserve = latches.full, latches.reserve
    if soc >= cfg.charge_stop_soc:
        full = True
    elif soc <= cfg.charge_stop_soc - cfg.soc_hysteresis:
        full = False
    if soc <= cfg.reserve_soc:
        reserve = True
    elif soc >= cfg.reserve_soc + cfg.soc_hysteresis:
        reserve = False
    return Latches(full, reserve)


def decide(now: datetime, cfg: UserConfig, soc: float | None, override: Override | None,
           price_state: tuple[State, str] | None, latches: Latches) -> tuple[Decision, Latches]:
    latches = update_latches(latches, soc, cfg)
    suggestion = None

    if override and override.active(now):
        until = f" til {override.until:%H:%M}" if override.until else ""
        state, source, reason = override.state, "manuel", f"manuelt valgt{until}"
    else:
        auto = None
        if cfg.price_auto and price_state:
            if cfg.price_suggest_only:
                suggestion = price_state
            else:
                auto = (price_state[0], "spotpris", price_state[1])
        if auto is None:
            win = window_state(now, cfg)
            auto = (win[0], "tidsvindue", win[1]) if win else (State.NORMAL, "standard",
                                                               "ingen regel aktiv")
        state, source, reason = auto

    if state is State.CHARGE:
        if soc is None and source != "manuel":
            state, source, reason = (State.HOLD, "soc-ukendt",
                                     "SOC kan ikke læses – automatisk netladning springes over")
        elif soc is not None and latches.full:
            state, source, reason = (State.HOLD, "soc-loft",
                                     f"SOC {soc:.0f}% har nået ladegrænsen {cfg.charge_stop_soc}%")
    elif state is State.NORMAL and source != "manuel" and soc is not None and latches.reserve:
        state, source, reason = (State.HOLD, "soc-reserve",
                                 f"SOC {soc:.0f}% er nede på reserven {cfg.reserve_soc}%")

    return Decision(state, source, reason, suggestion), latches


class Controller:
    def __init__(self, inverter: Inverter, prices: PriceService, store: Store,
                 config: ConfigStore, tick_seconds: float = 60):
        self.inverter = inverter
        self.prices = prices
        self.store = store
        self.config = config
        self.tz = inverter.tz
        self.tick_seconds = tick_seconds
        self.latches = Latches()
        self.override = self._load_override()
        self.backoff_until: datetime | None = None
        self.status: dict = {"ready": False}
        self._last_decision: tuple | None = None
        self._last_suggestion: tuple | None = None
        self._wake = asyncio.Event()
        self._tick_lock = asyncio.Lock()

    # --- override persistence -------------------------------------------------
    def _load_override(self) -> Override | None:
        raw = self.store.get("override")
        if not raw:
            return None
        until = datetime.fromisoformat(raw["until"]) if raw.get("until") else None
        return Override(State(raw["state"]), until)

    def set_override(self, state: State, minutes: int | None) -> Override:
        now = datetime.now(self.tz)
        until = now + timedelta(minutes=minutes) if minutes else None
        self.override = Override(state, until)
        self.store.put("override", {"state": state.value,
                                    "until": until.isoformat() if until else None})
        self.store.log("info", f"Manuel tilstand: {STATE_LABELS[state]}"
                       + (f" til {until:%H:%M}" if until else " indtil videre"))
        self.backoff_until = None
        self.poke()
        return self.override

    def clear_override(self) -> None:
        if self.override:
            self.store.log("info", "Manuel tilstand ophævet – automatik overtager")
        self.override = None
        self.store.put("override", None)
        self.backoff_until = None
        self.poke()

    # --- loop -----------------------------------------------------------------
    def poke(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # never let the loop die
                log.exception("tick fejlede")
                self.store.log("error", "Uventet fejl i kontrol-loopet – se container-loggen")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> None:
        async with self._tick_lock:
            await self._tick()

    async def _tick(self) -> None:
        now = datetime.now(self.tz)
        cfg = self.config.config

        try:
            inv = await self.inverter.read_state()
        except ModbusError as exc:
            self.status = {**self.status, "ready": True, "modbus_ok": False,
                           "error": str(exc), "updated": now.isoformat()}
            return

        live, live_error = None, None
        try:
            live = await self.inverter.read_live()
        except ModbusError as exc:
            live_error = str(exc)
        soc = live["soc"] if live else None

        price_state = None
        if cfg.price_auto:
            await self.prices.refresh()
            price_state = self.prices.state_at(now, cfg)

        if self.override and not self.override.active(now):
            self.store.log("info", "Manuel tilstand udløb – automatik overtager")
            self.override = None
            self.store.put("override", None)

        decision, self.latches = decide(now, cfg, soc, self.override, price_state, self.latches)
        self._log_changes(decision)

        action = None
        if decision.state != inv.state:
            stop_charging = inv.ac_charge == 1 and decision.state is not State.CHARGE
            backing_off = (self.backoff_until and now < self.backoff_until
                           and decision.source != "manuel" and not stop_charging)
            if backing_off:
                action = f"venter til {self.backoff_until:%H:%M} efter en fejlet skrivning"
            else:
                result = await self.inverter.set_state(
                    decision.state, f"{decision.source}: {decision.reason}")
                action = result.message
                if result.ok:
                    self.backoff_until = None
                    inv = await self.inverter.read_state()
                else:
                    self.backoff_until = now + RETRY_BACKOFF

        self.status = {
            "ready": True,
            "modbus_ok": True,
            "error": None,
            "updated": now.isoformat(),
            "dry_run": self.inverter.dry_run,
            "inverter": inv.as_dict(),
            "live": live,
            "live_error": live_error,
            "decision": {"state": decision.state.value, "source": decision.source,
                         "reason": decision.reason},
            "suggestion": ({"state": decision.suggestion[0].value,
                            "reason": decision.suggestion[1]} if decision.suggestion else None),
            "override": ({"state": self.override.state.value,
                          "until": self.override.until.isoformat() if self.override.until else None}
                         if self.override else None),
            "action": action,
            "backoff_until": self.backoff_until.isoformat() if self.backoff_until else None,
            "budget": {"used": self.inverter.budget_used(now), "limit": cfg.write_budget},
            "latches": {"full": self.latches.full, "reserve": self.latches.reserve},
            "price_error": self.prices.error if cfg.price_auto else None,
        }

    def _log_changes(self, d: Decision) -> None:
        key = (d.state, d.source)
        if key != self._last_decision:
            self.store.log("decision", f"Beslutning: {STATE_LABELS[d.state]} ({d.source}: {d.reason})")
            self._last_decision = key
        skey = d.suggestion[0] if d.suggestion else None
        if skey != self._last_suggestion:
            if d.suggestion:
                self.store.log("suggestion", f"Forslag fra spotpris: {STATE_LABELS[d.suggestion[0]]}"
                               f" ({d.suggestion[1]}) – ikke udført (foreslå-kun)")
            self._last_suggestion = skey
