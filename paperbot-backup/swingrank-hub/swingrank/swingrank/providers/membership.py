"""Point-in-time S&P 500 membership (who was in the index on each day).

Source: github.com/fja05680/sp500 — S&P 500 components since 1996, maintained by hand from
index announcements (the base list comes from Andreas Clenow's *Trading Evolved*). Tickers are
the symbols in use on each date, so renames show up as a removal plus an addition.

Only the S&P 500 has a free history like this. For the MidCap 400 and SmallCap 600 we can only
see today's members — the survivorship check reports that as a limit rather than guessing.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)

URL = ("https://raw.githubusercontent.com/fja05680/sp500/master/"
       "S%26P%20500%20Historical%20Components%20%26%20Changes%20(Updated).csv")
CACHE_NAME = "sp500_history.csv"
MAX_AGE_DAYS = 14


def yahoo(t: str) -> str:
    return t.strip().upper().replace(".", "-")


def load_history(cache_dir: Path, refresh: bool = False) -> pd.DataFrame:
    """date (Timestamp), tickers (frozenset of Yahoo symbols), ascending."""
    import requests
    cache = Path(cache_dir) / CACHE_NAME
    stale = not cache.exists() or (pd.Timestamp.now() - pd.Timestamp(cache.stat().st_mtime, unit="s")).days > MAX_AGE_DAYS
    if refresh or stale:
        try:
            r = requests.get(URL, timeout=60, headers={"User-Agent": "swingrank/0.1"})
            r.raise_for_status()
            pd.read_csv(io.StringIO(r.text), nrows=2)          # sanity check before overwriting
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(r.text)
            log.info("membership: downloaded S&P 500 history (%d bytes)", len(r.text))
        except Exception as e:
            if not cache.exists():
                raise RuntimeError(f"could not download S&P 500 membership history: {e}") from e
            log.warning("membership: download failed (%s), using cached copy", e)
    return parse(cache.read_text())


def parse(text: str) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(text))
    df["date"] = pd.to_datetime(df["date"])
    df["tickers"] = [frozenset(yahoo(t) for t in str(s).split(",") if t.strip()) for s in df["tickers"]]
    return df.sort_values("date").reset_index(drop=True)


def members_by_day(hist: pd.DataFrame, days) -> dict[pd.Timestamp, frozenset]:
    """Membership in force on each day (last change on or before it)."""
    days = pd.DatetimeIndex(days)
    pos = hist["date"].searchsorted(days, side="right") - 1
    return {d: (hist["tickers"].iloc[p] if p >= 0 else frozenset()) for d, p in zip(days, pos)}


def members_between(hist: pd.DataFrame, start, end) -> set[str]:
    m = hist[(hist["date"] >= pd.Timestamp(start)) & (hist["date"] <= pd.Timestamp(end))]
    before = hist[hist["date"] < pd.Timestamp(start)].tail(1)
    out: set[str] = set()
    for s in pd.concat([before, m])["tickers"]:
        out |= s
    return out
