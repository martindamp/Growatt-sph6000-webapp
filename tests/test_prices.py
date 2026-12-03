import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import UserConfig
from app.inverter import State
from app.prices import (HourPrice, PriceService, cheapest_block, hours_from_records,
                        plan_day)

TZ = ZoneInfo("Europe/Copenhagen")
DAY = date(2026, 12, 3)
# local midnight 2026-12-03 = 2026-12-02 23:00 UTC
START = datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)

# 24 hourly prices, kr/kWh: cheap night 02-05, expensive 07-08 and 17-19
PRICES = [1.0, 0.9, 0.4, 0.3, 0.35, 0.8, 1.2, 2.5, 2.2, 1.4, 1.1, 1.0,
          0.9, 0.9, 1.0, 1.3, 1.8, 2.8, 3.0, 2.6, 1.5, 1.2, 1.1, 1.0]


def hours(prices=PRICES):
    return [HourPrice(START + timedelta(hours=i), p) for i, p in enumerate(prices)]


def test_quarters_are_averaged_per_hour():
    recs = [{"TimeUTC": f"2026-12-02T23:{m:02d}:00", "DayAheadPriceDKK": p}
            for m, p in ((0, 1000), (15, 2000), (30, 3000), (45, 4000))]
    recs.append({"TimeUTC": "2026-12-03T00:00:00", "DayAheadPriceDKK": 500})
    hs = hours_from_records(recs)
    assert [h.kr_kwh for h in hs] == [2.5, 0.5]
    assert hs[0].start == START


def test_cheapest_contiguous_block():
    i, avg = cheapest_block(hours(), 3)
    assert i == 2 and abs(avg - 0.35) < 1e-9


def test_cheapest_block_skips_gaps():
    hs = hours()
    del hs[3]  # hole at 03:00
    i, _ = cheapest_block(hs, 3)
    run = hs[i:i + 3]
    assert all(b.start - a.start == timedelta(hours=1) for a, b in zip(run, run[1:]))


def test_plan_always_discharge():
    plan = plan_day(DAY, hours(), UserConfig(charge_hours=3))
    states = [s for _, s in plan.slots]
    assert states[2:5] == [State.CHARGE] * 3
    assert states.count(State.CHARGE) == 3
    assert State.HOLD not in states


def test_plan_expensive_hours_only():
    plan = plan_day(DAY, hours(), UserConfig(charge_hours=3, discharge_mode="expensive",
                                             discharge_hours=4))
    states = {i: s for i, (_, s) in enumerate(plan.slots)}
    assert {i for i, s in states.items() if s is State.NORMAL} == {7, 17, 18, 19}
    assert {i for i, s in states.items() if s is State.CHARGE} == {2, 3, 4}
    assert all(s is State.HOLD for i, s in states.items() if i not in {2, 3, 4, 7, 17, 18, 19})


def test_price_cap_skips_charging():
    plan = plan_day(DAY, hours(), UserConfig(charge_hours=3, max_charge_price=0.2))
    assert State.CHARGE not in [s for _, s in plan.slots]
    assert "over grænsen" in plan.note


def test_state_at():
    plan = plan_day(DAY, hours(), UserConfig(charge_hours=3))
    assert plan.state_at(START + timedelta(hours=3, minutes=30)) is State.CHARGE
    assert plan.state_at(START + timedelta(hours=10)) is State.NORMAL


def test_service_fetch_and_429():
    payload = {"records": [{"TimeUTC": (START + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%S"),
                            "DayAheadPriceDKK": PRICES[i // 4] * 1000} for i in range(96)]}
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(429)
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = PriceService("DK1", TZ, client=client)
    now = START + timedelta(hours=3)
    asyncio.run(svc.refresh(now))
    assert len(svc.hours) == 24
    assert '"DK1"' in str(calls[0].url.params["filter"])
    assert svc.state_at(now, UserConfig(charge_hours=3))[0] is State.CHARGE
    asyncio.run(svc.refresh(now + timedelta(hours=2)))  # due again -> 429
    assert "429" in svc.error and len(svc.hours) == 24   # keeps old prices
    asyncio.run(svc.refresh(now + timedelta(hours=2, minutes=5)))  # backing off
    assert len(calls) == 2
