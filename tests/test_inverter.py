import asyncio
from zoneinfo import ZoneInfo

import pytest

from app.inverter import (FULL_DAY, REG_AC_CHARGE, REG_BF1_ENABLE, Inverter, State,
                          decode_time, encode_time, fmt_time, is_safety_write, plan_writes,
                          state_from_regs)
from app.modbus import SimTransport
from app.store import Store

TZ = ZoneInfo("Europe/Copenhagen")


# --- time encoding ---------------------------------------------------------------
@pytest.mark.parametrize("h,m,word", [(0, 0, 0), (1, 0, 256), (6, 30, 1566),
                                      (17, 0, 4352), (23, 59, 5947)])
def test_time_encoding(h, m, word):
    assert encode_time(h, m) == word
    assert decode_time(word) == (h, m)


def test_full_day_and_format():
    assert FULL_DAY == (0, 5947)
    assert fmt_time(5947) == "23:59"
    with pytest.raises(ValueError):
        encode_time(24, 0)


# --- state machine ---------------------------------------------------------------
def test_state_from_regs():
    assert state_from_regs(0, 0) is State.NORMAL
    assert state_from_regs(1, 0) is State.HOLD
    assert state_from_regs(1, 1) is State.CHARGE
    assert state_from_regs(0, 1) is None


@pytest.mark.parametrize("current,target,expected", [
    # leaving CHARGE: AC charge off first, then the window
    ((1, 1), State.NORMAL, [(REG_AC_CHARGE, 0), (REG_BF1_ENABLE, 0)]),
    ((1, 1), State.HOLD, [(REG_AC_CHARGE, 0)]),
    # entering CHARGE: window first, then AC charge
    ((0, 0), State.CHARGE, [(REG_BF1_ENABLE, 1), (REG_AC_CHARGE, 1)]),
    ((1, 0), State.CHARGE, [(REG_AC_CHARGE, 1)]),
    ((0, 0), State.HOLD, [(REG_BF1_ENABLE, 1)]),
    ((1, 0), State.NORMAL, [(REG_BF1_ENABLE, 0)]),
    # already there
    ((0, 0), State.NORMAL, []),
    ((1, 1), State.CHARGE, []),
    # odd combination (AC on, window off)
    ((0, 1), State.NORMAL, [(REG_AC_CHARGE, 0)]),
    ((0, 1), State.CHARGE, [(REG_BF1_ENABLE, 1)]),
])
def test_plan_writes(current, target, expected):
    assert plan_writes(*current, target) == expected


def test_every_transition_turns_ac_off_before_window_and_on_after():
    for en in (0, 1):
        for ac in (0, 1):
            for target in State:
                writes = plan_writes(en, ac, target)
                regs = [r for r, _ in writes]
                if (REG_AC_CHARGE, 0) in writes and REG_BF1_ENABLE in regs:
                    assert regs.index(REG_AC_CHARGE) < regs.index(REG_BF1_ENABLE)
                if (REG_AC_CHARGE, 1) in writes and REG_BF1_ENABLE in regs:
                    assert regs.index(REG_BF1_ENABLE) < regs.index(REG_AC_CHARGE)


def test_safety_write():
    assert is_safety_write(REG_AC_CHARGE, 0)
    assert not is_safety_write(REG_AC_CHARGE, 1)
    assert not is_safety_write(REG_BF1_ENABLE, 0)


# --- inverter against the simulator ---------------------------------------------
def make(tmp_path, dry_run=False, budget=12):
    sim = SimTransport()
    store = Store(tmp_path / "t.db")
    inv = Inverter(sim, store, TZ, lambda: budget, dry_run=dry_run, settle_seconds=0)
    return sim, store, inv


def run(coro):
    return asyncio.run(coro)


def test_set_state_writes_in_order(tmp_path):
    sim, store, inv = make(tmp_path)
    assert run(inv.set_state(State.CHARGE, "test")).ok
    assert sim.writes == [(1102, 1), (1092, 1)]
    assert run(inv.read_state()).state is State.CHARGE
    assert run(inv.set_state(State.NORMAL, "test")).ok
    assert sim.writes[2:] == [(1092, 0), (1102, 0)]
    assert inv.budget_used() == 4


def test_dry_run_writes_nothing_but_reports_target(tmp_path):
    sim, store, inv = make(tmp_path, dry_run=True)
    assert run(inv.set_state(State.CHARGE, "test")).ok
    assert sim.writes == []
    assert run(inv.read_state()).state is State.CHARGE  # shadow overlay
    kinds = [r["kind"] for r in store.recent()]
    assert kinds.count("dry-write") == 2
    assert inv.budget_used() == 2  # dry runs rehearse the budget too


def test_budget_blocks_but_never_blocks_stopping_grid_charge(tmp_path):
    sim, store, inv = make(tmp_path, budget=2)
    assert run(inv.set_state(State.CHARGE, "test")).ok   # uses the 2 writes
    res = run(inv.set_state(State.NORMAL, "test"))
    # AC charge off still goes through; the window write is blocked
    assert sim.writes[-1] == (1092, 0)
    assert not res.ok and "budget" in res.message
    assert run(inv.read_state()).state is State.HOLD
    assert run(inv.set_state(State.CHARGE, "test")).ok is False


def test_reverted_write_is_detected(tmp_path):
    sim, store, inv = make(tmp_path)
    sim.revert[1102] = 0  # something (cloud) keeps resetting it
    res = run(inv.set_state(State.HOLD, "test"))
    assert not res.ok and "rullede tilbage" in res.message


def test_failed_first_write_aborts_sequence(tmp_path):
    sim, store, inv = make(tmp_path)
    sim.revert[1102] = 0
    run(inv.set_state(State.CHARGE, "test"))
    assert sim.writes == [(1102, 1)]  # never switched AC charge on


def test_full_day_window(tmp_path):
    sim, store, inv = make(tmp_path)
    sim.holding.update({1100: 256, 1101: 4352, 1102: 1})
    st = run(inv.read_state())
    assert not st.window_covers_full_day and st.warnings
    res = run(inv.set_full_day_window())
    assert res.ok
    assert sim.holding[1100] == 0 and sim.holding[1101] == 5947 and sim.holding[1102] == 1
    assert run(inv.read_state()).window_covers_full_day


def test_read_live(tmp_path):
    sim, store, inv = make(tmp_path)
    live = run(inv.read_live())
    assert 50 <= live["soc"] <= 55  # the simulator discharges a little per read in NORMAL
    assert live["pv_w"] == 1200 and live["load_w"] == 650
    assert live["battery_v"] == 201.6
