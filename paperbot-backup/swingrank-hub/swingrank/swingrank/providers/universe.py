"""Universe: S&P 500 + 400 + 600 (~1,500 liquid US names) from Wikipedia,
or a plain-text file of tickers (one per line) via SWINGRANK_UNIVERSE_FILE."""
from __future__ import annotations

import io
import logging
import os
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger(__name__)

WIKI = {
    "sp500": "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
    "sp400": "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
    "sp600": "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies",
}
UA = {"User-Agent": "swingrank/0.1 (personal research tool)"}


def _yahoo_symbol(t: str) -> str:
    return t.strip().upper().replace(".", "-")


def fetch_tiers() -> dict[str, str]:
    """ticker -> 'sp500' | 'sp400' | 'sp600' (today's members, from Wikipedia)."""
    tiers: dict[str, str] = {}
    for name, url in WIKI.items():
        try:
            html = requests.get(url, headers=UA, timeout=30).text
            for table in pd.read_html(io.StringIO(html)):
                col = next((c for c in table.columns if str(c).lower() in ("symbol", "ticker symbol", "ticker")), None)
                if col is not None:
                    for t in table[col].dropna():
                        tiers.setdefault(_yahoo_symbol(str(t)), name)
                    break
        except Exception as e:
            log.warning("universe: failed to load %s: %s", name, e)
    return tiers


def save_tiers(cache_dir: Path, tiers: dict[str, str]) -> None:
    f = Path(cache_dir) / "universe_tiers.csv"
    f.parent.mkdir(parents=True, exist_ok=True)
    pd.Series(tiers, name="index").rename_axis("ticker").to_csv(f)


def load_tiers(cache_dir: Path) -> dict[str, str]:
    f = Path(cache_dir) / "universe_tiers.csv"
    if f.exists():
        s = pd.read_csv(f, index_col=0)["index"]
        return s.to_dict()
    tiers = fetch_tiers()
    if len(tiers) > 500:
        save_tiers(cache_dir, tiers)
    return tiers


def load_universe(cache_dir: Path) -> list[str]:
    f = os.environ.get("SWINGRANK_UNIVERSE_FILE")
    if f:
        lines = Path(f).read_text().split()
        return sorted({_yahoo_symbol(t) for t in lines if t and not t.startswith("#")})

    tiers = fetch_tiers()
    tickers: set[str] = set(tiers)
    if len(tiers) > 500:
        save_tiers(cache_dir, tiers)

    cache = cache_dir / "universe_cache.txt"
    if len(tickers) > 500:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("\n".join(sorted(tickers)))
    elif cache.exists():
        log.warning("universe: using cached list (%s)", cache)
        tickers = set(cache.read_text().split())
    if not tickers:
        raise RuntimeError("could not build a universe; set SWINGRANK_UNIVERSE_FILE")
    return sorted(tickers)
