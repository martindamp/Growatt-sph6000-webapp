"""Decision engine (pure) and the controller loop that applies it.

Priority, highest first:
  1. manual override from the UI (optionally time-limited)
  2. the solar-aware plan (planner.py), unless in suggest-only mode
  3. fixed weekly time windows
  4. NORMAL
then the guards on top:
  - main fuse:      no grid charging while it would overload the main fuse (applies to manual too)
  - charge ceiling: never CHARGE at or above charge_stop_soc (applies to manual too)
  - reserve:        automation never allows discharge at or below reserve_soc
  - unknown SOC:    automation never starts grid charging
The SOC guards latch with hysteresis, the fuse guard for FUSE_HOLD, so the state
doesn't flap around a limit.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import ConfigStore, UserConfig, parse_hhmm
from .inverter import STATE_LABELS, Inverter, State
from .modbus import ModbusError
from .planner import Battery, Hour, Planned, plan
from .prices import PriceService
from .solar import SolarForecast
from .store import Store
from .tariffs import TariffService

log = logging.getLogger(__name__)

RETRY_BACKOFF = timedelta(minutes=10)
FUSE_HOLD = timedelta(minutes=30)
HORIZON_HOURS = 36
HOUR = timedelta(hours=1)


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
    source: str   # manuel | plan | tidsvindue | standard | sikring | soc-loft | soc-reserve | soc-ukendt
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


@dataclass
class Horizon:
    hours: list[Hour]
    solar_source: str          # open-meteo | profil | ingen
    load_source: str           # profil | standard
    profile_days: int


def build_horizon(now: datetime, cfg: UserConfig, tz: ZoneInfo, prices: dict[datetime, float],
                  solar: dict[datetime, float], load_profile: dict[int, float],
                  pv_profile: dict[int, float], profile_days: int,
                  hours: int = HORIZON_HOURS,
                  buy: Callable[[datetime, float], float] | None = None) -> Horizon:
    """The next `hours` hours from the current one, as the planner sees them.

    price: published spot price; if not yet published, the same hour 24 h (or 48 h)
           earlier, marked estimated (never a grid-charging hour, see planner).
           `buy(t, spot)` turns it into what a bought kWh costs (tariffs, tax, VAT).
    pv:    Open-Meteo × solar_factor; without a forecast the learned median per hour.
    load:  learned median per local hour; until learned, default_daily_kwh spread evenly.
    """
    start = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    out: list[Hour] = []
    used_forecast = used_profile = False
    flat = cfg.default_daily_kwh / 24
    for i in range(hours):
        t = start + i * HOUR
        local_hour = t.astimezone(tz).hour
        estimated = False
        price = prices.get(t)
        if price is None:
            price = prices.get(t - 24 * HOUR, prices.get(t - 48 * HOUR))
            estimated = True
        if price is None:
            break
        if t in solar:
            pv = solar[t] * cfg.solar_factor
            used_forecast = True
        else:
            pv = pv_profile.get(local_hour, 0.0)
            used_profile = used_profile or local_hour in pv_profile
        load = load_profile.get(local_hour, flat)
        out.append(Hour(t, price, round(pv, 3), round(load, 3), estimated,
                        round(buy(t, price), 4) if buy else None))
    return Horizon(out,
                   "open-meteo" if used_forecast else "profil" if used_profile else "ingen",
                   "profil" if load_profile else "standard", profile_days)


def fuse_overload(live: dict | None, cfg: UserConfig, charging: bool) -> bool:
    """Would grid charging take the import above the main fuse?

    While charging, the measured import says it. Otherwise estimate what the import
    would become with the battery charging at full power on top of the house.
    """
    if cfg.max_grid_import_kw is None or not live:
        return False
    limit = cfg.max_grid_import_kw * 1000
    if charging:
        return live.get("grid_import_w", 0) > limit
    expected = live.get("load_w", 0) - live.get("pv_w", 0) + cfg.charge_power_kw * 1000
    return expected > limit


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
           plan_state: tuple[State, str] | None, latches: Latches,
           overload: bool = False) -> tuple[Decision, Latches]:
    latches = update_latches(latches, soc, cfg)
    suggestion = None

    if override and override.active(now):
        until = f" til {override.until:%H:%M}" if override.until else ""
        state, source, reason = override.state, "manuel", f"manuelt valgt{until}"
    else:
        auto = None
        if cfg.price_auto and plan_state:
            if cfg.price_suggest_only:
                suggestion = plan_state
            else:
                auto = (plan_state[0], "plan", plan_state[1])
        if auto is None:
            win = window_state(now, cfg)
            auto = (win[0], "tidsvindue", win[1]) if win else (State.NORMAL, "standard",
                                                               "ingen regel aktiv")
        state, source, reason = auto

    if state is State.CHARGE:
        if overload:
            fuse = f"netladning ville overbelaste hovedsikringen ({cfg.max_grid_import_kw:g} kW)"
            state, source, reason = State.HOLD, "sikring", f"{fuse} – venter"
        elif soc is None and source != "manuel":
            state, source, reason = (State.HOLD, "soc-ukendt",
                                     "SOC kan ikke læses – automatisk netladning springes over")
        elif soc is not None and latches.full:
            state, source, reason = (State.HOLD, "soc-loft",
                                     f"SOC {soc:.0f}% har nået ladegrænsen {cfg.charge_stop_soc}%")
    elif state is State.NORMAL and source != "manuel" and soc is not None and latches.reserve:
        state, source, reason = (State.HOLD, "soc-reserve",
                                 f"SOC {soc:.0f}% er nede på reserven {cfg.reserve_soc}%")

    return Decision(state, source, reason, suggestion), latches


@dataclass
class PlanResult:
    key: tuple
    horizon: Horizon
    planned: list[Planned] = field(default_factory=list)
    soc0: float | None = None

    def state_at(self, now: datetime) -> tuple[State, str] | None:
        for p in self.planned:
            if p.hour.start <= now < p.hour.start + HOUR:
                return p.state, p.reason
        return None


class Controller:
    def __init__(self, inverter: Inverter, prices: PriceService, store: Store,
                 config: ConfigStore, tick_seconds: float = 60,
                 solar: SolarForecast | None = None, tariffs: TariffService | None = None):
        self.inverter = inverter
        self.prices = prices
        self.solar = solar or SolarForecast()
        self.tariffs = tariffs or TariffService(inverter.tz)
        self.store = store
        self.plan: PlanResult | None = None
        self.fuse_until: datetime | None = None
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

        if live and live.get("load_w") is not None:
            self.store.add_sample(now, live["load_w"], live.get("pv_w") or 0)

        await self.prices.refresh()
        await self.solar.refresh(cfg)
        await self.tariffs.refresh(cfg)
        self.update_plan(now, soc)
        plan_state = self.plan.state_at(now) if self.plan else None

        charging = inv.ac_charge == 1
        if fuse_overload(live, cfg, charging):
            if not (self.fuse_until and now < self.fuse_until):
                self.store.log("info", f"Hovedsikring: netladning ville give over "
                               f"{cfg.max_grid_import_kw:g} kW import – pause i 30 min")
            self.fuse_until = now + FUSE_HOLD
        overload = bool(self.fuse_until and now < self.fuse_until)

        if self.override and not self.override.active(now):
            self.store.log("info", "Manuel tilstand udløb – automatik overtager")
            self.override = None
            self.store.put("override", None)

        decision, self.latches = decide(now, cfg, soc, self.override, plan_state, self.latches,
                                        overload)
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
            "price_error": self.prices.error,
            "solar_error": self.solar.error,
            "tariff_error": (self.tariffs.elo_error or (None if self.tariffs.elo_series else self.tariffs.error)),
            "fuse_until": self.fuse_until.isoformat() if overload else None,
        }

    def _log_changes(self, d: Decision) -> None:
        key = (d.state, d.source)
        if key != self._last_decision:
            self.store.log("decision", f"Beslutning: {STATE_LABELS[d.state]} ({d.source}: {d.reason})")
            self._last_decision = key
        skey = d.suggestion[0] if d.suggestion else None
        if skey != self._last_suggestion:
            if d.suggestion:
                self.store.log("suggestion", f"Forslag fra planen: {STATE_LABELS[d.suggestion[0]]}"
                               f" ({d.suggestion[1]}) – ikke udført (foreslå-kun)")
            self._last_suggestion = skey

    # --- plan -----------------------------------------------------------------
    def update_plan(self, now: datetime, soc: float | None) -> PlanResult | None:
        """Re-plan at each new hour, or when prices, forecast or settings change.

        Within an hour the plan stays put, so a little SOC noise can't flip the state.
        """
        cfg = self.config.config
        hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        key = (hour, cfg.model_dump_json(), self.prices.fetched_at, self.solar.fetched_at,
               self.tariffs.stamp)
        if self.plan and self.plan.key == key:
            return self.plan
        load_p, pv_p, days = self.store.profile(self.tz, now)
        horizon = build_horizon(now, cfg, self.tz, self.prices.by_hour(), self.solar.kwh,
                                load_p, pv_p, days,
                                buy=lambda t, spot: self.tariffs.buy_price(t, spot, cfg))
        bat = Battery(cfg.battery_kwh, cfg.charge_power_kw, cfg.discharge_power_kw,
                      cfg.reserve_soc, cfg.charge_stop_soc)
        planned = plan(horizon.hours, bat, soc, addon=cfg.buy_addon, min_gain=cfg.min_gain)
        self.plan = PlanResult(key, horizon, planned, soc)
        return self.plan

