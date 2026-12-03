from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import UserConfig, Window
from app.inverter import State
from app.scheduler import (
    Latches,
    Override,
    decide,
    fuse_overload,
    update_latches,
    window_state,
)

TZ = ZoneInfo("Europe/Copenhagen")
# Thursday 2026-12-03
NOW = datetime(2026, 12, 3, 3, 0, tzinfo=TZ)


def cfg(**kw):
    return UserConfig(**kw)


def d(now=NOW, c=None, soc=50, override=None, price=None, latches=None, overload=False):
    return decide(now, c or cfg(), soc, override, price, latches or Latches(), overload)[0]


def test_default_is_normal():
    r = d()
    assert r.state is State.NORMAL and r.source == "standard"


def test_window_simple_and_weekday():
    c = cfg(windows=[Window(days=[3], start="02:00", end="05:00", state="CHARGE")])
    assert window_state(NOW, c)[0] is State.CHARGE
    assert window_state(NOW.replace(hour=5), c) is None  # end is exclusive
    assert window_state(NOW + timedelta(days=1), c) is None  # Friday


def test_window_across_midnight_belongs_to_start_day():
    c = cfg(windows=[Window(days=[2], start="22:00", end="06:00", state="HOLD")])  # Wednesday night
    assert window_state(NOW, c)[0] is State.HOLD             # Thursday 03:00
    assert window_state(NOW.replace(hour=23), c) is None     # Thursday 23:00 (not a Thursday window)


def test_override_beats_everything_until_it_expires():
    c = cfg(windows=[Window(start="00:00", end="23:59", state="HOLD")])
    ov = Override(State.CHARGE, NOW + timedelta(hours=1))
    assert d(c=c, override=ov).source == "manuel"
    assert d(now=NOW + timedelta(hours=2), c=c, override=ov).source == "tidsvindue"


def test_price_auto_and_suggest_only():
    price = (State.CHARGE, "billigste blok")
    r = d(c=cfg(price_auto=True, price_suggest_only=False), price=price)
    assert r.state is State.CHARGE and r.source == "plan"
    r = d(c=cfg(price_auto=True, price_suggest_only=True), price=price)
    assert r.state is State.NORMAL and r.suggestion == price


def test_price_without_data_falls_back_to_windows():
    c = cfg(price_auto=True, price_suggest_only=False,
            windows=[Window(start="02:00", end="05:00", state="CHARGE")])
    assert d(c=c, price=None).source == "tidsvindue"


def test_charge_ceiling_applies_even_to_manual():
    r = d(soc=92, override=Override(State.CHARGE, None))
    assert r.state is State.HOLD and r.source == "soc-loft"


def test_unknown_soc_blocks_automatic_charging_only():
    c = cfg(windows=[Window(start="02:00", end="05:00", state="CHARGE")])
    assert d(c=c, soc=None).source == "soc-ukendt"
    assert d(soc=None, override=Override(State.CHARGE, None)).state is State.CHARGE


def test_reserve_blocks_automatic_discharge_but_not_manual():
    r = d(soc=18)
    assert r.state is State.HOLD and r.source == "soc-reserve"
    assert d(soc=18, override=Override(State.NORMAL, None)).state is State.NORMAL


def test_hysteresis():
    c = cfg(charge_stop_soc=90, reserve_soc=20, soc_hysteresis=5)
    lat = update_latches(Latches(), 90, c)
    assert lat.full
    assert update_latches(lat, 87, c).full          # still latched
    assert not update_latches(lat, 85, c).full      # released
    lat = update_latches(Latches(), 20, c)
    assert lat.reserve
    assert update_latches(lat, 23, c).reserve
    assert not update_latches(lat, 25, c).reserve
    assert update_latches(lat, None, c) == lat      # unknown SOC keeps the latch


def test_fuse_guard_stops_charging_even_manual():
    r = d(override=Override(State.CHARGE, None), overload=True)
    assert r.state is State.HOLD and r.source == "sikring"
    c = cfg(price_auto=True, price_suggest_only=False)
    assert d(c=c, price=(State.CHARGE, "billig"), overload=True).source == "sikring"
    assert d(c=c, price=(State.NORMAL, "dyr"), overload=True).state is State.NORMAL


def test_fuse_overload_estimate():
    c = cfg(max_grid_import_kw=13.0, battery_power_kw=4.0)
    car_night = {"load_w": 11000, "pv_w": 0, "grid_import_w": 11000}
    assert fuse_overload(car_night, c, charging=False)          # 11 + 4 kW > 13 kW
    assert not fuse_overload({"load_w": 2000, "pv_w": 0}, c, charging=False)
    assert fuse_overload({"grid_import_w": 13500}, c, charging=True)
    assert not fuse_overload({"grid_import_w": 9000, "load_w": 5000}, c, charging=True)
    assert not fuse_overload(car_night, cfg(max_grid_import_kw=None), charging=False)
    assert not fuse_overload(None, c, charging=False)
