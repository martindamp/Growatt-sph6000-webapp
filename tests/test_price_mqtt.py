import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import app.price_mqtt as pm
from app.config import UserConfig
from app.prices import HourPrice, PriceService
from app.tariffs import TariffService

TZ = ZoneInfo("Europe/Copenhagen")
MIDNIGHT = datetime(2026, 12, 26, tzinfo=TZ).astimezone(timezone.utc)


class FakeMqtt:
    connected = True

    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, retain=False):
        self.sent.append((topic, json.loads(payload), retain))


def make(hours, start=MIDNIGHT):
    prices = PriceService("DK1", TZ)
    prices.hours = [HourPrice(start + timedelta(hours=i), i / 10) for i in range(hours)]
    config = SimpleNamespace(config=UserConfig(buy_addon=1.0))
    return pm.PricePublisher(FakeMqtt(), prices, TariffService(TZ), config)


def test_payload_has_this_hour_and_both_days():
    p = json.loads(make(48).payload(datetime(2026, 12, 26, 14, 59, tzinfo=TZ)))
    assert p["spot"] == 1.4 and p["buy"] == 2.4
    a = p["attributes"]
    assert len(a["raw_today"]) == len(a["raw_tomorrow"]) == 24 and a["tomorrow_valid"]
    assert a["raw_today"][14] == {"start": "2026-12-26T14:00:00+01:00",
                                  "end": "2026-12-26T15:00:00+01:00", "price": 2.4}


def test_unknown_price_is_null_and_tomorrow_not_valid():
    p = json.loads(make(10).payload(datetime(2026, 12, 26, 14, tzinfo=TZ)))
    assert p["spot"] is None and p["buy"] is None
    assert p["attributes"]["tomorrow_valid"] is False


def test_autumn_clock_change_has_25_hours():
    start = datetime(2026, 10, 25, tzinfo=TZ).astimezone(timezone.utc)
    p = json.loads(make(25, start).payload(datetime(2026, 10, 25, 12, tzinfo=TZ)))
    starts = [h["start"] for h in p["attributes"]["raw_today"]]
    assert len(set(starts)) == 25


def test_publishes_on_change_and_repeats(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(pm.time, "monotonic", lambda: clock[0])
    pub = make(48)
    now = datetime(2026, 12, 26, 14, 30, tzinfo=TZ)
    pub.mqtt.connected = False
    assert not pub.publish(now)
    pub.mqtt.connected = True
    assert pub.publish(now)          # first chance after connecting
    assert not pub.publish(now)
    assert pub.publish(now + timedelta(hours=1))
    clock[0] += pm.REPEAT_SECONDS
    assert pub.publish(now + timedelta(hours=1))
    assert all(t == pm.STATE_TOPIC and retain for t, _, retain in pub.mqtt.sent)


def test_discovery():
    d = {k: json.loads(v) for k, v in pm.discovery().items()}
    s = d["homeassistant/sensor/growatt_elpris/config"]
    assert s["unique_id"] == "growatt_elpris" and s["unit_of_measurement"] == "DKK/kWh"
    assert s["expire_after"] > pm.REPEAT_SECONDS
