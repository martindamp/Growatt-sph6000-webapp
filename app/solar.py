"""Solar production forecast from Open-Meteo (free, no API key).

One request per PV plane for `global_tilted_irradiance` (W/m²). Open-Meteo gives
radiation as the AVERAGE OF THE PRECEDING HOUR: the value stamped 12:00 covers
11:00–12:00, so it belongs to the hour that starts at 11:00.

    kWh in an hour ≈ GTI / 1000 × kWp × performance ratio
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from .config import Plane, UserConfig

API_URL = "https://api.open-meteo.com/v1/forecast"
PERFORMANCE_RATIO = 0.85  # inverter, wiring, temperature and soiling losses
HOUR = timedelta(hours=1)


def parse_plane(payload: dict, plane: Plane) -> dict[datetime, float]:
    """Open-Meteo hourly response -> {hour start (UTC): kWh} for one plane."""
    hourly = payload.get("hourly") or {}
    out: dict[datetime, float] = {}
    for stamp, gti in zip(hourly.get("time", []), hourly.get("global_tilted_irradiance", []),
                          strict=False):
        if gti is None:
            continue
        end = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        out[end - HOUR] = max(0.0, float(gti)) / 1000.0 * plane.kwp * PERFORMANCE_RATIO
    return out


@dataclass
class SolarForecast:
    client: httpx.AsyncClient | None = None
    kwh: dict[datetime, float] = field(default_factory=dict)
    fetched_at: datetime | None = None
    error: str | None = None
    _key: str | None = None
    _retry_after: datetime | None = None

    @staticmethod
    def _config_key(cfg: UserConfig) -> str | None:
        if not cfg.has_location or not cfg.planes:
            return None
        return repr((round(cfg.latitude, 2), round(cfg.longitude, 2),
                     [(p.kwp, p.tilt, p.azimuth) for p in cfg.planes]))

    async def refresh(self, cfg: UserConfig, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        key = self._config_key(cfg)
        if key is None:
            self.kwh, self.fetched_at, self.error, self._key = {}, None, None, None
            return
        if key == self._key and self.fetched_at and now - self.fetched_at < HOUR:
            return
        if key == self._key and self._retry_after and now < self._retry_after:
            return

        client = self.client or httpx.AsyncClient(timeout=20,
                                                  headers={"User-Agent": "growatt-control"})
        total: dict[datetime, float] = defaultdict(float)
        try:
            for plane in cfg.planes:
                resp = await client.get(API_URL, params={
                    # ~1 km precision is plenty for a weather forecast
                    "latitude": round(cfg.latitude, 2),
                    "longitude": round(cfg.longitude, 2),
                    "hourly": "global_tilted_irradiance",
                    "tilt": plane.tilt,
                    "azimuth": plane.azimuth,
                    "timezone": "UTC",
                    "forecast_days": 3,
                })
                if resp.status_code == 429:
                    self._key, self._retry_after = key, now + HOUR
                    self.error = "Open-Meteo: for mange kald – prøver igen om en time."
                    return
                resp.raise_for_status()
                for start, kwh in parse_plane(resp.json(), plane).items():
                    total[start] += kwh
        except (httpx.HTTPError, ValueError) as exc:
            self._key, self._retry_after = key, now + timedelta(minutes=15)
            self.error = f"Kunne ikke hente solprognose: {exc}"
            return
        finally:
            if self.client is None:
                await client.aclose()

        self.kwh = dict(total)
        self.fetched_at, self._key, self.error, self._retry_after = now, key, None, None
