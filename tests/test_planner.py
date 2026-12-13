"""Planner scenarios. Hours are local 00..23 for readability (UTC offset is irrelevant here)."""
from datetime import datetime, timedelta, timezone

from app.inverter import State
from app.planner import Battery, Hour, plan, simulate

T0 = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
BAT = Battery(capacity=7.5, charge_power=4.0, discharge_power=4.0, reserve=20, charge_stop=90)

# Winter-ish price curve: cheap night, morning peak, evening peak.
WINTER = [1.2, 1.1, 1.0, 1.0, 1.1, 1.4, 2.0, 2.8, 2.6, 2.0, 1.8, 1.7,
          1.6, 1.6, 1.7, 2.0, 2.6, 3.4, 3.6, 3.2, 2.4, 1.9, 1.6, 1.4]


def day(prices, pv=None, load=1.2):
    pv = pv or [0.0] * 24
    return [Hour(T0 + timedelta(hours=i), p, pv[i], load) for i, p in enumerate(prices)]


def states(p):
    return [x.state for x in p]


def idx(p, state):
    return [i for i, x in enumerate(p) if x.state is state]


def sunny(peak_kwh):
    """Bell-shaped solar 06-18 peaking at 12."""
    return [max(0.0, peak_kwh * (1 - abs(i - 12) / 6)) for i in range(24)]


# --- winter: no sun ----------------------------------------------------------------
def test_winter_charges_in_cheap_hours_and_discharges_in_peaks():
    p = plan(day(WINTER), BAT, soc0=20, addon=0.5)
    charge, normal = idx(p, State.CHARGE), idx(p, State.NORMAL)
    assert set(charge) & {2, 3}                                # cheapest night hours
    # Charging only where it is clearly cheaper than the peaks it serves: night, and the
    # sunless midday dip before the evening peak (a second cycle pays with 40 kWh/day).
    assert all(WINTER[i] <= 1.6 for i in charge)
    assert not set(charge) & set(range(18, 24))                # never the tail of the horizon
    assert {17, 18} <= set(normal)                             # battery used in the worst peak
    assert not set(normal) & set(range(0, 6))                  # never discharge at night
    assert all(x.soc >= BAT.reserve - 1e-6 for x in p)         # reserve respected
    assert max(x.soc for x in p) <= BAT.charge_stop + 1e-6     # grid charge cap respected


def test_no_charging_when_spread_does_not_cover_losses():
    flat = [2.0 + 0.05 * (i % 2) for i in range(24)]
    p = plan(day(flat), BAT, soc0=20, addon=0.5, min_gain=0.3)
    assert not idx(p, State.CHARGE)


def test_night_is_hold_so_the_car_does_not_drain_the_battery():
    load = [1.2] * 24
    load[1] = load[2] = load[3] = 11.0   # car charging 01-04
    hours = [Hour(T0 + timedelta(hours=i), WINTER[i], 0.0, load[i]) for i in range(24)]
    p = plan(hours, BAT, soc0=80, addon=0.5)
    assert all(p[i].state is not State.NORMAL for i in (1, 2, 3))


# --- the owner's solar rules -----------------------------------------------------------
def test_solar_surplus_hours_are_always_normal():
    p = plan(day(WINTER, pv=sunny(4.0)), BAT, soc0=50, addon=0.5)
    for x in p:
        if x.hour.pv >= x.hour.load:
            assert x.state is State.NORMAL


def test_no_grid_charging_before_a_day_whose_sun_fills_the_battery():
    # Big solar surplus (~20 kWh) easily fills 7.5 kWh: buying night power would only
    # push free solar out to the grid.
    p = plan(day(WINTER, pv=sunny(4.0)), BAT, soc0=40, addon=0.5)
    sun_start = next(i for i, x in enumerate(p) if x.hour.pv >= x.hour.load)
    assert not [i for i in idx(p, State.CHARGE) if i < sun_start] or \
        _charged_only_for_morning(p, sun_start)


def _charged_only_for_morning(p, sun_start):
    """Charging before sunrise is allowed only to cover the morning peak before the sun."""
    morning_use = sum(x.hour.load for x in p[:sun_start] if x.state is State.NORMAL)
    charged = sum(x.grid_in - x.hour.load for x in p[:sun_start] if x.state is State.CHARGE)
    return charged <= morning_use / 0.9 + 0.5


def test_sunny_day_with_cheap_night_still_no_export_wasted():
    pv = sunny(4.0)
    p = plan(day(WINTER, pv=pv), BAT, soc0=40, addon=0.5)
    exported = sum(x.grid_out for x in p)
    surplus = sum(max(0.0, h - 1.2) for h in pv)
    # whatever is exported is only what didn't fit in the battery
    assert exported <= surplus - (BAT.capacity * (100 - 40) / 100) * 0.95 + 1.0


def test_no_grid_charging_in_hours_with_solar_surplus():
    cheap_noon = list(WINTER)
    cheap_noon[11] = cheap_noon[12] = cheap_noon[13] = -0.2   # even at a negative price
    p = plan(day(cheap_noon, pv=sunny(4.0)), BAT, soc0=20, addon=0.5)
    assert not set(idx(p, State.CHARGE)) & {11, 12, 13}


def test_full_battery_before_sunny_day_is_used_at_night_rather_than_exported():
    # Battery full in the evening, lots of sun tomorrow: use stored solar tonight.
    hours = [Hour(T0 + timedelta(hours=i), 1.5, 0.0, 1.2) for i in range(12)] + \
            [Hour(T0 + timedelta(hours=12 + i), 1.5, 5.0, 1.2) for i in range(8)]
    p = plan(hours, BAT, soc0=100, addon=0.5)
    assert idx(p, State.NORMAL)[:3] == [0, 1, 2]


def test_estimated_hours_are_never_charged():
    hours = [Hour(h.start, h.price, h.pv, h.load, estimated=True) for h in day(WINTER)]
    assert not idx(plan(hours, BAT, soc0=20), State.CHARGE)


def test_unknown_soc_assumes_reserve():
    assert plan(day(WINTER), BAT, soc0=None)[0].soc >= BAT.reserve - 1e-6


# --- simulator physics -------------------------------------------------------------------
def test_simulate_hold_puts_sun_in_battery_first_and_house_buys():
    h = [Hour(T0, 2.0, pv=1.0, load=1.0)]
    s = simulate(h, [State.HOLD], BAT, soc0=50, addon=0)
    assert abs(s.grid_in[0] - (1.0 - 0.0)) < 1e-9     # all PV went to battery, house bought 1 kWh
    s = simulate(h, [State.NORMAL], BAT, soc0=50, addon=0)
    assert s.grid_in[0] == 0 and s.grid_out[0] == 0    # Load First: sun covers the house


def test_simulate_charge_respects_power_and_stop_soc():
    h = [Hour(T0 + timedelta(hours=i), 1.0, 0.0, 0.0) for i in range(5)]
    s = simulate(h, [State.CHARGE] * 5, BAT, soc0=20, addon=0)
    assert abs(s.grid_in[0] - 4.0) < 1e-9               # limited by battery power
    assert abs(s.soc[-1] - 90) < 1e-6                   # stops at charge_stop


def test_peak_tariff_moves_battery_use_to_the_tariff_peak():
    # Flat spot, but the grid tariff makes 17-21 dear: that's where the battery goes.
    buy = [1.6] * 6 + [2.0] * 11 + [3.2] * 4 + [2.0] * 3
    hours = [Hour(T0 + timedelta(hours=i), 1.0, 0.0, 1.2, buy=b) for i, b in enumerate(buy)]
    p = plan(hours, BAT, soc0=60, addon=0.5)
    assert {17, 18, 19, 20} <= set(idx(p, State.NORMAL))
    assert not set(idx(p, State.NORMAL)) & set(range(0, 6))


def test_charge_and_discharge_power_are_separate():
    from app.planner import simulate
    slow_in = Battery(capacity=10, charge_power=2.0, discharge_power=5.0, reserve=0, charge_stop=100)
    night = [Hour(start=T0 + timedelta(hours=i), price=1.0, pv=0.0, load=0.0) for i in range(1)]
    sim = simulate(night, [State.CHARGE], slow_in, 0, 0.0)
    assert abs(sim.grid_in[0] - 2.0) < 1e-9            # grid charge limited by charge power
    peak = [Hour(start=T0, price=3.0, pv=0.0, load=6.0)]
    sim = simulate(peak, [State.NORMAL], slow_in, 100, 0.0)
    assert abs(sim.grid_in[0] - 1.0) < 1e-9            # battery covers 5 of 6 kWh


def test_old_single_power_setting_is_migrated():
    from app.config import UserConfig
    c = UserConfig.model_validate({"battery_power_kw": 2.5})
    assert c.charge_power_kw == 2.5 and c.discharge_power_kw == 2.5
    c = UserConfig.model_validate({"battery_power_kw": 2.5, "discharge_power_kw": 4.0})
    assert c.charge_power_kw == 2.5 and c.discharge_power_kw == 4.0
