#!/usr/bin/env python3
"""swing_study.py - backtest a pullback swing strategy vs SPY, with costs.

Rules (ported from chand1012/stonks, simplified to daily bars):
  Entry signal at day t close:
    - close > SMA200 and SMA50 > SMA200      (stock is in an uptrend)
    - low <= SMA50 * (1 + touch)              (pulled back to the 50 SMA)
    - close >= SMA50 * (1 - break)            (but didn't break down through it)
    - close was >= `ext`% above SMA50 at some point in the prior 20 days
  Enter at day t+1 open.
  Exit (first that hits):
    - hard stop: low <= entry * (1 - stop)    -> filled at stop price (or open if gapped)
    - trailing stop: once high >= entry*(1+act), trail `trail`% below the peak high
    - EMA exit (optional): close < EMA21
    - time exit: after max_days trading days, at close

Costs: round-trip cost in basis points subtracted from every trade.
Benchmark: SPY return over the exact same entry/exit dates.

Standard library only. Prices from Yahoo's chart endpoint, cached in ./swing_cache/.
Usage:
  python3 swing_study.py                      # default universe, 5 years
  python3 swing_study.py --tickers my.txt --years 8 --ema-exit
  python3 swing_study.py --selftest           # synthetic data, no network
"""
import argparse, json, math, os, random, statistics, sys, time, urllib.request
from datetime import datetime, timezone

DEFAULT_UNIVERSE = """AAPL MSFT NVDA AMZN META GOOGL AVGO TSLA BRK-B JPM V MA UNH XOM LLY JNJ PG HD COST
ABBV MRK CVX KO PEP ADBE CRM NFLX AMD ORCL WMT BAC MCD CSCO TMO ABT ACN LIN DHR TXN QCOM INTU
AMAT IBM CAT GE HON UNP LOW SPGI GS MS BLK AXP ISRG NOW BKNG SYK ADP DE MDT PLD LRCX MU KLAC
PANW SNPS CDNS ANET REGN VRTX GILD ZTS CI ELV MMC CB PGR TJX SBUX NKE CMG MAR ORLY AZO ROST
ETN PH EMR ITW GD LMT NOC RTX BA UPS FDX COP EOG SLB MPC PSX NEE DUK SO AMT EQIX""".split()

CACHE = "swing_cache"


# ---------------------------------------------------------------- data
def fetch(ticker, years):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{ticker}_{years}y.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 20 * 3600:
        with open(path) as f:
            return json.load(f)
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
           f"?range={years}y&interval=1d&events=split,div")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        js = json.load(r)
    res = js["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose") or q["close"]
    bars = []
    for i, ts in enumerate(res["timestamp"]):
        o, h, l, c, a = q["open"][i], q["high"][i], q["low"][i], q["close"][i], adj[i]
        if None in (o, h, l, c, a) or c <= 0:
            continue
        k = a / c  # scale OHLC by the split/dividend adjustment factor
        d = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        bars.append([d, o * k, h * k, l * k, a])
    with open(path, "w") as f:
        json.dump(bars, f)
    time.sleep(0.4)  # be polite
    return bars


def synthetic(ticker, n=1260, seed=None):
    rnd = random.Random(seed if seed is not None else hash(ticker) & 0xFFFF)
    p, bars, drift = 100.0, [], rnd.uniform(-0.0002, 0.0008)
    for i in range(n):
        o = p * (1 + rnd.gauss(0, 0.004))
        c = o * (1 + rnd.gauss(drift, 0.016))
        h, l = max(o, c) * (1 + abs(rnd.gauss(0, 0.006))), min(o, c) * (1 - abs(rnd.gauss(0, 0.006)))
        bars.append([f"d{i:05d}", o, h, l, c])
        p = c
    return bars


# ---------------------------------------------------------------- indicators
def sma(vals, n):
    out, s = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(vals, n):
    out, k, e = [None] * len(vals), 2 / (n + 1), None
    for i, v in enumerate(vals):
        e = v if e is None else v * k + e * (1 - k)
        out[i] = e if i >= n - 1 else None
    return out


# ---------------------------------------------------------------- strategy
def trades_for(ticker, bars, a, spy_close=None):
    dates = [b[0] for b in bars]
    o = [b[1] for b in bars]; h = [b[2] for b in bars]
    l = [b[3] for b in bars]; c = [b[4] for b in bars]
    s50, s200, e21 = sma(c, 50), sma(c, 200), ema(c, a.ema_period)
    out, i = [], 220
    while i < len(bars) - 2:
        if not (s200[i] and s50[i]):
            i += 1; continue
        uptrend = c[i] > s200[i] and s50[i] > s200[i]
        touched = l[i] <= s50[i] * (1 + a.touch) and c[i] >= s50[i] * (1 - a.brk)
        extended = any(s50[j] and c[j] >= s50[j] * (1 + a.ext) for j in range(i - 20, i))
        if not (uptrend and touched and extended):
            i += 1; continue
        if a.rs is not None:
            # relative strength: stock's N-day return minus SPY's over the same dates
            j = i - a.rs_days
            s_now, s_then = spy_close.get(dates[i]), spy_close.get(dates[j])
            if not (s_now and s_then) or (c[i] / c[j] - s_now / s_then) < a.rs:
                i += 1; continue
        # enter next open
        e = i + 1
        entry = o[e]
        stop = entry * (1 - a.stop)
        peak, trailing, exit_px, x, reason = entry, False, None, e, "time"
        for x in range(e, min(e + a.max_days, len(bars))):
            # hard / trailing stop first (intraday, conservative ordering)
            level = max(stop, peak * (1 - a.trail)) if trailing else stop
            if l[x] <= level:
                exit_px = min(o[x], level) if x > e else level
                reason = "trail" if trailing and level > stop else "stop"
                break
            peak = max(peak, h[x])
            if peak >= entry * (1 + a.act):
                trailing = True
            if a.ema_exit and e21[x] and c[x] < e21[x] and x > e:
                exit_px, reason = c[x], "ema"
                break
        if exit_px is None:
            exit_px = c[x]
        out.append({"t": ticker, "in": dates[e], "out": dates[x], "entry": entry,
                    "exit": exit_px, "days": x - e + 1, "why": reason,
                    "ret": exit_px / entry - 1})
        i = x + 1  # one position per ticker at a time
    return out


def attach_spy(trades, spy):
    idx = {b[0]: k for k, b in enumerate(spy)}
    for t in trades:
        a, b = idx.get(t["in"]), idx.get(t["out"])
        t["spy"] = (spy[b][4] / spy[a][1] - 1) if a is not None and b is not None else None


# ---------------------------------------------------------------- reporting
def pct(x):
    return f"{x * 100:+.2f}%"


def summarize(trades, cost_bps, label):
    ts = [t for t in trades if t.get("spy") is not None]
    if not ts:
        print(f"{label}: no trades"); return
    c = cost_bps / 1e4
    net = [t["ret"] - c for t in ts]
    alpha = [t["ret"] - c - t["spy"] for t in ts]
    wins = sum(1 for r in net if r > 0)
    print(f"{label:<22} n={len(ts):>5}  avg net {pct(statistics.mean(net)):>8}  "
          f"median {pct(statistics.median(net)):>8}  vs SPY {pct(statistics.mean(alpha)):>8}  "
          f"win {wins / len(ts) * 100:4.1f}%  hold {statistics.mean(t['days'] for t in ts):4.1f}d")


def portfolio(trades, spy, a, cost_bps):
    """Simulate $capital with fixed $size per trade, capped by cash."""
    c = cost_bps / 1e4
    ev = sorted(trades, key=lambda t: t["in"])
    cash, opn, curve, skipped = a.capital, [], [], 0
    spy_close = {b[0]: b[4] for b in spy}
    for d in [b[0] for b in spy]:
        for t in [t for t in opn if t["out"] <= d]:
            cash += t["size"] * (1 + t["ret"] - c)
            opn.remove(t)
        for t in [t for t in ev if t["in"] == d]:
            if cash >= a.size:
                cash -= a.size
                opn.append(dict(t, size=a.size))
            else:
                skipped += 1
        curve.append((d, cash + sum(t["size"] for t in opn)))  # open at cost
    eq = [v for _, v in curve]
    peak, mdd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v); mdd = min(mdd, v / peak - 1)
    eq = eq[220:]  # skip indicator warm-up so dates match the SPY benchmark window
    yrs = len(eq) / 252
    tot = eq[-1] / eq[0] - 1
    spy_tot = spy[-1][4] / spy[220][4] - 1  # from first possible signal day
    print(f"\nPortfolio @ {cost_bps} bps: ${a.capital:,.0f} start, ${a.size:.0f}/trade, "
          f"{yrs:.1f} yrs")
    print(f"  strategy total {pct(tot)}  (CAGR {pct((1 + tot) ** (1 / yrs) - 1)})  "
          f"max drawdown {pct(mdd)}  skipped for cash: {skipped}")
    print(f"  SPY buy&hold   {pct(spy_tot)}  (CAGR {pct((1 + spy_tot) ** (1 / yrs) - 1)})")
    print("  Note: with small $/trade most capital sits idle, so total return understates")
    print("  the edge. 'vs SPY' per trade above is the fair skill comparison.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tickers", help="file with tickers (whitespace separated)")
    p.add_argument("--years", type=int, default=5)
    p.add_argument("--touch", type=float, default=0.01, help="low within this of SMA50")
    p.add_argument("--brk", type=float, default=0.02, help="close not below SMA50 by more")
    p.add_argument("--ext", type=float, default=0.05, help="was this far above SMA50 in last 20d")
    p.add_argument("--stop", type=float, default=0.07)
    p.add_argument("--act", type=float, default=0.05, help="trailing stop activation gain")
    p.add_argument("--trail", type=float, default=0.03)
    p.add_argument("--max-days", type=int, default=14)
    p.add_argument("--ema-exit", action="store_true")
    p.add_argument("--ema-period", type=int, default=21)
    p.add_argument("--rs", type=float, default=None,
                   help="only enter if stock beat SPY by at least this over --rs-days (e.g. 0 or 0.10)")
    p.add_argument("--rs-days", type=int, default=63)
    p.add_argument("--capital", type=float, default=2000)
    p.add_argument("--size", type=float, default=20)
    p.add_argument("--costs", default="0,10,30,50", help="round-trip bps to test")
    p.add_argument("--csv", default="swing_trades.csv")
    p.add_argument("--selftest", action="store_true")
    a = p.parse_args()

    universe = DEFAULT_UNIVERSE
    if a.tickers:
        universe = open(a.tickers).read().split()
    get = (lambda t: synthetic(t, 252 * a.years)) if a.selftest else (lambda t: fetch(t, a.years))

    spy = get("SPY")
    spy_close = {b[0]: b[4] for b in spy}
    trades, failed = [], []
    for k, t in enumerate(universe, 1):
        try:
            trades += trades_for(t, get(t), a, spy_close)
        except Exception as ex:
            failed.append(f"{t}({ex.__class__.__name__})")
        print(f"\r{k}/{len(universe)} tickers, {len(trades)} trades", end="", file=sys.stderr)
    print(file=sys.stderr)
    attach_spy(trades, spy)
    if failed:
        print("skipped:", " ".join(failed))

    costs = [int(x) for x in a.costs.split(",")]
    print(f"\nPullback swing study  {spy[220][0]} -> {spy[-1][0]}  "
          f"({len(universe)} tickers, exits: stop {a.stop:.0%}, trail {a.trail:.0%} after "
          f"+{a.act:.0%}, max {a.max_days}d{', EMA' + str(a.ema_period) if a.ema_exit else ''}"
          f"{f', RS>={a.rs:+.0%} over {a.rs_days}d' if a.rs is not None else ''})\n")
    for cb in costs:
        summarize(trades, cb, f"all, {cb} bps")
    # out-of-sample style split: first half vs second half of the period
    mid = spy[220 + (len(spy) - 220) // 2][0]
    print()
    summarize([t for t in trades if t["in"] < mid], costs[1] if len(costs) > 1 else 0, "first half")
    summarize([t for t in trades if t["in"] >= mid], costs[1] if len(costs) > 1 else 0, "second half")
    print("\nexit reasons:", {r: sum(1 for t in trades if t["why"] == r)
                              for r in ("stop", "trail", "ema", "time")})
    portfolio(trades, spy, a, costs[1] if len(costs) > 1 else 0)

    with open(a.csv, "w") as f:
        f.write("ticker,entry_date,exit_date,entry,exit,days,reason,ret,spy_ret\n")
        for t in trades:
            spy_s = "" if t["spy"] is None else f"{t['spy']:.5f}"
            f.write(f"{t['t']},{t['in']},{t['out']},{t['entry']:.4f},{t['exit']:.4f},"
                    f"{t['days']},{t['why']},{t['ret']:.5f},{spy_s}\n")
    print(f"\ntrades written to {a.csv}")
    print("Caveat: universe is today's large caps (survivorship bias) - treat results as an upper bound.")


if __name__ == "__main__":
    main()
