import pytest

from orbfvg.config import Params, instrument
from orbfvg.strategy import Context, evaluate, opening_range, atr_at
from tests.fixtures import DayBuilder, long_setup_day

QQQ = instrument("QQQ")
P1 = Params(breakout_tf=1)


def test_opening_range_high_low():
    b = DayBuilder()
    b.bar(3, 100, 100.40, 99.90, 100.1)
    b.bar(14, 100, 100.10, 99.50, 100.0)
    b.bar(15, 100, 101.00, 99.00, 100.0)      # 09:45 is outside the 15-min range
    hi, lo, end = opening_range(b.build(), 15)
    assert (hi, lo, end) == (100.40, 99.50, 15)


def test_waiting_until_range_complete():
    day = DayBuilder().build()
    assert evaluate(day.upto(10), Params(), QQQ).status == "waiting"
    assert evaluate(day.upto(15), Params(), QQQ).status == "waiting"   # no breakout yet


def test_wick_through_is_not_a_breakout():
    b = DayBuilder()
    b.bar(16, 100.0, 100.50, 99.98, 100.04)   # wick above 100.05, close inside
    d = evaluate(b.build(), P1, QQQ)
    assert d.status == "no_breakout"


def test_close_outside_is_a_breakout_and_long_setup():
    d = evaluate(long_setup_day().build(), P1, QQQ)
    assert d.status == "setup"
    s = d.setup
    assert s.direction == 1 and s.breakout_idx == 16
    assert (s.c1, s.signal_idx) == (16, 18)
    assert s.entry == pytest.approx(100.10)
    assert s.stop == pytest.approx(99.99)          # c1 low minus 1 tick
    assert s.risk == pytest.approx(0.11)
    assert s.r_mult == 2.0                         # 0.11% < 0.12% small-stop threshold
    assert s.expires_idx == 28


def test_five_minute_breakout_needs_bucket_close():
    b = long_setup_day()
    d = evaluate(b.build(), Params(breakout_tf=5), QQQ)
    assert d.status == "no_breakout"               # bar 19 (09:49) closes back at 100.00
    b.bar(19, 100.6, 100.7, 100.5, 100.6)          # now the 09:45-09:49 bar closes above
    d = evaluate(b.build(), Params(breakout_tf=5), QQQ)
    assert d.status == "setup" and d.setup.breakout_idx == 19
    assert d.setup.c1 == 16                        # gap formed inside the 5-min breakout candle
    assert d.setup.signal_idx == 19                # ...but is acted on at that candle's close
    # A close above at 09:47 (not a 5-min close) alone isn't enough
    b2 = DayBuilder()
    b2.bar(17, 100, 100.5, 100, 100.4)
    assert evaluate(b2.build(), Params(breakout_tf=5), QQQ).status == "no_breakout"


def test_small_displacement_rejected():
    b = long_setup_day()
    b.bar(17, 100.10, 100.32, 100.08, 100.15)      # body 0.05 < 1.0 x ATR
    b.bar(18, 100.15, 100.30, 100.12, 100.2)       # still gaps over c1 high 100.10
    d = evaluate(b.build(), P1, QQQ)
    assert d.status == "no_fvg"
    # ...but passes with a lower displacement threshold
    assert evaluate(b.build(), P1.with_(disp_atr=0.3), QQQ).status == "setup"


def test_bearish_c2_does_not_make_a_long_gap():
    b = long_setup_day()
    b.bar(17, 100.60, 100.62, 100.08, 100.10)      # big body, but bearish
    assert evaluate(b.build(), P1, QQQ).status == "no_fvg"


def test_fvg_must_form_within_window():
    b = DayBuilder()
    b.bar(16, 100.02, 100.10, 100.00, 100.08)      # breakout at 16
    i = 16 + 12                                    # gap forms 12 bars later (window 10)
    b.bar(i, 100.02, 100.10, 100.00, 100.08)
    b.bar(i + 1, 100.10, 100.62, 100.08, 100.60)
    b.bar(i + 2, 100.55, 100.70, 100.30, 100.65)
    assert evaluate(b.build(), P1, QQQ).status == "no_fvg"
    assert evaluate(b.build(), P1.with_(fvg_window=20), QQQ).status == "setup"


def test_short_mirror():
    b = DayBuilder()
    b.bar(16, 99.98, 100.00, 99.90, 99.92)         # closes below 99.95
    b.bar(17, 99.90, 99.92, 99.38, 99.40)          # big bear body
    b.bar(18, 99.45, 99.70, 99.30, 99.35)          # high 99.70 < c1 low 99.90
    s = evaluate(b.build(), P1, QQQ).setup
    assert s.direction == -1
    assert s.entry == pytest.approx(99.90) and s.stop == pytest.approx(100.01)


def test_target_rules():
    day = long_setup_day().build()
    assert evaluate(day, P1.with_(target="1R"), QQQ).setup.r_mult == 1.0
    assert evaluate(day, P1.with_(target="1.5R"), QQQ).setup.r_mult == 1.5
    assert evaluate(day, P1.with_(small_stop_pct=0.08), QQQ).setup.r_mult == 1.0  # 0.11% not small


def test_market_mode_reference_entry():
    s = evaluate(long_setup_day().build(), P1.with_(entry_mode="market"), QQQ).setup
    assert s.mode == "market" and s.entry == pytest.approx(100.65)


def test_last_entry_blocks_late_breakouts():
    b = DayBuilder()
    i = 90                                          # 11:00
    b.bar(i, 100.02, 100.10, 100.00, 100.08)
    assert evaluate(b.build(), P1, QQQ).status == "no_breakout"


def test_bias_filter():
    day = long_setup_day().build()
    assert evaluate(day, P1.with_(bias="prior_close"), QQQ, Context(prior_close=101)).status == "bias_filter"
    assert evaluate(day, P1.with_(bias="prior_close"), QQQ, Context(prior_close=99)).status == "setup"
    assert evaluate(day, P1.with_(bias="sma20"), QQQ, Context()).status == "bias_no_history"


def test_chop_filter():
    day = long_setup_day().build()                  # OR width 0.10%
    p = P1.with_(chop_band=(20, 80))
    narrow_hist = tuple([0.5] * 20)                 # today is the narrowest -> 0th pct
    assert evaluate(day, p, QQQ, Context(or_width_hist=narrow_hist)).status == "chop_filter"
    mixed = tuple([0.05] * 10 + [0.5] * 10)         # today at 50th pct
    assert evaluate(day, p, QQQ, Context(or_width_hist=mixed)).status == "setup"
    assert evaluate(day, p, QQQ, Context(or_width_hist=mixed[:5])).status == "chop_no_history"


def test_atr_simple():
    day = DayBuilder().build()
    assert atr_at(day, 20) == pytest.approx(0.10)
