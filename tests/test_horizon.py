import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import Plane, UserConfig
from app.scheduler import build_horizon
from app.solar import SolarForecast, parse_plane
from app.store import Store

TZ = ZoneInfo("Europe/Copenhagen")
H = timedelta(hours=1)
NOW = datetime(2026, 12, 3, 10, 20, tzinfo=TZ)          # 09:20 UTC
START = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)


def test_horizon_estimates_unpublished_prices_from_a_day_earlier():
    # published: yesterday + today (local) only
    prices = {datetime(2026, 12, 1, 23, tzinfo=timezone.utc) + i * H: 1.0 + i / 100 for i in range(48)}
    hz = build_horizon(NOW, UserConfig(), TZ, prices, {}, {}, {}, 0)
    assert hz.hours[0].start == START and not hz.hours[0].estimated
    last_real = datetime(2026, 12, 3, 22, tzinfo=timezone.utc)
    by = {h.start: h for h in hz.hours}
    assert not by[last_real].estimated and by[last_real + H].estimated
    assert by[last_real + H].price == prices[last_real + H - 24 * H]
    assert len(hz.hours) == 36


def test_horizon_buy_price_per_hour():
    prices = {START + i * H: 1.0 for i in range(36)}
    hz = build_horizon(NOW, UserConfig(), TZ, prices, {}, {}, {}, 0,
                       buy=lambda t, spot: spot * 2 + t.hour / 100)
    assert hz.hours[0].buy == 2.09 and hz.hours[0].cost(0.5) == 2.09
    hz = build_horizon(NOW, UserConfig(), TZ, prices, {}, {}, {}, 0)
    assert hz.hours[0].buy is None and hz.hours[0].cost(0.5) == 1.5


def test_horizon_stops_without_any_price():
    prices = {START + i * H: 1.0 for i in range(5)}
    hz = build_horizon(NOW, UserConfig(), TZ, prices, {}, {}, {}, 0)
    assert len(hz.hours) == 5       # nothing a day earlier to estimate from: stop


def test_horizon_solar_and_load_sources():
    prices = {START + i * H: 1.0 for i in range(36)}
    cfg = UserConfig(solar_factor=0.5, default_daily_kwh=24)
    hz = build_horizon(NOW, cfg, TZ, prices, {START: 2.0}, {}, {}, 0)
    assert hz.hours[0].pv == 1.0 and hz.solar_source == "open-meteo"
    assert hz.hours[0].load == 1.0 and hz.load_source == "standard"
    hz = build_horizon(NOW, cfg, TZ, prices, {}, {10: 3.0}, {10: 0.8}, 5)
    assert hz.hours[0].pv == 0.8 and hz.hours[0].load == 3.0     # local hour 10
    assert hz.solar_source == "profil" and hz.load_source == "profil"
    assert hz.hours[1].load == 1.0                               # hour without a profile


def test_open_meteo_value_belongs_to_the_preceding_hour():
    payload = {"hourly": {"time": ["2026-12-03T11:00", "2026-12-03T12:00"],
                          "global_tilted_irradiance": [500.0, None]}}
    out = parse_plane(payload, Plane(kwp=4.0))
    assert list(out) == [datetime(2026, 12, 3, 10, tzinfo=timezone.utc)]
    assert abs(out[datetime(2026, 12, 3, 10, tzinfo=timezone.utc)] - 0.5 * 4.0 * 0.85) < 1e-9


def test_solar_sums_planes_and_backs_off_on_429():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) > 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"hourly": {"time": ["2026-12-03T12:00"],
                                                    "global_tilted_irradiance": [1000.0]}})

    svc = SolarForecast(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    cfg = UserConfig(latitude=55.4, longitude=10.4)
    t0 = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
    asyncio.run(svc.refresh(cfg, t0))
    assert len(calls) == 2                                       # one call per plane
    assert {c.url.params["azimuth"] for c in calls} == {"-90", "0"}
    assert abs(svc.kwh[datetime(2026, 12, 3, 11, tzinfo=timezone.utc)] - 6.0 * 0.85) < 1e-9
    asyncio.run(svc.refresh(cfg, t0 + timedelta(minutes=30)))   # cached
    assert len(calls) == 2
    asyncio.run(svc.refresh(cfg, t0 + timedelta(hours=2)))
    assert "for mange" in svc.error and svc.kwh                  # keeps the old forecast
    asyncio.run(svc.refresh(cfg, t0 + timedelta(hours=2, minutes=10)))
    assert len(calls) == 3                                       # backing off
    asyncio.run(svc.refresh(UserConfig(), t0))                   # no location: no calls
    assert len(calls) == 3 and svc.kwh == {}


def test_profile_is_median_per_local_hour(tmp_path):
    st = Store(tmp_path / "t.db")
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    for day, load in enumerate([1000, 1200, 9000, 1100]):       # one car night
        t = datetime(2026, 12, 5 + day, 1, tzinfo=timezone.utc)  # 02 local
        for _ in range(12):
            st.add_sample(t, load, 0)
    t = datetime(2026, 12, 9, 5, tzinfo=timezone.utc)
    for _ in range(3):                                           # too few samples
        st.add_sample(t, 5000, 0)
    load_p, pv_p, days = st.profile(TZ, now)
    assert load_p == {2: 1.15} and pv_p == {2: 0.0} and days == 4
