"""Hyperliquid public data (daily candles, funding, wallet positions) with a local cache."""
import json, os, time, urllib.request
from pathlib import Path
import pandas as pd

API = "https://api.hyperliquid.xyz/info"
CACHE = Path(os.environ.get("SRC_CACHE", Path(__file__).resolve().parent.parent / "cache"))
CACHE.mkdir(exist_ok=True)
DAY = 86_400_000

# Coinbase contract name -> Hyperliquid coin
CB_TO_HL = {"ZCASH": "ZEC", "1000PEPE": "kPEPE", "1000SHIB": "kSHIB", "1000BONK": "kBONK", "1000FLOKI": "kFLOKI"}


def q(body, tries=6):
    for i in range(tries):
        try:
            r = urllib.request.Request(API, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(r, timeout=60))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(min(30, 2 ** i))


def universe(cfg):
    u = cfg["universe"]
    names = None
    p = Path(os.path.expanduser(u.get("bot_state", "")))
    if p.is_file():
        try:
            names = [c.replace(" PERP", "") for c in json.loads(p.read_text()).get("cbCoins", [])]
        except Exception:
            names = None
    if not names:
        return list(u["fallback"])
    ex = set(u.get("exclude", []))
    return [CB_TO_HL.get(n, n) for n in names if n not in ex]


def daily(coin, refresh=True):
    """Daily OHLCV, cached; refreshes the tail when refresh=True."""
    p = CACHE / f"d1_{coin}.json"
    rows = json.loads(p.read_text()) if p.exists() else []
    if refresh:
        now = int(time.time() * 1000)
        start = rows[-3]["t"] if len(rows) > 3 else 0
        new = q({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start, "endTime": now}}) or []
        byt = {r["t"]: r for r in rows}
        byt.update({r["t"]: r for r in new})
        rows = [byt[k] for k in sorted(byt)]
        p.write_text(json.dumps(rows))
    if not rows:
        return pd.DataFrame(columns=["o", "h", "l", "c", "v"])
    df = pd.DataFrame(rows)
    df.index = pd.to_datetime(df["t"], unit="ms", utc=True)
    df = df[["o", "h", "l", "c", "v"]].astype(float)
    # drop today's still-forming candle
    return df[df.index + pd.Timedelta(days=1) <= pd.Timestamp.now(tz="UTC")]


def funding(coin, since="2024-01-01", refresh=True):
    """Hourly funding rates, cached and extended incrementally. Returns a Series indexed by time."""
    p = CACHE / f"fund_{coin}.json"
    rows = json.loads(p.read_text()) if p.exists() else []
    if refresh:
        now = int(time.time() * 1000)
        s = rows[-1]["time"] + 1 if rows else int(pd.Timestamp(since, tz="UTC").timestamp() * 1000)
        while s < now - 3_600_000:
            f = q({"type": "fundingHistory", "coin": coin, "startTime": s, "endTime": now}) or []
            if not f:
                break
            rows += [{"time": x["time"], "r": float(x["fundingRate"])} for x in f]
            s = f[-1]["time"] + 1
            if len(f) < 500:
                break
            time.sleep(0.15)
        p.write_text(json.dumps(rows))
    if not rows:
        return pd.Series(dtype=float)
    s = pd.Series([r["r"] for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms", utc=True))
    return s[~s.index.duplicated()].sort_index()


def wallet_positions(addrs):
    """Current signed positions of watched wallets: {coin: [+1 long / -1 short, ...]}."""
    out = {}
    for a in addrs:
        st = q({"type": "clearinghouseState", "user": a}) or {}
        for ap in st.get("assetPositions", []):
            pos = ap.get("position", {})
            szi = float(pos.get("szi", 0) or 0)
            if szi:
                out.setdefault(pos["coin"], []).append(1 if szi > 0 else -1)
        time.sleep(0.1)
    return out
