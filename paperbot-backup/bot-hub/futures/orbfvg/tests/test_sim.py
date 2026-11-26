import pytest

from orbfvg.config import Params, instrument
from orbfvg.sim import simulate
from orbfvg.strategy import evaluate
from tests.fixtures import long_setup_day

QQQ = instrument("QQQ")
NOCOST = instrument("QQQ").__class__("X", tick=0.01, point_value=1.0)
P1 = Params(breakout_tf=1)
# Long setup: entry 100.10, stop 99.99, risk 0.11, target 2R = 100.32, signal bar 18.


def run(b, p=P1, inst=NOCOST, mult=1.0):
    day = b.build()
    d = evaluate(day, p, inst)
    assert d.status == "setup"
    return simulate(day, d.setup, p, inst, mult)


def test_touch_does_not_fill_through_does():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.20, 100.25, 100.10, 100.15)       # touches 100.10 only
    assert run(b) is None or run(b).entry_time != "09:49"
    b.bar(20, 100.15, 100.16, 100.09, 100.12)       # trades through at 09:50
    t = run(b)
    assert t.entry_time == "09:50" and t.entry == pytest.approx(100.10)


def test_target_hit():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.16, 100.09, 100.12)       # fill
    b.bar(21, 100.20, 100.40, 100.18, 100.35)       # high 100.40 > target 100.32
    t = run(b)
    assert t.exit_reason == "target" and t.exit == pytest.approx(100.32)
    assert t.gross_r == pytest.approx(2.0)


def test_target_not_credited_on_limit_fill_bar():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.50, 100.09, 100.40)       # fill bar also spikes past target
    t = run(b)
    assert t.exit_reason != "target" or t.exit_time != "09:49"


def test_same_bar_stop_and_target_assumes_stop():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.16, 100.09, 100.12)
    b.bar(20, 100.15, 100.50, 99.90, 100.20)        # spans both stop and target
    t = run(b)
    assert t.exit_reason == "stop" and t.exit == pytest.approx(99.99)
    assert t.gross_r == pytest.approx(-1.0)


def test_gap_past_stop_fills_at_open():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.16, 100.09, 100.12)
    b.bar(20, 99.80, 99.85, 99.70, 99.75)           # opens below the 99.99 stop
    t = run(b)
    assert t.exit_reason == "stop_gap" and t.exit == pytest.approx(99.80)
    assert t.gross_r < -1.0


def test_flat_exit_at_flat_by_bar_close():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.16, 100.09, 100.12)
    b.bar(119, 100.21, 100.22, 100.18, 100.21)      # 11:29 bar
    t = run(b)
    assert t.exit_reason == "flat" and t.exit_time == "11:29"
    assert t.exit == pytest.approx(100.21)


def test_limit_expires():
    b = long_setup_day().flat_from(19, 100.30)      # never comes back to 100.10
    assert run(b) is None


def test_market_entry_next_open():
    b = long_setup_day().flat_from(19, 100.66)
    b.bar(19, 100.66, 100.70, 100.60, 100.68)
    t = run(b, P1.with_(entry_mode="market"))
    assert t.entry_time == "09:49" and t.entry == pytest.approx(100.66)
    assert t.risk == pytest.approx(0.67)            # from the actual fill to the stop


def test_costs_charged_both_sides():
    b = long_setup_day().flat_from(19, 100.20)
    b.bar(19, 100.15, 100.16, 100.09, 100.12)
    b.bar(21, 100.20, 100.40, 100.18, 100.35)
    t1 = run(b, inst=QQQ, mult=1.0)
    t2 = run(b, inst=QQQ, mult=2.0)
    per_side = lambda px: 0.01 + 1e-4 * px
    expected = (per_side(100.10) + per_side(100.32)) / 0.11
    assert t1.cost_r == pytest.approx(expected)
    assert t2.cost_r == pytest.approx(2 * expected)
    assert t1.net_r == pytest.approx(2.0 - expected)


def test_instrument_costs():
    assert instrument("QQQ").cost_per_side(400) == pytest.approx(0.05)
    assert instrument("NQ").cost_per_side(20000) == pytest.approx(0.25 + 2.50 / 20)
    assert instrument("MNQ", commission=0.5).cost_per_side(20000, 2.0) == pytest.approx(0.5 + 0.25)
