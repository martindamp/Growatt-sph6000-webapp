"""Electricity prices to Home Assistant over the telemetry's MQTT connection.

Two sensors share one retained JSON message: `sensor.elpris` (the full price of a bought kWh
this hour, the same figure the planner uses) and `sensor.elpris_spot` (bare spot price).
The hourly prices for today and tomorrow are attributes on `sensor.elpris`, in the
`raw_today`/`raw_tomorrow` shape that Home Assistant price cards know.

This only publishes what PriceService/TariffService already hold; the controller refreshes them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone

from .config import ConfigStore
from .prices import PriceService
from .tariffs import TariffService

log = logging.getLogger(__name__)

STATE_TOPIC = "inverter/growattmqtt/elpris"
UNIT = "DKK/kWh"
CHECK_SECONDS = 15
REPEAT_SECONDS = 300   # repeat an unchanged message this often, so expire_after doesn't hit
EXPIRE_SECONDS = 900   # app gone: the sensors go unavailable instead of showing an old price
HOUR = timedelta(hours=1)


def discovery() -> dict[str, str]:
    """{topic: payload} of the retained Home Assistant discovery messages."""
    common = {"state_topic": STATE_TOPIC, "unit_of_measurement": UNIT,
              "state_class": "measurement", "expire_after": EXPIRE_SECONDS,
              "suggested_display_precision": 2}
    sensors = {
        "elpris": {**common, "name": "Elpris", "icon": "mdi:cash-clock",
                   "value_template": "{{ value_json.buy }}",
                   "json_attributes_topic": STATE_TOPIC,
                   "json_attributes_template": "{{ value_json.attributes | tojson }}"},
        "elpris_spot": {**common, "name": "Spotpris uden moms", "icon": "mdi:cash",
                        "value_template": "{{ value_json.spot }}"},
    }
    return {f"homeassistant/sensor/growatt_{key}/config":
            json.dumps({**s, "unique_id": f"growatt_{key}", "default_entity_id": f"sensor.{key}"})
            for key, s in sensors.items()}


class PricePublisher:
    def __init__(self, mqtt, prices: PriceService, tariffs: TariffService, config: ConfigStore):
        self.mqtt = mqtt
        self.prices, self.tariffs, self.config = prices, tariffs, config
        self._sent: str | None = None
        self._sent_at = 0.0

    def _day(self, day: date) -> list[dict]:
        cfg, tz = self.config.config, self.prices.tz
        return [{"start": h.start.astimezone(tz).isoformat(),
                 "end": (h.start + HOUR).astimezone(tz).isoformat(),
                 "price": round(self.tariffs.buy_price(h.start, h.kr_kwh, cfg), 4)}
                for h in self.prices.day_hours(day)]

    def payload(self, now: datetime) -> str:
        """`now` must be aware. A price that isn't known is null: "unknown" in Home Assistant."""
        hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        spot = self.prices.by_hour().get(hour)
        buy = None if spot is None else round(
            self.tariffs.buy_price(hour, spot, self.config.config), 4)
        today = now.astimezone(self.prices.tz).date()
        tomorrow = self._day(today + timedelta(days=1))
        return json.dumps({"buy": buy, "spot": spot, "attributes": {
            "price_area": self.prices.area,
            # null: tariffs unknown, the price is spot + the fixed add-on from the settings
            "tariff_source": self.tariffs.source_at(hour),
            "tomorrow_valid": bool(tomorrow),
            "raw_today": self._day(today),
            "raw_tomorrow": tomorrow,
        }})

    def publish(self, now: datetime | None = None) -> bool:
        """Send when something changed or the last message is getting old."""
        if not self.mqtt.connected:
            return False
        message = self.payload(now or datetime.now(timezone.utc))
        clock = time.monotonic()
        if message == self._sent and clock - self._sent_at < REPEAT_SECONDS:
            return False
        self.mqtt.publish(STATE_TOPIC, message, retain=True)
        self._sent, self._sent_at = message, clock
        return True

    async def run(self) -> None:
        while True:
            try:
                self.publish()
            except Exception:  # never let the loop die
                log.exception("elpriser til MQTT fejlede")
            to_next_hour = 3600 - time.time() % 3600
            await asyncio.sleep(min(CHECK_SECONDS, to_next_hour + 0.5))
