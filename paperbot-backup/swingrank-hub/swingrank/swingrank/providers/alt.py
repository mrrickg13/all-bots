"""Alternative data: OpenInsider (insider trades), ApeWisdom (Reddit), Finnhub (news).

Each fetch returns None on failure so the scorer treats the factor as unknown
(weight redistributed) rather than as zero.
"""
from __future__ import annotations

import io
import logging
import os
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

from ..factors import headline_score

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0 (swingrank personal research)"}

OPENINSIDER = ("http://openinsider.com/screener?s=&o=&pl=&ph=&ll=&lh=&fd=30&fdr=&td=0&tdr="
               "&fdlyl=&fdlyh=&daysago=&{side}=1&vl=&vh=&ocl=&och=&sic1=-1&sicl=100&sich=9999"
               "&grp=0&nfl=&nfh=&nil=&nih=&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0"
               "&cnt=5000&page={page}")


def _money(x) -> float:
    try:
        return abs(float(str(x).replace("$", "").replace(",", "").replace("+", "")))
    except ValueError:
        return np.nan


def parse_openinsider(html: str, code: str) -> pd.DataFrame | None:
    """OpenInsider screener HTML -> ticker, insider, side, value_usd, filing_dt, trade_date.
    Returns None if the page has no trade table (no results, or the layout changed)."""
    try:
        tables = [t for t in pd.read_html(io.StringIO(html)) if "Ticker" in t.columns]
    except ValueError:
        return None
    if not tables:
        return None
    t = tables[0]
    t.columns = [str(c).replace("\xa0", " ").strip() for c in t.columns]
    return pd.DataFrame({
        "ticker": t["Ticker"].astype(str).str.strip().str.replace(".", "-", regex=False),
        "insider": t["Insider Name"].astype(str),
        "side": code,
        "value_usd": t["Value"].map(_money),
        "filing_dt": t["Filing Date"].astype(str) if "Filing Date" in t.columns else None,
        "trade_date": t["Trade Date"].astype(str) if "Trade Date" in t.columns else None,
    })


def fetch_openinsider_pages(url_for_page, code: str, max_pages: int = 300, pause: float = 1.0) -> pd.DataFrame | None:
    """Read every results page. OpenInsider may serve fewer rows per page than `cnt` asks for,
    so keep going until a page comes back short, empty, or repeats the previous one.
    Returns None only if the very first page has no trade table."""
    frames, per, prev_key = [], None, None
    for page in range(1, max_pages + 1):
        html = None
        for attempt in range(3):
            try:
                html = requests.get(url_for_page(page), headers=UA, timeout=90).text
                break
            except Exception as e:
                log.warning("openinsider %s page %d attempt %d: %s", code, page, attempt + 1, e)
                time.sleep(10 * (attempt + 1))
        if html is None:
            raise RuntimeError(f"openinsider unreachable (page {page})")
        df = parse_openinsider(html, code)
        if pause:
            time.sleep(pause)
        if df is None or df.empty:
            if page == 1:
                return None if df is None else df
            break
        key = tuple(df.iloc[0][["ticker", "insider", "filing_dt", "value_usd"]].astype(str))
        if key == prev_key:                       # page parameter ignored: same rows again
            break
        frames.append(df)
        per = per or len(df)
        if len(df) < per:
            break
        prev_key = key
    else:
        log.warning("openinsider %s: hit the %d-page safety limit", code, max_pages)
    out = pd.concat(frames, ignore_index=True)
    return out.drop_duplicates(subset=["ticker", "insider", "filing_dt", "value_usd", "side"])


def fetch_insider_trades() -> pd.DataFrame | None:
    """Open-market purchases (P) and sales (S) filed in the last 30 days."""
    frames = []
    for side, code in (("xp", "P"), ("xs", "S")):
        try:
            df = fetch_openinsider_pages(lambda pg, side=side: OPENINSIDER.format(side=side, page=pg), code)
            if df is None:
                raise ValueError("no trade table found")
            frames.append(df)
        except Exception as e:
            log.warning("openinsider %s failed: %s", code, e)
            return None
    return pd.concat(frames, ignore_index=True)


def fetch_reddit_buzz(max_pages: int = 10) -> pd.Series | None:
    """log((mentions+1)/(mentions_24h_ago+1)) for tickers ApeWisdom tracks."""
    out = {}
    try:
        for page in range(1, max_pages + 1):
            r = requests.get(f"https://apewisdom.io/api/v1.0/filter/all-stocks/page/{page}",
                             headers=UA, timeout=30)
            r.raise_for_status()
            data = r.json()
            for row in data.get("results", []):
                m = float(row.get("mentions") or 0)
                m0 = float(row.get("mentions_24h_ago") or 0)
                out[str(row["ticker"]).upper().replace(".", "-")] = np.log((m + 1) / (m0 + 1))
            if page >= int(data.get("pages", 1)):
                break
    except Exception as e:
        log.warning("apewisdom failed: %s", e)
        return None if not out else pd.Series(out)
    return pd.Series(out, name="reddit_buzz_chg")


def fetch_news_scores(tickers: list[str], per_minute: int = 55) -> pd.Series | None:
    key = os.environ.get("FINNHUB_API_KEY")
    if not key:
        log.info("news: FINNHUB_API_KEY not set, skipping (weight redistributes)")
        return None
    to, frm = date.today(), date.today() - timedelta(days=7)
    out, gap = {}, 60.0 / per_minute
    for i, t in enumerate(tickers):
        t0 = time.monotonic()
        try:
            r = requests.get("https://finnhub.io/api/v1/company-news", timeout=20, params={
                "symbol": t.replace("-", "."), "from": frm.isoformat(), "to": to.isoformat(), "token": key})
            if r.status_code == 429:
                time.sleep(30)
                continue
            heads = [n.get("headline", "") for n in r.json()][:50]
            out[t] = headline_score(heads)
        except Exception as e:
            log.debug("news %s failed: %s", t, e)
        if i % 200 == 0:
            log.info("news: %d/%d", i, len(tickers))
        time.sleep(max(0.0, gap - (time.monotonic() - t0)))
    return pd.Series(out, name="news_score_7d")
