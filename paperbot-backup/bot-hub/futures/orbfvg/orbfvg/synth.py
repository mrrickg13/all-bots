"""Synthetic 1-minute bars for the demo and tests. A random walk has no edge,
so the lab should show expectancy near minus the costs — a useful sanity check."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")


def ny_ts(d: date, minute: int) -> int:
    return int(datetime(d.year, d.month, d.day, minute // 60, minute % 60, tzinfo=NY).timestamp())


def random_walk_rows(n_days: int = 300, start: date = date(2019, 1, 2), price: float = 300.0,
                     vol_bp: float = 4.0, seed: int = 7, tick: float = 0.01):
    rng = np.random.default_rng(seed)
    rows = []
    d = start
    made = 0
    while made < n_days:
        if d.weekday() < 5:
            p = price
            for m in range(570, 960):
                r = rng.standard_t(4) * vol_bp * 1e-4
                if rng.random() < 0.01:          # occasional burst -> gaps
                    r *= 6
                o = p
                c = p * (1 + r)
                wig = abs(rng.normal(0, vol_bp * 0.6e-4)) * p
                h = max(o, c) + wig
                l = min(o, c) - abs(rng.normal(0, vol_bp * 0.6e-4)) * p
                q = lambda x: round(round(x / tick) * tick, 2)
                rows.append((ny_ts(d, m), q(o), q(h), q(l), q(c), 1000.0))
                p = c
            price = p
            made += 1
        d += timedelta(days=1)
    return rows
