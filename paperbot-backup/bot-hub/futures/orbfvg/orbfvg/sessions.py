"""Turn cached UTC bars into clean New York regular sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

NY = "America/New_York"


@dataclass
class Day:
    date: str                 # YYYY-MM-DD
    minute: np.ndarray        # int, minutes since midnight NY, ascending
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray

    @property
    def close(self) -> float:
        return float(self.c[-1])

    def upto(self, n: int) -> "Day":
        """First n bars (what a live loop would have seen)."""
        return Day(self.date, self.minute[:n], self.o[:n], self.h[:n], self.l[:n],
                   self.c[:n], self.v[:n])


@dataclass
class SessionReport:
    kept: int = 0
    dropped: dict = field(default_factory=dict)

    def drop(self, reason: str):
        self.dropped[reason] = self.dropped.get(reason, 0) + 1


def _thanksgiving(y: int) -> date:
    d = date(y, 11, 1)
    first_thu = d + timedelta(days=(3 - d.weekday()) % 7)
    return first_thu + timedelta(weeks=3)


def approx_early_closes(years) -> set[str]:
    """Fallback when no exchange calendar is cached: the usual 13:00 closes."""
    out = set()
    for y in years:
        out.add((_thanksgiving(y) + timedelta(days=1)).isoformat())
        for m, d in ((7, 3), (12, 24)):
            x = date(y, m, d)
            if x.weekday() <= 3:          # Mon-Thu
                out.add(x.isoformat())
    return out


def build_days(rows, calendar: dict[str, tuple[str, str]] | None = None,
               min_bars: int = 385) -> tuple[list[Day], SessionReport]:
    """rows: (ts, o, h, l, c, v) with ts = bar start in unix seconds UTC.

    Keeps 09:30-15:59 New York bars, drops holidays, early closes, and days
    with a missing 09:30 bar or fewer than min_bars bars.
    """
    rep = SessionReport()
    a = np.asarray(rows, dtype=float)
    if a.size == 0:
        return [], rep
    t = pd.to_datetime(a[:, 0].astype("int64"), unit="s", utc=True).tz_convert(NY)
    minute = (t.hour * 60 + t.minute).to_numpy()
    dstr = t.strftime("%Y-%m-%d").to_numpy()
    rth = (minute >= 570) & (minute < 960)
    a, minute, dstr = a[rth], minute[rth], dstr[rth]

    early = None
    if not calendar:
        early = approx_early_closes(range(int(dstr[0][:4]), int(dstr[-1][:4]) + 1))

    days = []
    bounds = np.flatnonzero(dstr[1:] != dstr[:-1]) + 1
    for s, e in zip(np.r_[0, bounds], np.r_[bounds, len(dstr)]):
        d = dstr[s]
        if calendar:
            if d not in calendar:
                rep.drop("not a trading day")
                continue
            o_, c_ = calendar[d]
            if c_ != "16:00" or o_ != "09:30":
                rep.drop("early close")
                continue
        elif d in early:
            rep.drop("early close (approx calendar)")
            continue
        m = minute[s:e]
        if m[0] != 570:
            rep.drop("missing 09:30 bar")
            continue
        if e - s < min_bars:
            rep.drop(f"fewer than {min_bars} bars")
            continue
        x = a[s:e]
        days.append(Day(d, m.astype(int), x[:, 1], x[:, 2], x[:, 3], x[:, 4], x[:, 5]))
        rep.kept += 1
    return days, rep
