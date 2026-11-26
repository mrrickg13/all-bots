"""Thin eToro public API client (read-only) with a mock mode."""
import http.client
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import config

BASE_URL = "https://public-api.etoro.com"

# eToro's IP whitelist is IPv4; if the Pi has IPv6 it may go out over v6 and get 401
if __import__("os").environ.get("FORCE_IPV4", "1") == "1":
    import socket
    _gai = socket.getaddrinfo

    def _v4_only(host, port, family=0, *a, **k):
        return _gai(host, port, socket.AF_INET, *a, **k)
    socket.getaddrinfo = _v4_only


class AuthError(Exception):
    pass


class OptedOut(Exception):
    """Trader hid their portfolio, or it doesn't exist."""


_pace_lock = threading.Lock()
_last_start = [0.0]


def _pace():
    """Space request starts >= 1.05s apart across all threads (~57/min, under eToro's 60/min)."""
    with _pace_lock:
        wait = 1.05 - (time.time() - _last_start[0])
        if wait > 0:
            time.sleep(wait)
        _last_start[0] = time.time()


class EToro:
    def __init__(self):
        self._instruments = {}  # instrumentId -> dict
        self._inst_lock = threading.Lock()

    # ---------- transport ----------
    def _get(self, path, params=None, retries=3):
        q = ""
        if params:
            q = "?" + urllib.parse.urlencode(
                {k: (",".join(map(str, v)) if isinstance(v, (list, tuple)) else v)
                 for k, v in params.items() if v is not None})
        req = urllib.request.Request(BASE_URL + path + q, headers={
            "x-request-id": str(uuid.uuid4()),
            "x-api-key": config.ETORO_API_KEY,
            "x-user-key": config.ETORO_USER_KEY,
            "Accept": "application/json",
            "User-Agent": "stock-copy/0.1",
        })
        for attempt in range(retries):
            try:
                if not config.MOCK:
                    _pace()
                with urllib.request.urlopen(req, timeout=45) as r:
                    return json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                body = e.read()[:300].decode(errors="replace")
                if e.code == 401:
                    raise AuthError(f"{path}: {body}")
                if e.code in (403, 404):
                    raise OptedOut(f"{e.code} {body}")
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After", "30"))
                    time.sleep(min(wait, 60))
                    continue
                if e.code >= 500 and attempt < retries - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"HTTP {e.code} {path}: {body}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException):
                # slow/dropped responses (incl. read timeouts) - back off and retry
                if attempt < retries - 1:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"gave up on {path}")

    # ---------- API ----------
    def check(self):
        """Cheap authenticated call; raises AuthError on bad keys."""
        if config.MOCK:
            return {"ok": True, "mock": True}
        # rankings needs a valid user key; market-data may pass on the API key alone
        self._get("/api/v2/portfolios/rankings", {"period": "CurrMonth", "pageSize": 1})
        return {"ok": True}

    def rankings(self, period, page=1, page_size=100, sort="-copiers", **filters):
        if config.MOCK:
            return _mock.rankings(page)
        params = {"period": period, "page": page, "pageSize": page_size,
                  "sort": sort, **filters}
        return self._get("/api/v2/portfolios/rankings", params)

    def live_portfolio(self, username):
        if config.MOCK:
            return _mock.portfolio(username)
        return self._get(f"/api/v1/user-info/people/{urllib.parse.quote(username)}/portfolio/live")

    def gain_history(self, username, min_date, max_date):
        """[(YYYY-MM-DD, daily gain as a fraction)] from eToro's gain time series."""
        if config.MOCK:
            return _mock.gains(username, min_date, max_date)
        res = self._get(f"/api/v2/portfolios/{urllib.parse.quote(username)}/gain/daily",
                        {"minDate": min_date, "maxDate": max_date})
        out = []
        for p in res.get("gains") or []:
            d, g = str(p.get("date") or "")[:10], p.get("gain")
            if d and g is not None:
                out.append((d, float(g)))
        # docs say fractions (0.06 = 6%); a day beyond +/-150% means this came back in percent
        if any(abs(g) > 1.5 for _, g in out):
            out = [(d, g / 100) for d, g in out]
        return out

    def instruments(self, ids):
        """Return {id: {symbol, type, displayName, exchangeId}}, cached."""
        with self._inst_lock:
            return self._instruments_locked(ids)

    def _instruments_locked(self, ids):
        missing = [i for i in set(ids) if i not in self._instruments]
        for chunk in [missing[i:i + 50] for i in range(0, len(missing), 50)]:
            if config.MOCK:
                rows = [_mock.instrument(i) for i in chunk]
            else:
                rows = self._get("/api/v2/market-data/instruments",
                                 {"instrumentsIds": chunk, "pageSize": 100}).get("results", [])
            for r in rows:
                self._instruments[r["instrumentId"]] = r
        return {i: self._instruments.get(i) for i in ids}


def is_us_equity(inst):
    """US-listed stock/ETF. eToro suffixes non-US listings (BARC.L, SAP.DE, 0700.HK)."""
    if not inst:
        return False
    if inst.get("type") not in ("Stocks", "ETF"):
        return False
    sym = inst.get("symbol") or ""
    return bool(sym) and "." not in sym


# ---------------------------------------------------------------- mock
class _Mock:
    US = ["AAPL", "MSFT", "NVDA", "AMD", "TSLA", "META", "AMZN", "GOOGL", "PLTR", "SMCI",
          "COIN", "MSTR", "AVGO", "CRWD", "SHOP", "UBER", "SOFI", "HOOD", "SPY", "QQQ"]
    NON_US = ["BARC.L", "SAP.DE", "0700.HK", "ASML.NV", "BTC"]

    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.syms = self.US + self.NON_US
        self.traders = []
        now = datetime.now(timezone.utc)
        for n in range(60):
            r = self.rng
            self.traders.append({
                "cid": 1000 + n, "username": f"trader{n:02d}", "type": "trader",
                "gain": round(r.uniform(-20, 90), 2),
                "riskScore": r.randint(2, 9),
                "peakToValley": -round(r.uniform(5, 50), 2),
                "winRatio": round(r.uniform(35, 80), 2),
                "trades": r.randint(5, 400),
                "copiers": r.randint(0, 5000),
                "profitableMonthsPct": round(r.uniform(30, 90), 1),
                "highLeveragePct": round(r.uniform(0, 40), 1),
                "lastActivity": (now - timedelta(days=r.randint(0, 30))).isoformat(),
                "country": r.choice(["US", "GB", "DE", "AU", "IL"]),
            })
        self.next_pid = 900000
        self.books = {t["username"]: self._seed_book() for t in self.traders}

    def _pos(self):
        self.next_pid += 1
        iid = self.rng.randrange(len(self.syms)) + 1
        return {"positionId": self.next_pid, "instrumentId": iid,
                "isBuy": self.rng.random() > 0.1, "leverage": self.rng.choice([1, 1, 1, 2, 5]),
                "openRate": round(self.rng.uniform(20, 500), 2),
                "investmentPct": round(self.rng.uniform(2, 15), 2),
                "openTimestamp": datetime.now(timezone.utc).isoformat(), "netProfit": 0}

    def _seed_book(self):
        return [self._pos() for _ in range(self.rng.randint(3, 10))]

    def rankings(self, page):
        rows = sorted(self.traders, key=lambda t: -t["gain"])
        chunk = rows[(page - 1) * 100: page * 100]
        return {"results": chunk, "pagination": {"page": page, "pageSize": 100,
                                                 "hasNext": page * 100 < len(rows)}}

    def portfolio(self, username):
        if username.endswith("7"):
            raise OptedOut("mock opted out")
        book = self.books[username]
        r = self.rng
        if book and r.random() < 0.25:
            book.pop(r.randrange(len(book)))
        if r.random() < 0.35:
            book.append(self._pos())
        return {"positions": list(book), "socialTrades": []}

    def gains(self, username, min_date, max_date):
        r = random.Random(username)
        d, end, out = datetime.fromisoformat(min_date), datetime.fromisoformat(max_date), []
        while d <= end:
            if d.weekday() < 5:
                out.append((d.strftime("%Y-%m-%d"), round(r.gauss(0.001, 0.01), 5)))
            d += timedelta(days=1)
        return out

    def instrument(self, iid):
        sym = self.syms[iid - 1] if 1 <= iid <= len(self.syms) else f"X{iid}"
        typ = "Crypto" if sym == "BTC" else ("ETF" if sym in ("SPY", "QQQ") else "Stocks")
        return {"instrumentId": iid, "symbol": sym, "type": typ, "displayName": sym, "exchangeId": 0}


_mock = _Mock()
