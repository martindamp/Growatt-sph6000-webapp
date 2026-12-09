import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.prices import HourPrice, PriceService, hours_from_records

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
    assert calls[0].url.params["start"] == "StartOfDay-P1D"   # yesterday for estimates
    assert svc.by_hour()[START + timedelta(hours=3)] == PRICES[3]
    assert len(svc.day_hours(DAY)) == 24
    asyncio.run(svc.refresh(now + timedelta(hours=2)))  # due again -> 429
    assert "429" in svc.error and len(svc.hours) == 24   # keeps old prices
    asyncio.run(svc.refresh(now + timedelta(hours=2, seconds=20)))  # backing off
    assert len(calls) == 2
    asyncio.run(svc.refresh(now + timedelta(hours=2, minutes=1)))  # 429 waits ~30 s, not 15 min
    assert len(calls) == 3 and svc.error is None


def test_rate_limit_wait_follows_retry_after():
    from app.prices import rate_limit_wait
    assert rate_limit_wait(httpx.Response(429, headers={"Retry-After": "28"})) == timedelta(seconds=30)
    assert rate_limit_wait(httpx.Response(429, headers={"Retry-After": "1"})) == timedelta(seconds=10)
    assert rate_limit_wait(httpx.Response(429, headers={"Retry-After": "9999"})) == timedelta(minutes=15)
    assert rate_limit_wait(httpx.Response(429)) == timedelta(seconds=32)
    assert rate_limit_wait(httpx.Response(503)) == timedelta(minutes=5)


def test_prices_survive_a_restart_when_rate_limited(tmp_path):
    from app.store import Store
    payload = {"records": [{"TimeUTC": (START + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%S"),
                            "DayAheadPriceDKK": PRICES[i // 4] * 1000} for i in range(96)]}
    store = Store(tmp_path / "t.db")
    ok = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    now = START + timedelta(hours=3)
    asyncio.run(PriceService("DK1", TZ, client=ok, store=store).refresh(now))

    limited = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(429, headers={"Retry-After": "20"})))
    svc = PriceService("DK1", TZ, client=limited, store=store)   # "restarted"
    asyncio.run(svc.refresh(now + timedelta(hours=2)))
    assert len(svc.hours) == 24 and svc.by_hour()[START + timedelta(hours=3)] == PRICES[3]
