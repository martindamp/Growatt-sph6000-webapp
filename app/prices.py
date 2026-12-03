"""Danish day-ahead spot prices (Energi Data Service) and the daily price plan.

Dataset `DayAheadPrices` (the older `Elspotprices` stopped at 2025-09-30). No API
key. Prices are DKK/MWh in 15-minute resolution; we average them per hour, both
to show them and to plan, so the plan changes state at most a few times a day.

The plan for a local calendar day is fixed once that day's prices are known:
  - the cheapest contiguous block of `charge_hours` hours  -> CHARGE
  - discharge_mode "always":    every other hour            -> NORMAL
  - discharge_mode "expensive": the `discharge_hours` most expensive other hours -> NORMAL,
                                the rest                    -> HOLD (save the battery for them)
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .config import UserConfig
from .inverter import State

API_URL = "https://api.energidataservice.dk/dataset/DayAheadPrices"
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class HourPrice:
    start: datetime  # aware, UTC
    kr_kwh: float    # spot price excl. fees, tariffs and VAT


@dataclass
class DayPlan:
    day: date
    slots: list[tuple[HourPrice, State]]
    charge_avg: float | None = None
    note: str = ""

    def state_at(self, now: datetime) -> State | None:
        for hp, state in self.slots:
            if hp.start <= now < hp.start + HOUR:
                return state
        return None


def hours_from_records(records: list[dict]) -> list[HourPrice]:
    """Average quarter-hour (or hourly) records per UTC hour."""
    buckets: dict[datetime, list[float]] = defaultdict(list)
    for r in records:
        price = r.get("DayAheadPriceDKK")
        if price is None:
            continue
        ts = datetime.fromisoformat(r["TimeUTC"]).replace(tzinfo=timezone.utc)
        buckets[ts.replace(minute=0, second=0, microsecond=0)].append(float(price))
    return [HourPrice(start, round(sum(v) / len(v) / 1000.0, 4))
            for start, v in sorted(buckets.items())]


def _contiguous(hours: list[HourPrice]) -> bool:
    return all(b.start - a.start == HOUR for a, b in zip(hours, hours[1:]))


def cheapest_block(hours: list[HourPrice], length: int) -> tuple[int, float] | None:
    """Start index and average of the cheapest run of `length` consecutive hours."""
    best: tuple[int, float] | None = None
    for i in range(len(hours) - length + 1):
        run = hours[i:i + length]
        if not _contiguous(run):
            continue
        avg = sum(h.kr_kwh for h in run) / length
        if best is None or avg < best[1] - 1e-9:
            best = (i, avg)
    return best


def plan_day(day: date, hours: list[HourPrice], cfg: UserConfig) -> DayPlan:
    hours = sorted(hours, key=lambda h: h.start)
    charge: set[int] = set()
    charge_avg = None
    note = ""
    if cfg.charge_hours > 0:
        block = cheapest_block(hours, cfg.charge_hours)
        if block is None:
            note = "For få sammenhængende timer til ladeblokken."
        else:
            start, charge_avg = block
            if cfg.max_charge_price is not None and charge_avg > cfg.max_charge_price:
                note = (f"Billigste blok koster {charge_avg:.2f} kr/kWh, over grænsen "
                        f"{cfg.max_charge_price:.2f} – ingen netladning.")
            else:
                charge = set(range(start, start + cfg.charge_hours))

    if cfg.discharge_mode == "always":
        discharge = {i for i in range(len(hours)) if i not in charge}
    else:
        others = sorted((i for i in range(len(hours)) if i not in charge),
                        key=lambda i: (-hours[i].kr_kwh, i))
        discharge = set(others[:cfg.discharge_hours])

    slots = []
    for i, hp in enumerate(hours):
        if i in charge:
            slots.append((hp, State.CHARGE))
        elif i in discharge:
            slots.append((hp, State.NORMAL))
        else:
            slots.append((hp, State.HOLD))
    return DayPlan(day, slots, charge_avg, note)


PRICE_REASONS = {
    State.CHARGE: "billigste blok – lad fra net",
    State.NORMAL: "afladning tilladt",
    State.HOLD: "gem batteriet til dyrere timer",
}


@dataclass
class PriceService:
    area: str
    tz: ZoneInfo
    client: httpx.AsyncClient | None = None
    hours: list[HourPrice] = field(default_factory=list)
    fetched_at: datetime | None = None
    error: str | None = None
    _retry_after: datetime | None = None

    def _have_day(self, day: date) -> bool:
        return any(h.start.astimezone(self.tz).date() == day for h in self.hours)

    def _due(self, now: datetime) -> bool:
        if self._retry_after and now < self._retry_after:
            return False
        if self.fetched_at is None:
            return True
        age = now - self.fetched_at
        local = now.astimezone(self.tz)
        tomorrow = local.date() + timedelta(days=1)
        # Tomorrow's prices are published around 13:00 CET: look every 15 min until they arrive.
        if local.hour >= 13 and not self._have_day(tomorrow):
            return age >= timedelta(minutes=15)
        return age >= timedelta(hours=1) or not self._have_day(local.date())

    async def refresh(self, now: datetime | None = None, force: bool = False) -> None:
        now = now or datetime.now(timezone.utc)
        if not force and not self._due(now):
            return
        params = {
            "start": "StartOfDay",
            "end": "StartOfDay",
            "endOffset": "P2D",
            "filter": json.dumps({"PriceArea": [self.area]}),
            "sort": "TimeUTC",
            "limit": "0",
        }
        client = self.client or httpx.AsyncClient(timeout=20,
                                                  headers={"User-Agent": "growatt-control"})
        try:
            resp = await client.get(API_URL, params=params)
            if resp.status_code == 429:
                self._retry_after = now + timedelta(minutes=15)
                self.error = "Energi Data Service svarede 429 (for mange kald) – prøver igen om 15 min."
                return
            resp.raise_for_status()
            hours = hours_from_records(resp.json().get("records", []))
            if hours:
                self.hours = hours
            self.fetched_at = now
            self.error = None if hours else "Ingen priser i svaret."
        except (httpx.HTTPError, ValueError) as exc:
            self._retry_after = now + timedelta(minutes=5)
            self.error = f"Kunne ikke hente spotpriser: {exc}"
        finally:
            if self.client is None:
                await client.aclose()

    def day_hours(self, day: date) -> list[HourPrice]:
        return [h for h in self.hours if h.start.astimezone(self.tz).date() == day]

    def plan_for(self, day: date, cfg: UserConfig) -> DayPlan | None:
        hours = self.day_hours(day)
        return plan_day(day, hours, cfg) if hours else None

    def state_at(self, now: datetime, cfg: UserConfig) -> tuple[State, str] | None:
        plan = self.plan_for(now.astimezone(self.tz).date(), cfg)
        state = plan.state_at(now) if plan else None
        if state is None:
            return None
        return state, PRICE_REASONS[state]
