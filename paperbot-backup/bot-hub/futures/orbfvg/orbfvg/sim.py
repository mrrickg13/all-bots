"""Conservative fill simulation and costs, shared by the backtest and the paper bot.

Rules (from the handoff):
- A limit entry fills only if a later bar trades *through* the price, not just touches it.
  If that bar opens beyond the limit, the fill is at the open.
- On the fill bar of a limit entry only the stop is checked: we can't know whether the
  bar's high came before or after the fill, so the target can't be credited there.
- If stop and target both sit inside one bar, the stop is assumed to hit first.
- A bar that opens past the stop exits at the open, not at the stop.
- Targets need a trade-through too; a bar that opens past the target exits at the open.
- Anything still open exits at the close of the last bar before flat_by.
- Costs (slippage + commission) are charged on both sides of every trade.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

import numpy as np

from .config import Instrument, Params, hhmm
from .sessions import Day
from .strategy import Setup, _round


@dataclass
class Trade:
    date: str
    direction: int
    entry_time: str
    entry: float
    stop: float
    target: float
    risk: float
    r_mult: float
    exit_time: str
    exit: float
    exit_reason: str      # "stop", "target", "flat", "stop_gap", "target_gap"
    gross_r: float
    cost_r: float
    net_r: float
    net_points: float     # per unit (share or contract), after costs

    def to_dict(self):
        return asdict(self)


def _flat_idx(day: Day, flat_by: int) -> int:
    idx = np.flatnonzero(day.minute < flat_by)
    return int(idx[-1])


def simulate(day: Day, s: Setup, p: Params, inst: Instrument, slip_mult: float = 1.0) -> Trade | None:
    d = s.direction
    o, h, l, c, minute = day.o, day.h, day.l, day.c, day.minute
    n = len(minute)
    flat = _flat_idx(day, p.flat_by)

    # ---- entry
    k = None
    if s.mode == "limit":
        for i in range(s.signal_idx + 1, min(s.expires_idx, n - 1) + 1):
            if minute[i] >= p.last_entry:
                break
            if (d == 1 and l[i] < s.entry) or (d == -1 and h[i] > s.entry):
                k = i
                fill = min(o[i], s.entry) if d == 1 else max(o[i], s.entry)
                break
        if k is None:
            return None
    else:
        k = s.signal_idx + 1
        if k >= n or minute[k] >= p.last_entry:
            return None
        fill = o[k]
    fill = float(fill)
    stop = s.stop
    risk = d * (fill - stop) if s.mode == "market" else s.risk
    if risk <= 0:
        return None
    target = _round(fill + d * s.r_mult * risk, inst.tick) if s.mode == "market" else \
        _round(s.entry + d * s.r_mult * s.risk, inst.tick)
    if k > flat:
        return None

    def stop_hit(i):
        return (l[i] <= stop) if d == 1 else (h[i] >= stop)

    def target_hit(i):
        return (h[i] > target) if d == 1 else (l[i] < target)

    def past(x, level):          # x is beyond level in the trade's favour
        return d * (x - level) > 0

    exit_px = reason = None
    xi = k
    # ---- fill bar
    if stop_hit(k):
        exit_px, reason = (stop if past(o[k], stop) else float(o[k])), "stop"
        if not past(o[k], stop) and s.mode == "limit":
            reason = "stop_gap"
    elif s.mode == "market" and target_hit(k):
        exit_px, reason = target, "target"
    # ---- later bars
    if exit_px is None:
        for i in range(k + 1, flat + 1):
            xi = i
            if not past(o[i], stop) and o[i] != stop:
                exit_px, reason = float(o[i]), "stop_gap"
            elif past(o[i], target):
                exit_px, reason = float(o[i]), "target_gap"
            elif stop_hit(i):
                exit_px, reason = stop, "stop"
            elif target_hit(i):
                exit_px, reason = target, "target"
            if exit_px is not None:
                break
    if exit_px is None:
        xi, exit_px, reason = flat, float(c[flat]), "flat"

    gross = d * (exit_px - fill)
    cost = inst.cost_per_side(fill, slip_mult) + inst.cost_per_side(exit_px, slip_mult)
    net = gross - cost
    return Trade(day.date, d, hhmm(int(minute[k])), fill, stop, target, risk, s.r_mult,
                 hhmm(int(minute[xi])), exit_px, reason, gross / risk, cost / risk,
                 net / risk, net)
