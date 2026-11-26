"""ORB + FVG strategy as a pure function: one day's closed bars in, a decision out.

The backtester and the future live loop both call `evaluate`. It only reads the
bars it is given, so calling it on the first n bars of a day gives exactly what a
live loop would have decided after bar n closed (see test_causality).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import Instrument, Params, RTH_OPEN
from .sessions import Day


@dataclass(frozen=True)
class Context:
    """Facts from earlier days, known before today's open."""
    prior_close: float | None = None
    sma20: float | None = None
    or_width_hist: tuple[float, ...] = ()   # prior days' OR widths, % of price


@dataclass(frozen=True)
class Setup:
    direction: int        # +1 long, -1 short
    or_high: float
    or_low: float
    breakout_idx: int
    c1: int               # gap's first candle (stop goes beyond it)
    signal_idx: int       # c3: the bar whose close confirms the gap
    entry: float          # limit price; for market mode, c3's close (reference only)
    stop: float
    risk: float           # |entry - stop| at the planned entry
    r_mult: float
    mode: str             # "limit" or "market"
    expires_idx: int      # last bar index on which the limit may fill


@dataclass(frozen=True)
class Decision:
    status: str           # "setup", "waiting", or a final no-trade reason
    setup: Setup | None = None
    or_high: float | None = None
    or_low: float | None = None

    @property
    def final(self) -> bool:
        return self.status != "waiting"


def opening_range(day: Day, or_minutes: int):
    """(high, low, end_idx) or None if the range bars aren't all there yet."""
    end_min = RTH_OPEN + or_minutes
    idx = np.flatnonzero((day.minute >= RTH_OPEN) & (day.minute < end_min))
    if len(idx) < or_minutes:
        return None
    return float(day.h[idx].max()), float(day.l[idx].min()), int(idx[-1]) + 1


def or_width_pct(day: Day, or_minutes: int) -> float | None:
    r = opening_range(day, or_minutes)
    if r is None:
        return None
    hi, lo, _ = r
    return (hi - lo) / ((hi + lo) / 2) * 100


def atr_at(day: Day, i: int, n: int = 14) -> float:
    """Simple ATR over the n bars ending at i (inclusive), using only today's bars."""
    s = max(0, i - n + 1)
    h, l, c = day.h[s:i + 1], day.l[s:i + 1], day.c
    prev = np.r_[c[s - 1] if s > 0 else day.o[s], c[s:i]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(tr.mean())


def _round(x: float, tick: float) -> float:
    return round(round(x / tick) * tick, 10)


def find_breakout(day: Day, p: Params, or_high: float, or_low: float, start: int):
    """First bar after the range whose close (1- or 5-min) is outside it."""
    n = len(day.minute)
    for i in range(start, n):
        m = int(day.minute[i])
        if m >= p.last_entry:
            return None, True
        if p.breakout_tf == 5 and (m - RTH_OPEN) % 5 != 4:
            continue           # only the last minute of a 5-min bar closes it
        if p.breakout_tf not in (1, 5):
            raise ValueError("breakout_tf must be 1 or 5")
        c = day.c[i]
        if c > or_high:
            return (i, 1), True
        if c < or_low:
            return (i, -1), True
    return None, False         # not yet


def evaluate(day: Day, p: Params, inst: Instrument, ctx: Context = Context()) -> Decision:
    n = len(day.minute)
    rng = opening_range(day, p.or_minutes)
    if rng is None:
        complete = n > 0 and day.minute[-1] >= RTH_OPEN + p.or_minutes
        return Decision("incomplete_range" if complete else "waiting")
    hi, lo, start = rng

    # Chop filter: today's range width vs. the last 20 days.
    if p.chop_band is not None:
        hist = ctx.or_width_hist[-20:]
        if len(hist) < 20:
            return Decision("chop_no_history", or_high=hi, or_low=lo)
        w = (hi - lo) / ((hi + lo) / 2) * 100
        pct = 100.0 * sum(x < w for x in hist) / len(hist)
        if not (p.chop_band[0] <= pct <= p.chop_band[1]):
            return Decision("chop_filter", or_high=hi, or_low=lo)

    bo, done = find_breakout(day, p, hi, lo, start)
    if bo is None:
        return Decision("no_breakout" if done else "waiting", or_high=hi, or_low=lo)
    b, d = bo

    if p.bias != "off":
        ref = ctx.prior_close if p.bias == "prior_close" else ctx.sma20
        if ref is None:
            return Decision("bias_no_history", or_high=hi, or_low=lo)
        if (d == 1 and not day.c[b] > ref) or (d == -1 and not day.c[b] < ref):
            return Decision("bias_filter", or_high=hi, or_low=lo)

    # Fair value gap: c3 inside the breakout candle (a 5-min breakout can contain the
    # displacement) or up to fvg_window 1-min bars after it. Acted on only once both the
    # breakout candle and c3 have closed.
    first_c3 = max(b - (p.breakout_tf - 1), start + 2)
    last_c3 = b + p.fvg_window
    for j in range(first_c3, min(last_c3, n - 1) + 1):
        if day.minute[j] >= p.last_entry:
            return Decision("no_fvg", or_high=hi, or_low=lo)
        c1, c2 = j - 2, j - 1
        if d == 1:
            gap = day.l[j] > day.h[c1]
            body_ok = day.c[c2] > day.o[c2]
        else:
            gap = day.h[j] < day.l[c1]
            body_ok = day.c[c2] < day.o[c2]
        if not (gap and body_ok):
            continue
        if abs(day.c[c2] - day.o[c2]) < p.disp_atr * atr_at(day, c1):
            continue
        return _make_setup(day, p, inst, hi, lo, b, d, c1, max(j, b))
    if n - 1 >= last_c3:
        return Decision("no_fvg", or_high=hi, or_low=lo)
    return Decision("waiting", or_high=hi, or_low=lo)


def _make_setup(day, p, inst, hi, lo, b, d, c1, j) -> Decision:
    buf = p.stop_buffer_ticks * inst.tick
    if d == 1:
        entry, stop = day.h[c1], day.l[c1] - buf
    else:
        entry, stop = day.l[c1], day.h[c1] + buf
    if p.entry_mode == "market":
        entry = day.c[j]
    elif p.entry_mode != "limit":
        raise ValueError("entry_mode must be limit or market")
    entry, stop = _round(float(entry), inst.tick), _round(float(stop), inst.tick)
    risk = d * (entry - stop)
    if risk <= 0:
        return Decision("bad_risk", or_high=hi, or_low=lo)
    if p.target == "his":
        r = 2.0 if risk / entry * 100 < p.small_stop_pct else 1.0
    else:
        r = float(p.target.rstrip("R"))
    s = Setup(d, hi, lo, b, c1, j, entry, stop, risk, r, p.entry_mode,
              j + (p.entry_timeout if p.entry_mode == "limit" else 1))
    return Decision("setup", s, hi, lo)
