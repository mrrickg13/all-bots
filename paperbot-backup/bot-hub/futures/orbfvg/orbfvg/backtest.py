"""Run one parameter set over a list of days."""
from __future__ import annotations

from collections import Counter

import numpy as np

from .config import Instrument, Params
from .sessions import Day
from .sim import Trade, simulate
from .strategy import Context, evaluate, or_width_pct


def contexts(days: list[Day], or_minutes: int) -> list[Context]:
    """Per-day context built only from earlier days."""
    closes = [d.close for d in days]
    widths = [or_width_pct(d, or_minutes) for d in days]
    out = []
    for i in range(len(days)):
        prior = closes[i - 1] if i > 0 else None
        sma = float(np.mean(closes[i - 20:i])) if i >= 20 else None
        hist = tuple(w for w in widths[max(0, i - 20):i] if w is not None)
        out.append(Context(prior, sma, hist))
    return out


class Runner:
    """Caches contexts per or_minutes so many variants run quickly."""

    def __init__(self, days: list[Day], inst: Instrument):
        self.days = days
        self.inst = inst
        self._ctx: dict[int, list[Context]] = {}

    def ctx(self, or_minutes: int) -> list[Context]:
        if or_minutes not in self._ctx:
            self._ctx[or_minutes] = contexts(self.days, or_minutes)
        return self._ctx[or_minutes]

    def run(self, p: Params, day_idx, slip_mults=(1.0, 2.0)):
        """Returns ({slip_mult: [Trade]}, Counter of day outcomes)."""
        ctxs = self.ctx(p.or_minutes)
        trades = {m: [] for m in slip_mults}
        outcomes = Counter()
        for i in day_idx:
            day = self.days[i]
            dec = evaluate(day, p, self.inst, ctxs[i])
            if dec.setup is None:
                outcomes[dec.status] += 1
                continue
            filled = False
            for m in slip_mults:
                t = simulate(day, dec.setup, p, self.inst, m)
                if t is not None:
                    trades[m].append(t)
                    filled = True
            outcomes["traded" if filled else "limit_not_filled"] += 1
        return trades, outcomes
