from datetime import datetime, timedelta

import pytest

from orbfvg.engine import Bar, NY
from orbfvg.sweep import SweepConfig, SweepEngine

T0 = datetime(2026, 11, 2, 9, 30, tzinfo=NY)


def bars(rows, t0=T0):
    return [Bar(t0 + timedelta(minutes=i), *r, 100) for i, r in enumerate(rows)]


def cfg(**kw):
    base = dict(htf_min=3, ltf_min=1, swing_n=1, pd_required=False, slippage_ticks=0,
                commission_per_side=0, fill_through_ticks=0, stop_buffer_ticks=2,
                displacement_lookback=5, discount_min=0.0, discount_max=1.0)
    base.update(kw)
    return SweepConfig(**base)


def run(c, rows, other=None):
    e = SweepEngine(c)
    ob = bars(other) if other else [None] * len(rows)
    for b, o in zip(bars(rows), ob):
        e.on_bar(b, o)
    return e


# swing high 120 @2, swing low 95 @4, sweep to 93 @7, displacement @9, FVG [99,103], fill @11, target @12
FVG_LONG = [
    (100, 102, 99, 101), (101, 105, 100, 104), (104, 120, 103, 109), (109, 109, 100, 101),
    (101, 102, 95, 96), (96, 99, 96, 98), (98, 99, 97, 98), (98, 98, 93, 97),
    (97, 99, 96, 98), (98, 108, 98, 107), (107, 109, 103, 108), (108, 108, 102.5, 104),
    (104, 121, 104, 120),
]


def test_fvg_long_sweep_to_swing_target():
    e = run(cfg(), FVG_LONG)
    assert len(e.trades) == 1
    t = e.trades[0]
    # entry at FVG top 103, stop below sweep low 93 - 0.5, target most recent swing high 120
    assert (t.side, t.entry, t.stop, t.target, t.reason) == ("long", 103, 92.5, 120, "target")
    assert t.r_multiple == pytest.approx(17 / 10.5, abs=1e-3)


def test_min_r_filter_skips_thin_target():
    rows = [list(r) for r in FVG_LONG]
    rows[2][1] = 106                              # swing high now only 106 -> < 1R
    e = run(cfg(), [tuple(r) for r in rows])
    assert not e.trades


def test_discount_filter():
    # leg 93 -> 109; 50-79% retrace zone = [96.36, 101]; FVG [99,103] overlaps -> trade
    assert len(run(cfg(discount_min=0.5, discount_max=0.79), FVG_LONG).trades) == 1
    # demand 70-79% only = [96.36, 97.8]: FVG at 99-103 is too shallow -> skip
    assert not run(cfg(discount_min=0.7, discount_max=0.79), FVG_LONG).trades


def test_fvg_qualifies_once_leg_extends_into_discount():
    # at formation (leg 93->109) a 65-79% zone is [96.4, 98.6]: FVG [99,103] misses it.
    # bar 11 extends the leg to 112 -> zone [97.0, 99.65] -> FVG now qualifies, fills on bar 12.
    rows = FVG_LONG[:11] + [(108, 112, 107, 111), (111, 111, 102.5, 104), (104, 121, 104, 120)]
    c = cfg(discount_min=0.65, discount_max=0.79)
    assert not run(c, FVG_LONG[:11]).order            # not yet
    t = run(c, rows).trades[0]
    assert (t.entry, t.reason) == (103, "target")


def test_pd_array_required_blocks_without_zone():
    assert not run(cfg(pd_required=True), FVG_LONG).trades


def test_smt_require():
    # companion identical => it ALSO made the lower low => no divergence => no trade
    assert not run(cfg(smt="require"), FVG_LONG, other=FVG_LONG).trades
    # companion holds above its swing low (95) while primary sweeps -> SMT -> trade
    other = [list(r) for r in FVG_LONG]
    other[7][2] = 96
    assert len(run(cfg(smt="require"), FVG_LONG, other=[tuple(r) for r in other]).trades) == 1


# IFVG: bearish FVG [94,98] forms on the way into the sweep; bar 9 reclaims 95 and closes above 98
IFVG_LONG = [
    (100, 102, 99, 101), (101, 120, 100, 110), (110, 111, 104, 105), (105, 106, 95, 96),
    (96, 100, 96, 99), (99, 100, 97, 99), (99, 100, 98, 98.5), (98.5, 98.5, 92, 92.5),
    (92.5, 94, 91, 93), (93, 99.5, 92.5, 99), (99, 116, 98, 115),
]


def test_ifvg_long_market_entry_capped_at_3r():
    c = cfg(trigger="ifvg", stop_mode="trigger", max_r=3.0, stop_buffer_ticks=2)
    e = run(c, IFVG_LONG)
    assert len(e.trades) == 1
    t = e.trades[0]
    # entry = inversion close 99, stop = IFVG low 94 - .5, 120 swing = 3.8R -> capped at 3R
    assert (t.entry, t.stop, t.r_target, t.reason) == (99, 93.5, 3.0, "target")
    assert t.exit == pytest.approx(99 + 3 * 5.5)


def test_htf_pd_array_creation_and_invalidation():
    rows = [(100, 101, 99, 100)] * 3 + [(100, 110, 100, 109)] * 3 + [(109, 112, 108, 111)] * 3
    e = run(cfg(pd_min_gap_pts=2), rows)
    assert [(z.side, z.lo, z.hi) for z in e.zones] == [(1, 101, 108)]
    e = run(cfg(pd_min_gap_pts=2), rows + [(111, 111, 95, 96)] * 3)   # HTF close below zone
    assert not any(z.side == 1 and z.lo == 101 for z in e.zones)


def test_range_liquidity_levels():
    t0 = datetime(2026, 11, 2, 3, 0, tzinfo=NY)
    rows = [(100, 101 + (i == 10) * 9, 99 - (i == 20) * 9, 100) for i in range(61)]
    e = SweepEngine(cfg(liq_range="03:00-04:00", liq_use_swings=False))
    for b in bars(rows, t0):
        e.on_bar(b)
    assert sorted((l.side, l.price) for l in e.levels if l.kind == "range") == [(-1, 90), (1, 110)]


def test_30s_candles_from_1s_bars():
    from orbfvg.sweep import Agg
    a, out = Agg(30), []
    t0 = datetime(2026, 11, 2, 4, 0, tzinfo=NY)
    for s in range(90):
        if s in (40, 41):          # sparse 1s data: no trades these seconds
            continue
        out += a.push(Bar(t0 + timedelta(seconds=s), 100 + s, 101 + s, 99 + s, 100.5 + s, 1))
    assert [(c.ts.second, c.o, c.h, c.l, c.v) for c in out] == [
        (0, 100, 130, 99, 30), (30, 130, 160, 129, 28), (0, 160, 190, 159, 30)]


def test_engine_runs_on_30s_ltf():
    c = cfg(ltf_min=1, ltf_sec=30, htf_min=15)
    e = SweepEngine(c)
    t0 = datetime(2026, 11, 2, 4, 0, tzinfo=NY)
    for s in range(1800):
        e.on_bar(Bar(t0 + timedelta(seconds=s), 100, 100.5, 99.5, 100, 1))
    assert len(e.ltf) == 60 and len(e.htf) == 2
