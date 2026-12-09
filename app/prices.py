"""Danish day-ahead spot prices (Energi Data Service).

Dataset `DayAheadPrices` (the older `Elspotprices` stopped at 2025-09-30). No API
key. Prices are DKK/MWh in 15-minute resolution; we average them per hour, both
to show them and to plan, so the plan changes state at most a few times a day.
The plan itself is made in `planner.py`.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

API_URL = "https://api.energidataservice.dk/dataset/DayAheadPrices"
HOUR = timedelta(hours=1)
STORE_KEY = "spot_records"


class EdsGate:
    """Spaces all calls to Energi Data Service (prices, tariffs, company list) at least
    `spacing` seconds apart. Its quota per public IP is small and shared with every other
    device in the house; a burst of three calls from us is enough to be locked out."""

    def __init__(self, spacing: float = 5.0):
        self.spacing = spacing
        self._next = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        slot = max(now, self._next)  # single-threaded asyncio: reserving a slot is atomic
        self._next = slot + self.spacing
        if slot > now:
            await asyncio.sleep(slot - now)


EDS_GATE = EdsGate()


def rate_limit_wait(resp: httpx.Response | None,
                    other: timedelta = timedelta(minutes=5)) -> timedelta:
    """How long to wait after an Energi Data Service error.

    Its rate limit is per public IP, so other devices in the house use it up too, and it
    answers 429 with "Try again in N seconds" (header Retry-After). Waiting what it asks,
    rather than a fixed 15 min, gets the data at the next free moment.
    """
    if resp is not None and resp.status_code == 429:
        try:
            seconds = float(resp.headers.get("retry-after", ""))
        except ValueError:
            seconds = 30
        return timedelta(seconds=min(15 * 60, max(10, seconds + 2)))
    return other


@dataclass(frozen=True)
class HourPrice:
    start: datetime  # aware, UTC
    kr_kwh: float    # spot price excl. fees, tariffs and VAT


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


@dataclass
class PriceService:
    area: str
    tz: ZoneInfo
    client: httpx.AsyncClient | None = None
    # app.store.Store: the last answer survives a restart, so a rate-limited start
    # doesn't leave the plan without prices.
    store: Any = None
    hours: list[HourPrice] = field(default_factory=list)
    fetched_at: datetime | None = None
    error: str | None = None
    _retry_after: datetime | None = None
    _loaded: bool = False

    def _load_cached(self) -> None:
        self._loaded = True
        saved = self.store.get(STORE_KEY) if self.store else None
        if not saved or saved.get("area") != self.area:
            return
        self.hours = hours_from_records(saved["records"])
        self.fetched_at = datetime.fromisoformat(saved["fetched_at"])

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
        if not self._loaded:
            self._load_cached()
        if not force and not self._due(now):
            return
        params = {
            # yesterday too: the plan guesses not-yet-published hours from a day earlier
            "start": "StartOfDay-P1D",
            "end": "StartOfDay+P2D",
            "filter": json.dumps({"PriceArea": [self.area]}),
            "sort": "TimeUTC",
            "limit": "0",
        }
        client = self.client or httpx.AsyncClient(timeout=20,
                                                  headers={"User-Agent": "growatt-control"})
        try:
            await EDS_GATE.wait()
            resp = await client.get(API_URL, params=params)
            if resp.status_code == 429:
                wait = rate_limit_wait(resp)
                self._retry_after = now + wait
                self.error = (f"Energi Data Service svarede 429 (for mange kald fra jeres IP) – "
                              f"prøver igen om {wait.total_seconds():.0f} s.")
                return
            resp.raise_for_status()
            records = resp.json().get("records", [])
            hours = hours_from_records(records)
            if hours:
                self.hours = hours
                if self.store:
                    self.store.put(STORE_KEY, {"area": self.area, "records": records,
                                               "fetched_at": now.isoformat()})
            self.fetched_at = now
            self.error = None if hours else "Ingen priser i svaret."
        except (httpx.HTTPError, ValueError) as exc:
            self._retry_after = now + rate_limit_wait(None)
            self.error = f"Kunne ikke hente spotpriser: {exc}"
        finally:
            if self.client is None:
                await client.aclose()

    def day_hours(self, day: date) -> list[HourPrice]:
        return [h for h in self.hours if h.start.astimezone(self.tz).date() == day]

    def by_hour(self) -> dict[datetime, float]:
        """{UTC hour start: spot kr/kWh} for every known hour."""
        return {h.start: h.kr_kwh for h in self.hours}
