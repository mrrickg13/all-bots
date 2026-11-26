"""Bar sources. All yield closed 1-minute `Bar`s in America/New_York."""
from __future__ import annotations

import time as _time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import pandas as pd

from .engine import Bar, NY

_ALIASES = {
    "ts": ["ts", "timestamp", "datetime", "date", "time", "ts_event"],
    "o": ["o", "open"], "h": ["h", "high"], "l": ["l", "low"],
    "c": ["c", "close"], "v": ["v", "volume", "vol"],
}


def _normalize(df: pd.DataFrame, assume_tz: str = "UTC") -> pd.DataFrame:
    cols = {c.lower(): c for c in df.columns}
    out = {}
    for k, names in _ALIASES.items():
        for n in names:
            if n in cols:
                out[k] = df[cols[n]]
                break
        else:
            if k == "v":
                out[k] = 0.0
            else:
                raise ValueError(f"CSV missing a column for '{k}' (tried {names})")
    d = pd.DataFrame(out)
    try:
        ts = pd.to_datetime(d["ts"], utc=False)
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize(assume_tz)
    except ValueError:  # mixed offsets (e.g. across a DST change) -> parse via UTC
        ts = pd.to_datetime(d["ts"], utc=True)
    d["ts"] = ts.dt.tz_convert(NY)
    return d.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)


def csv_bars(path: str | Path, assume_tz: str = "UTC", start: str | None = None,
             end: str | None = None) -> Iterator[Bar]:
    """Historical 1m bars from CSV (TradingView, Databento, FirstRate, NinjaTrader export…).
    Naive timestamps are treated as `assume_tz` (use 'America/New_York' for exchange-time exports)."""
    df = _normalize(pd.read_csv(path), assume_tz)
    if start:
        df = df[df["ts"] >= pd.Timestamp(start, tz=NY)]
    if end:
        df = df[df["ts"] < pd.Timestamp(end, tz=NY) + pd.Timedelta(days=1)]
    for r in df.itertuples(index=False):
        yield Bar(r.ts.to_pydatetime(), float(r.o), float(r.h), float(r.l), float(r.c), float(r.v))


class YFinanceFeed:
    """Polls Yahoo for NQ=F 1m bars. Free, but CME data on Yahoo is DELAYED
    (~10 min), so entries print late. Fine for validating logic; swap in a
    real-time feed (Databento, Tradovate, IBKR) before trusting live stats."""

    def __init__(self, ticker: str = "NQ=F", poll_seconds: int = 20):
        import yfinance  # noqa: F401  (fail fast if missing)
        self.ticker = ticker
        self.poll = poll_seconds
        self.last_ts: datetime | None = None

    def _fetch(self) -> pd.DataFrame:
        import yfinance as yf
        df = yf.download(self.ticker, period="1d", interval="1m", progress=False,
                         auto_adjust=False, prepost=True)
        if df is None or df.empty:
            return pd.DataFrame()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.reset_index().rename(columns={"Datetime": "ts"})
        return _normalize(df)

    def history_today(self) -> Iterator[Bar]:
        """Warm-up: replay today's closed bars so the OR is built even if the bot starts late."""
        yield from self._closed(self._fetch())

    def _closed(self, df: pd.DataFrame) -> Iterator[Bar]:
        if df.empty:
            return
        now = datetime.now(NY)
        for r in df.itertuples(index=False):
            ts = r.ts.to_pydatetime()
            if ts + timedelta(minutes=1) > now:      # still forming
                continue
            if self.last_ts and ts <= self.last_ts:
                continue
            self.last_ts = ts
            yield Bar(ts, float(r.o), float(r.h), float(r.l), float(r.c), float(r.v))

    def stream(self) -> Iterator[Bar]:
        while True:
            try:
                yield from self._closed(self._fetch())
            except Exception as e:  # network hiccup: keep the bot alive
                print(f"[feed] {e}")
            _time.sleep(self.poll)
