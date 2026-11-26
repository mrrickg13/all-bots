"""Alpaca market data loader (Basic plan): 1-minute SIP bars, month by month, cached.

Only regular-session bars (09:30-15:59 New York) are kept. Finished months are
never fetched twice; the current month is refreshed on every run.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Callable

import pandas as pd

from .store import Store

DATA_URL = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"
CALENDAR_URL = "https://paper-api.alpaca.markets/v2/calendar"
NY = "America/New_York"

# http_get(url, params, headers) -> (status_code, json_body)
HttpGet = Callable[[str, dict, dict], tuple[int, object]]


def requests_get(url: str, params: dict, headers: dict) -> tuple[int, object]:
    import requests
    r = requests.get(url, params=params, headers=headers, timeout=60)
    try:
        body = r.json()
    except ValueError:
        body = {"message": r.text[:200]}
    return r.status_code, body


class AlpacaError(RuntimeError):
    pass


class Alpaca:
    def __init__(self, key: str, secret: str, http_get: HttpGet = requests_get,
                 min_interval: float = 0.35, sleep: Callable[[float], None] = time.sleep):
        if not key or not secret:
            raise AlpacaError("Missing ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY in .env")
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self.http_get = http_get
        self.min_interval = min_interval   # 0.35 s ≈ 170 calls/min, under the 200/min limit
        self.sleep = sleep
        self._last = 0.0
        self.calls = 0

    def _get(self, url: str, params: dict):
        for attempt in range(6):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            status, body = self.http_get(url, params, self.headers)
            if status == 200:
                return body
            if status == 429 or status >= 500:
                self.sleep(min(60, 2 ** attempt * 2))
                continue
            msg = body.get("message") if isinstance(body, dict) else body
            raise AlpacaError(f"HTTP {status} from {url}: {msg}")
        raise AlpacaError(f"Gave up after retries: {url}")

    def bars(self, symbol: str, start: datetime, end: datetime):
        """Yield raw bar dicts for [start, end), following page tokens."""
        params = {
            "timeframe": "1Min",
            "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": 10000,
            "feed": "sip",
            "adjustment": "split",
            "sort": "asc",
        }
        url = DATA_URL.format(symbol=symbol)
        while True:
            body = self._get(url, params)
            for b in body.get("bars") or []:
                yield b
            token = body.get("next_page_token")
            if not token:
                break
            params = {**params, "page_token": token}

    def calendar(self, start: str, end: str):
        body = self._get(CALENDAR_URL, {"start": start, "end": end})
        return [(d["date"], d["open"], d["close"]) for d in body]


def rth_rows(raw_bars) -> list[tuple]:
    """Keep 09:30-15:59 New York bars; return (ts, o, h, l, c, v) tuples."""
    if not raw_bars:
        return []
    df = pd.DataFrame(raw_bars)
    t = pd.to_datetime(df["t"], utc=True)
    ny = t.dt.tz_convert(NY)
    mins = ny.dt.hour * 60 + ny.dt.minute
    keep = (mins >= 570) & (mins < 960)
    df = df[keep]
    # resolution-safe (pandas 2 uses ns, pandas 3 may use s/us)
    ts = (t[keep] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
    return list(zip(ts.tolist(), df["o"].astype(float), df["h"].astype(float),
                    df["l"].astype(float), df["c"].astype(float), df["v"].astype(float)))


def month_starts(start: datetime, end: datetime):
    m = datetime(start.year, start.month, 1, tzinfo=timezone.utc)
    while m < end:
        nxt = datetime(m.year + (m.month == 12), m.month % 12 + 1, 1, tzinfo=timezone.utc)
        yield m, min(nxt, end), nxt
        m = nxt


def fetch(store: Store, client: Alpaca, symbol: str, start: datetime,
          now: datetime | None = None, log=print) -> int:
    """Fill the cache for symbol from start to now-16min. Returns bars added."""
    now = now or datetime.now(timezone.utc)
    end = now - timedelta(minutes=16)   # Basic plan: no SIP for the latest 15 minutes
    added = 0
    for m0, m1, nxt in month_starts(start, end):
        key = m0.strftime("%Y-%m")
        if store.month_complete(symbol, key):
            continue
        rows = rth_rows(list(client.bars(symbol, m0, m1)))
        store.put_bars(symbol, rows)
        added += len(rows)
        store.mark_month(symbol, key, complete=(nxt <= end))
        log(f"{symbol} {key}: {len(rows)} RTH bars")
    return added


def fetch_calendar(store: Store, client: Alpaca, start: str, end: str) -> int:
    rows = client.calendar(start, end)
    store.put_calendar(rows)
    return len(rows)
