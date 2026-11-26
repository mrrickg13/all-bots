"""Industry group per ticker, for the concentration cap.

Uses the SIC code from SEC EDGAR (data.sec.gov/submissions), cached in data/groups.json.
Chip / hardware SIC codes are folded into one group, software / internet into another;
everything else uses SEC's own industry description. Unknown -> None (no cap applied).
"""
import json
import threading
from pathlib import Path

import config

ETFS = {
    **dict.fromkeys(["SMH", "SOXX", "SOXL", "SOXQ", "USD"], "Chips & hardware"),
    **dict.fromkeys(["QQQ", "QQQM", "TQQQ", "QLD", "VGT", "XLK", "IYW", "FTEC"], "Tech ETFs"),
    **dict.fromkeys(["SPY", "VOO", "IVV", "VTI", "SPLG", "UPRO", "SSO"], "S&P ETFs"),
}
_lock = threading.Lock()
_cache = None
_path = Path(config.DB_PATH).parent / "groups.json"
_tickers = None


def _bucket(sic, desc):
    if 3570 <= sic <= 3579 or 3600 <= sic <= 3699 or 3820 <= sic <= 3829 or sic == 3559:
        return "Chips & hardware"
    if 7370 <= sic <= 7379:
        return "Software & internet"
    return (desc or f"SIC {sic}").title()


def _load():
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_path.read_text())
        except Exception:
            _cache = {}
    return _cache


def group(symbol):
    """-> group name or None. One SEC call per new symbol, then cached forever."""
    global _tickers
    symbol = (symbol or "").upper()
    if symbol in ETFS:
        return ETFS[symbol]
    with _lock:
        cache = _load()
        if symbol in cache:
            return cache[symbol] or None
        if config.MOCK:
            return None
        try:
            from form4 import TickerMap, sec_get   # lazy: form4 imports broker
            _tickers = _tickers or TickerMap()
            cik = _tickers.cik_for(symbol)
            g = ""
            if cik:
                js = json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json") or "{}")
                if str(js.get("sic") or "").isdigit():
                    g = _bucket(int(js["sic"]), js.get("sicDescription"))
        except Exception:
            return None            # SEC down / no SEC_USER_AGENT: don't cache, try again later
        cache[symbol] = g
        try:
            _path.parent.mkdir(parents=True, exist_ok=True)
            _path.write_text(json.dumps(cache, indent=0, sort_keys=True))
        except OSError:
            pass
        return g or None
