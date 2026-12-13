"""Solar-aware hourly battery plan.

The plan simulates the battery hour by hour with the inverter's own priorities:

    NORMAL (Load First):        PV -> house -> battery -> grid;  deficit from battery, then grid
    HOLD   (Battery First):     PV -> battery -> house -> grid;  deficit from grid
    CHARGE (Battery First + AC): PV and grid -> battery (grid only up to charge_stop_soc);
                                 house from grid

and picks states greedily to make the plan cheap, under the owner's rules:

  1. An hour with a solar surplus is always NORMAL: sun to the house first, then
     the battery, and only what is left is sold.
  2. Solar that has to be exported is worth nothing in the plan. So charging from the
     grid before a sunny day, which would push free solar out to the grid, never pays,
     and an hour with a solar surplus is never a grid-charging hour.
  3. The battery's energy goes to the most expensive deficit hours first; everything
     else HOLDs. Cheap night hours (car charging) therefore don't drain the battery.
  4. Grid charging is added hour by hour, cheapest first, only while each hour makes
     the plan at least `min_gain` kr cheaper after round-trip losses.

Energy left in the battery at the end of the horizon is valued at the horizon's median
buy price, so the plan does not dump the battery in its last hours; and no grid charging
is planned in the last TAIL_HOURS, which are re-planned with more prices before they come.

With a small battery and a large winter load, two cycles a day are normal: charge at
night for the morning peak, and again in a cheap sunless midday hour for the evening peak.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import median

from .inverter import State

ETA = 0.95          # one-way battery efficiency (round trip ≈ 0.90)
SMOOTH_TOLERANCE = 0.2  # kr a plan may get dearer to save a pair of state changes
TAIL_HOURS = 6      # no grid charging planned this close to the end of the horizon


@dataclass(frozen=True)
class Hour:
    start: datetime          # aware, UTC
    price: float             # spot kr/kWh
    pv: float                # expected solar kWh this hour
    load: float              # expected house consumption kWh this hour
    estimated: bool = False  # price guessed from the same hour a day earlier
    buy: float | None = None # full price of a bought kWh (kr incl. tariffs, tax, VAT);
                             # None = spot + the plan's flat add-on

    def cost(self, addon: float) -> float:
        return self.buy if self.buy is not None else self.price + addon


@dataclass(frozen=True)
class Battery:
    capacity: float          # usable kWh
    charge_power: float      # max kW into the battery (solar or grid)
    discharge_power: float   # max kW out of the battery
    reserve: float           # % never discharged below
    charge_stop: float       # % grid charging stops at


@dataclass(frozen=True)
class Planned:
    hour: Hour
    state: State
    reason: str
    soc: float               # % at the end of the hour
    grid_in: float           # kWh
    grid_out: float          # kWh


@dataclass
class _Sim:
    cost: float
    soc: list[float]
    grid_in: list[float]
    grid_out: list[float]


def simulate(hours: list[Hour], states: list[State], bat: Battery, soc0: float,
             addon: float) -> _Sim:
    cap = bat.capacity
    e_min = cap * bat.reserve / 100
    e_ac = cap * bat.charge_stop / 100
    e = min(max(cap * soc0 / 100, 0.0), cap)
    cost = 0.0
    socs, gin, gout = [], [], []
    for h, s in zip(hours, states, strict=True):
        p = bat.charge_power  # kWh in one hour
        imp = exp = 0.0
        if s is State.NORMAL:
            d = h.pv - h.load
            if d >= 0:
                ch = min(d, p, max(0.0, cap - e) / ETA)
                e += ch * ETA
                exp = d - ch
            else:
                dis = min(-d, bat.discharge_power, max(0.0, e - e_min) * ETA)
                e -= dis / ETA
                imp = -d - dis
        else:
            ch_pv = min(h.pv, p, max(0.0, cap - e) / ETA)
            ch_grid = 0.0
            if s is State.CHARGE:
                ch_grid = min(p - ch_pv, max(0.0, (e_ac - e) / ETA - ch_pv))
            e += (ch_pv + ch_grid) * ETA
            rest = h.pv - ch_pv
            imp = max(0.0, h.load - rest) + ch_grid
            exp = max(0.0, rest - h.load)
        cost += imp * h.cost(addon)           # exported solar is worth 0 by design
        socs.append(100 * e / cap)
        gin.append(imp)
        gout.append(exp)
    terminal = median(h.cost(addon) for h in hours) * ETA if hours else 0.0
    cost -= max(0.0, e - e_min) * terminal
    return _Sim(cost, socs, gin, gout)


def _allocate_discharge(hours, states, bat, soc0, addon) -> tuple[list[State], float]:
    """Turn HOLD deficit hours into NORMAL, most expensive first, while it pays."""
    states = list(states)
    best = simulate(hours, states, bat, soc0, addon).cost
    order = sorted((i for i, h in enumerate(hours) if h.pv < h.load and states[i] is State.HOLD),
                   key=lambda i: (-hours[i].cost(addon), i))
    for i in order:
        states[i] = State.NORMAL
        c = simulate(hours, states, bat, soc0, addon).cost
        if c < best - 1e-6:
            best = c
        else:
            states[i] = State.HOLD
    return states, best


def _smooth(hours, states, bat, soc0, addon) -> list[State]:
    """Remove single-hour HOLD/NORMAL blips when it costs (almost) nothing: fewer writes."""
    states = list(states)
    cost = simulate(hours, states, bat, soc0, addon).cost
    for i in range(1, len(states) - 1):
        a, b, c = states[i - 1], states[i], states[i + 1]
        if a is c and b is not a and {a, b} <= {State.HOLD, State.NORMAL}:
            if hours[i].pv >= hours[i].load:
                continue  # rule 1: a solar-surplus hour stays NORMAL
            trial = states[:i] + [a] + states[i + 1:]
            tc = simulate(hours, trial, bat, soc0, addon).cost
            if tc <= cost + SMOOTH_TOLERANCE:
                states, cost = trial, tc
    return states


def plan(hours: list[Hour], bat: Battery, soc0: float | None, addon: float = 0.5,
         min_gain: float = 0.3) -> list[Planned]:
    if not hours:
        return []
    if soc0 is None:          # unknown SOC: assume the battery is at its reserve
        soc0 = bat.reserve
    base = [State.NORMAL if h.pv >= h.load else State.HOLD for h in hours]
    states, cost = _allocate_discharge(hours, base, bat, soc0, addon)

    charges: set[int] = set()
    # The last TAIL_HOURS are re-planned with more prices before they come; charging
    # there would only chase the end-of-horizon valuation.
    last = len(hours) - TAIL_HOURS
    candidates = sorted((i for i, h in enumerate(hours)
                         if h.pv < h.load and not h.estimated and i < last),
                        key=lambda i: (hours[i].cost(addon), i))
    for i in candidates:
        trial = [State.CHARGE if j in charges | {i} else s for j, s in enumerate(base)]
        t_states, t_cost = _allocate_discharge(hours, trial, bat, soc0, addon)
        if t_cost < cost - min_gain:
            charges.add(i)
            states, cost = t_states, t_cost

    states = _smooth(hours, states, bat, soc0, addon)
    sim = simulate(hours, states, bat, soc0, addon)
    out = []
    for i, (h, s) in enumerate(zip(hours, states, strict=True)):
        out.append(Planned(h, s, _reason(h, s, sim.soc[i - 1] if i else soc0, bat),
                           round(sim.soc[i], 1), round(sim.grid_in[i], 3), round(sim.grid_out[i], 3)))
    return out


def _reason(h: Hour, s: State, soc_before: float, bat: Battery) -> str:
    if s is State.CHARGE:
        return "billig time – netladning betaler sig til dyrere timer"
    if h.pv >= h.load:
        return "solen dækker huset – overskud lader batteriet"
    if s is State.NORMAL:
        return "dyr time – batteriet dækker forbruget"
    if soc_before <= bat.reserve + 0.5:
        return "batteriet er nede på reserven"
    return "batteriet gemmes til dyrere timer"
