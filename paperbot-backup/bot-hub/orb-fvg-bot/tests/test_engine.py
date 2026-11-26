from datetime import datetime, timedelta

import pytest

from orbfvg.config import Config
from orbfvg.engine import Engine, Bar, NY

D = datetime(2026, 11, 2, 9, 30, tzinfo=NY)


def mk(i, o, h, l, c, day=D):
    return Bar(day + timedelta(minutes=i), o, h, l, c, 100)


def opening_range(day=D):
    # 15 quiet bars between 20000 and 20020
    bars = []
    for i in range(15):
        o = 20005 + (i % 3)
        bars.append(mk(i, o, 20020 if i == 3 else o + 4, 20000 if i == 7 else o - 4, o + 1, day))
    return bars


def run(cfg, bars):
    e = Engine(cfg)
    for b in bars:
        e.on_bar(b)
    return e


def long_setup(after):
    """breakout close at 9:45, then displacement FVG, then `after` bars."""
    return opening_range() + [
        mk(15, 20018, 20024, 20017, 20023),   # closes above OR high 20020 -> breakout (b1)
        mk(16, 20023, 20045, 20010, 20044),   # displacement (b2); wick back so 14/15/16 isn't a gap
        mk(17, 20044, 20050, 20030, 20048),   # b3: low 20030 > b1 high 20024 -> FVG
    ] + after


def test_or_and_long_target_1r():
    cfg = Config(slippage_ticks=0, commission_per_side=0, extended_if_risk_under=0)
    # entry 20048, stop = b1.l 20017 - 0.5 = 20016.5, risk 31.5 -> 1R target 20079.5
    e = run(cfg, long_setup([mk(18, 20048, 20060, 20040, 20058), mk(19, 20058, 20080, 20055, 20079)]))
    assert e.or_high == 20020 and e.or_low == 20000
    assert len(e.trades) == 1
    t = e.trades[0]
    assert t.side == "long" and t.reason == "target"
    assert t.entry == 20048 and t.stop == 20016.5 and t.exit == 20079.5
    assert t.r_multiple == pytest.approx(1.0)
    assert t.pnl_usd == pytest.approx(31.5 * 2)  # MNQ $2/pt


def test_2r_when_stop_tight():
    cfg = Config(slippage_ticks=0, commission_per_side=0, stop_buffer_ticks=0)
    bars = opening_range() + [
        mk(15, 20018, 20024, 20019, 20023),
        mk(16, 20023, 20045, 20010, 20044),
        mk(17, 20044, 20046, 20030, 20040),   # entry 20040, stop 20019 -> risk 21 < 30 -> 2R = 20082
        mk(18, 20040, 20083, 20039, 20080),
    ]
    t = run(cfg, bars).trades[0]
    assert t.r_target == 2.0 and t.reason == "target" and t.exit == 20082


def test_wick_through_is_not_a_breakout():
    cfg = Config()
    bars = opening_range() + [
        mk(15, 20015, 20030, 20014, 20019),   # wicks above, closes inside
        mk(16, 20019, 20045, 20018, 20044),
        mk(17, 20044, 20050, 20035, 20048),   # gap exists but breakout came on bar 16 close
    ]
    e = run(cfg, bars)
    # breakout registered on bar 16 (close 20044) -> b1 is bar 15 (idx >= bo_idx-2): allowed;
    # what must NOT happen is a breakout on bar 15's wick alone
    assert e.bo_idx != 15 or e.bo_dir == 0


def test_stop_wins_when_bar_hits_both():
    cfg = Config(slippage_ticks=0, commission_per_side=0, extended_if_risk_under=0)
    e = run(cfg, long_setup([mk(18, 20048, 20100, 20000, 20050)]))
    t = e.trades[0]
    assert t.reason == "stop" and t.r_multiple == pytest.approx(-1.0)


def test_no_trade_after_cutoff_and_flatten():
    cfg = Config(slippage_ticks=0, commission_per_side=0, entry_cutoff="09:46")
    e = run(cfg, long_setup([]))
    assert e.position is None and not e.trades     # FVG completed at 09:47 > cutoff

    cfg = Config(slippage_ticks=0, commission_per_side=0, flatten_time="09:50")
    e = run(cfg, long_setup([mk(18, 20048, 20050, 20045, 20049), mk(20, 20049, 20050, 20046, 20047)]))
    assert e.trades[0].reason == "flatten"


def test_retrace_entry_fills_at_gap_top():
    cfg = Config(slippage_ticks=0, commission_per_side=0, entry_mode="retrace", extended_if_risk_under=0)
    e = run(cfg, long_setup([mk(18, 20048, 20052, 20029, 20035), mk(19, 20035, 20100, 20034, 20090)]))
    t = e.trades[0]
    assert t.entry == 20030 and t.reason == "target"


def test_short_side_mirror():
    cfg = Config(slippage_ticks=0, commission_per_side=0, extended_if_risk_under=0)
    bars = opening_range() + [
        mk(15, 20002, 20003, 19996, 19997),   # close below OR low 20000
        mk(16, 19997, 20010, 19975, 19976),
        mk(17, 19976, 19990, 19970, 19972),   # b3 high 19990 < b1 low 19996 -> bearish FVG
        mk(18, 19972, 19975, 19940, 19945),
    ]
    t = run(cfg, bars).trades[0]
    # stop = 20003 + .5 = 20003.5, risk 31.5, target 19940.5
    assert t.side == "short" and t.reason == "target" and t.exit == 19940.5


def test_daily_limits_stop_after_win():
    cfg = Config(slippage_ticks=0, commission_per_side=0, extended_if_risk_under=0)
    e = run(cfg, long_setup([mk(18, 20048, 20080, 20047, 20079),
                             mk(19, 20079, 20081, 20060, 20065),   # back... not inside OR, no new setup
                             ]))
    assert len(e.trades) == 1 and e.won_today and not e._can_trade(D + timedelta(minutes=21))


def test_new_day_resets():
    cfg = Config(slippage_ticks=0, commission_per_side=0, extended_if_risk_under=0)
    d2 = D + timedelta(days=1)
    bars = long_setup([mk(18, 20048, 20080, 20047, 20079)]) + opening_range(d2)
    e = run(cfg, bars)
    assert e.trades_today == 0 and e.prior_close == 20079 and e.day == d2.date()
