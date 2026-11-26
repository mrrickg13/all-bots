"""yfinance: prices (bulk), fundamentals + analyst revisions (per ticker, throttled)."""
from __future__ import annotations

import logging
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd

from ..factors import compute_fundamental_factors, compute_revision_factors

log = logging.getLogger(__name__)


def _yf():
    """Import yfinance, then silence its pandas deprecation spam. The filter is applied
    after import so nothing yfinance sets up at import time can override it."""
    import yfinance as yf
    warnings.filterwarnings("ignore", module=r"yfinance")
    warnings.filterwarnings("ignore", message=r".*inplace keyword")
    return yf


FIELDS = ("Open", "High", "Low", "Close", "Volume")


def download_bars(tickers: list[str], period: str = "14mo", chunk: int = 200) -> dict[str, pd.DataFrame]:
    """Daily OHLCV, split-adjusted. Returns {field: DataFrame(dates x tickers)}."""
    yf = _yf()
    parts: dict[str, list] = {f: [] for f in FIELDS}
    for i in range(0, len(tickers), chunk):
        batch = tickers[i:i + chunk]
        for attempt in range(3):
            try:
                df = yf.download(batch, period=period, auto_adjust=True, group_by="column",
                                 threads=True, progress=False)
                for f in FIELDS:
                    if isinstance(df.columns, pd.MultiIndex):
                        parts[f].append(df[f])
                    else:  # single ticker
                        parts[f].append(df[[f]].rename(columns={f: batch[0]}))
                break
            except Exception as e:
                log.warning("prices batch %d attempt %d failed: %s", i, attempt + 1, e)
                time.sleep(5 * (attempt + 1))
        log.info("prices: %d/%d", min(i + chunk, len(tickers)), len(tickers))
    out = {}
    for f in FIELDS:
        frame = pd.concat(parts[f], axis=1) if parts[f] else pd.DataFrame()
        out[f] = frame.loc[:, ~frame.columns.duplicated()].sort_index().copy()
    return out


def download_prices(tickers: list[str], period: str = "14mo", chunk: int = 200):
    bars = download_bars(tickers, period, chunk)
    return bars["Close"], bars["Volume"]


class _Throttle:
    """Shared minimum gap between Yahoo requests across threads, with a global
    cool-down when any thread gets rate-limited."""

    def __init__(self, gap: float):
        self.gap, self.lock, self.next_at = gap, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_at)
            self.next_at = t + self.gap
        time.sleep(max(0.0, t - now))

    def cool_down(self, seconds: float):
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)


def _rate_limited(e: Exception) -> bool:
    s = f"{type(e).__name__} {e}".lower()
    return "ratelimit" in s or "too many requests" in s or "429" in s


class FetchFailed(Exception):
    pass


def _one(ticker: str, th: _Throttle) -> dict:
    yf = _yf()

    t = yf.Ticker(ticker)
    info = None
    for attempt in range(4):
        th.wait()
        try:
            info = t.info or {}
            if info.get("marketCap") or info.get("sector") or info.get("quoteType") == "EQUITY":
                break
            raise FetchFailed("empty info")         # throttled responses often come back near-empty
        except Exception as e:
            if _rate_limited(e) or isinstance(e, FetchFailed):
                th.cool_down(20 * (attempt + 1))
            info = None
    if info is None:
        raise FetchFailed(f"{ticker}: info unavailable")

    row = compute_fundamental_factors(info)
    th.wait()
    try:
        trend = t.eps_trend
    except Exception:
        trend = None
    th.wait()
    try:
        hist = t.earnings_history
    except Exception:
        hist = None
    row.update(compute_revision_factors(trend, hist))
    return row


def fetch_fundamentals(tickers: list[str]) -> pd.DataFrame:
    """Up to 3 passes, each slower than the last, over whatever failed before."""
    rows: dict[str, dict] = {}
    todo = list(tickers)
    for pass_no, (workers, gap, pause) in enumerate([(3, 0.4, 0), (2, 1.0, 90), (1, 2.0, 180)], 1):
        if not todo:
            break
        if pause:
            log.info("fundamentals: %d failed, pausing %ds before pass %d", len(todo), pause, pass_no)
            time.sleep(pause)
        th, failed = _Throttle(gap), []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_one, t, th): t for t in todo}
            for n, fut in enumerate(as_completed(futs), 1):
                t = futs[fut]
                try:
                    rows[t] = fut.result()
                except Exception as e:
                    failed.append(t)
                    log.debug("fundamentals %s failed: %s", t, e)
                if n % 100 == 0:
                    log.info("fundamentals pass %d: %d/%d (%d failed)", pass_no, n, len(todo), len(failed))
        todo = failed
    log.info("fundamentals: %d/%d fetched, %d still missing", len(rows), len(tickers), len(todo))
    return pd.DataFrame.from_dict(rows, orient="index")
