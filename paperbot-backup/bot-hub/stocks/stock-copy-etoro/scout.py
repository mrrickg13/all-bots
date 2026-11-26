"""Rank eToro investors and keep a watchlist of the best US-stock traders."""
from datetime import date, datetime, timedelta, timezone

from concurrent.futures import ThreadPoolExecutor
import math
import time

import config
import prices
from db import DB, now
from etoro import AuthError, EToro, OptedOut, is_us_equity
from watchdog import alive


PERIOD_DAYS = {"OneMonthAgo": 30, "TwoMonthsAgo": 61, "ThreeMonthsAgo": 91, "SixMonthsAgo": 182,
               "OneYearAgo": 365, "LastTwoYears": 730}


def _recent(ts, days):
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return t >= datetime.now(timezone.utc) - timedelta(days=days)
    except Exception:
        return True  # unknown -> don't exclude


def portfolio_profile(api: EToro, username):
    """Share of portfolio in US equities and in leveraged positions."""
    book = api.live_portfolio(username)
    pos = book.get("positions") or []
    if not pos:
        return {"us_pct": 0.0, "lev_pct": 0.0, "n": 0}
    inst = api.instruments([p["instrumentId"] for p in pos])
    tot = sum(p.get("investmentPct") or 0 for p in pos) or 1
    us = sum(p.get("investmentPct") or 0 for p in pos if is_us_equity(inst.get(p["instrumentId"])))
    lev = sum(p.get("investmentPct") or 0 for p in pos if (p.get("leverage") or 1) > config.MAX_LEVERAGE)
    return {"us_pct": us / tot, "lev_pct": lev / tot, "n": len(pos)}


def bench_returns(days):
    """{date: daily return} for BENCH over the last `days` calendar days."""
    bars = prices.daily(config.BENCH, days + 10)
    out, prev = {}, None
    for t, o, h, l, c in bars:
        d = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
        if prev:
            out[d] = c / prev - 1
        prev = c
    return out


def risk_stats(gains, bench):
    """Trader's account returns vs the benchmark -> beta, alpha (annual), info ratio, from weekly returns.

    Trader days that fall between two benchmark trading days (weekends, holidays - crypto
    holders) are compounded into the next trading day so both series line up.
    """
    g = sorted(gains)
    days = sorted(bench)
    pairs, pair_days, i = [], [], 0
    while i < len(g) and days and g[i][0] <= days[0]:
        i += 1                                   # before the first benchmark return: no pair
    for d in days[1:] if days else []:
        acc, got = 1.0, False
        while i < len(g) and g[i][0] <= d:
            acc *= 1 + g[i][1]
            got = True
            i += 1
        if got:
            pairs.append((acc - 1, bench[d]))
            pair_days.append(d)
    if len(pairs) < config.MIN_HISTORY_DAYS:
        return None
    # Daily stamps from eToro and Yahoo can sit a day apart (time zones, when eToro books the
    # day), which makes a trader look unrelated to the market. Weekly returns don't care.
    weeks = {}
    for d, (r, b) in zip(pair_days, pairs):
        k = date.fromisoformat(d).isocalendar()[:2]
        w = weeks.setdefault(k, [1.0, 1.0])
        w[0] *= 1 + r
        w[1] *= 1 + b
    wk = [(x - 1, y - 1) for x, y in weeks.values()]
    n = len(wk)
    rt = [p[0] for p in wk]
    bt = [p[1] for p in wk]
    mr, mb = sum(rt) / n, sum(bt) / n
    vb = sum((b - mb) ** 2 for b in bt) / (n - 1)
    vr = sum((r - mr) ** 2 for r in rt) / (n - 1)
    if vb <= 0 or vr <= 0:
        return None
    cov = sum((r - mr) * (b - mb) for r, b in zip(rt, bt)) / (n - 1)
    beta = cov / vb
    alpha = mr - beta * mb
    resid = [r - beta * b for r, b in zip(rt, bt)]
    mres = sum(resid) / n
    sres = math.sqrt(sum((x - mres) ** 2 for x in resid) / (n - 1)) or 1e-9
    total = math.prod(1 + r for r, _ in pairs) - 1

    def corr(lag):                     # daily correlation, trader shifted `lag` days vs market
        xs = [pairs[i][0] for i in range(max(0, lag), len(pairs) + min(0, lag))]
        ys = [pairs[i - lag][1] for i in range(max(0, lag), len(pairs) + min(0, lag))]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sx = math.sqrt(sum((x - mx) ** 2 for x in xs)) or 1e-9
        sy = math.sqrt(sum((y - my) ** 2 for y in ys)) or 1e-9
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sx / sy
    return {"beta": beta, "alpha": alpha * 52, "ir": alpha / sres * math.sqrt(52), "days": len(pairs),
            "ret": total, "corr": cov / math.sqrt(vb * vr), "lag": max((-1, 0, 1), key=corr)}


def keys_ok(api, tries=4, wait=90):
    """eToro sometimes answers 401 for a while under heavy use (two processes on one key);
    only give up on the keys if a plain call keeps failing for several minutes."""
    for k in range(tries):
        try:
            return api.check()
        except AuthError:
            if k == tries - 1:
                raise
            print(f"  eToro answered 401 to a plain call - waiting {wait}s and retrying ({k + 1}/{tries - 1})",
                  flush=True)
            time.sleep(wait)


def run_scout(db: DB, api: EToro):
    rows = []
    for page in range(1, config.SCOUT_PAGES + 1):
        res = api.rankings(config.SCOUT_PERIOD, page=page, page_size=100, sort=config.SCOUT_SORT,
                           riskScoreMin=1, riskScoreMax=config.MAX_RISK, gainMin=0)
        rows += res.get("results", [])
        if not res.get("pagination", {}).get("hasNext"):
            break

    # rank on return ABOVE the benchmark over the same window: in a rally everyone long tech has a
    # big raw gain, so raw gain mostly measures how much tech they held
    days = PERIOD_DAYS.get(config.SCOUT_PERIOD)
    bench = (prices.period_return(config.BENCH, days) if days else None) or 0.0

    cands = []
    for r in rows:
        # eToro: gain is a decimal fraction (0.1234 = 12.34%, per its API docs);
        # peakToValley comes in percent (-19.78 = 19.78%) - store both as fractions
        gain = r.get("gain") or 0
        dd = abs(r.get("peakToValley") or 0) / 100
        risk = r.get("riskScore") or 0          # 0 = unrated
        if r.get("type") not in (None, "trader"):
            continue
        if not 1 <= risk <= config.MAX_RISK:
            continue
        if (r.get("trades") or 0) < config.MIN_TRADES or dd > config.MAX_DRAWDOWN:
            continue
        if gain <= 0 or not _recent(r.get("lastActivity", ""), config.ACTIVE_DAYS):
            continue
        r["gain"], r["_dd"] = gain, dd
        # excess return per unit of drawdown; gain capped so 1000%-on-2-trades outliers don't dominate.
        # (No win-rate bonus: a high win rate mostly marks traders who never sell their losers.)
        excess = min(gain, 3.0) - bench
        r["_base"] = excess / max(dd, 0.05) if excess > 0 else excess
        r["_excess"] = excess
        cands.append(r)
    use_alpha = config.SCOUT_SCORE == "alpha"
    bench_d = {}
    if use_alpha:
        bench_d = bench_returns(max(days or 365, 200))
        if len(bench_d) < config.MIN_HISTORY_DAYS:
            db.log(f"Scout: no {config.BENCH} price history - ranking on excess return this time", "warn")
            use_alpha = False
    # pre-rank on return per unit of drawdown (not vs benchmark: that favours the most aggressive)
    cands.sort(key=lambda r: -(min(r["gain"], 3.0) / max(r["_dd"], 0.05)) if use_alpha else -r["_base"])
    hist_from = (datetime.now(timezone.utc) - timedelta(days=max(days or 365, 200))).date().isoformat()
    hist_to = datetime.now(timezone.utc).date().isoformat()
    stats = {}

    def profile(r):
        try:
            prof = portfolio_profile(api, r["username"])
            if use_alpha and prof["us_pct"] >= config.MIN_US_PCT:
                prof["risk"] = risk_stats(api.gain_history(r["username"], hist_from, hist_to), bench_d)
            return r, prof, None
        except Exception as ex:
            return r, None, ex

    picked = []
    pool = cands[: config.SCOUT_POOL or config.WATCH_COUNT * 5]
    batch = max(1, config.POLL_WORKERS) * 2
    with ThreadPoolExecutor(max_workers=max(1, config.POLL_WORKERS)) as ex:
        for i in range(0, len(pool), batch):
            alive()
            for r, prof, err in ex.map(profile, pool[i:i + batch]):   # results come back in rank order
                if len(picked) >= config.WATCH_COUNT and not use_alpha:
                    break
                if isinstance(err, OptedOut):
                    continue
                if isinstance(err, AuthError):
                    keys_ok(api)  # keys bad -> raises; otherwise this one portfolio is restricted
                    print(f"  skip {r['username']}: portfolio returned 401", flush=True)
                    continue
                if err is not None:
                    print(f"  skip {r['username']}: {err}", flush=True)
                    continue
                if prof["us_pct"] < config.MIN_US_PCT or prof["lev_pct"] > 0.5:
                    continue
                r["_us"] = prof["us_pct"]
                if use_alpha:
                    st = prof.get("risk")
                    if not st:
                        stats[r["username"]] = "short history"
                        continue
                    stats[r["username"]] = st
                    if st["beta"] > config.MAX_BETA or st["alpha"] < config.MIN_ALPHA or st["corr"] < config.MIN_CORR:
                        continue
                    r["_score"] = st["ir"]
                else:
                    r["_score"] = r["_base"] * (prof["us_pct"] if r["_base"] > 0 else 1)
                picked.append(r)
            print(f"  scout: checked {min(i + batch, len(pool))}/{len(pool)}, qualified {len(picked)}", flush=True)
    if use_alpha:
        # every candidate in the pool was measured; keep the best by information ratio
        picked.sort(key=lambda r: -r["_score"])
        picked = picked[: config.WATCH_COUNT]
        meas = [s for s in stats.values() if isinstance(s, dict)]
        print(f"\n  measured {len(meas)}: beta over {config.MAX_BETA:g} {sum(s['beta'] > config.MAX_BETA for s in meas)}, "
              f"alpha under {config.MIN_ALPHA * 100:g}%/yr {sum(s['alpha'] < config.MIN_ALPHA and s['beta'] <= config.MAX_BETA for s in meas)}, "
              f"corr under {config.MIN_CORR:g} {sum(s['corr'] < config.MIN_CORR and s['alpha'] >= config.MIN_ALPHA and s['beta'] <= config.MAX_BETA for s in meas)}, "
              f"short history {sum(s == 'short history' for s in stats.values())}")
        lags = [s["lag"] for s in meas]
        print(f"  daily stamps line up best at: same day {lags.count(0)}, trader a day late {lags.count(1)}, "
              f"a day early {lags.count(-1)}  (weekly returns are used, so this only explains the numbers)")
        print(f"  {'trader':<20}{'beta':>6}{'corr':>6}{'alpha/yr':>10}{'IR':>6}{'1y ret':>8}")
        for r in picked:
            s = stats[r["username"]]
            print(f"  {r['username'][:19]:<20}{s['beta']:>6.2f}{s['corr']:>6.2f}{s['alpha'] * 100:>+9.1f}%{s['ir']:>6.2f}{s['ret'] * 100:>+7.0f}%")

    keep = {r["username"] for r in picked}
    have = db.q("SELECT COUNT(*) n FROM watchlist WHERE active=1")[0]["n"]
    if have and len(picked) < max(1, config.WATCH_COUNT // 4):
        # a thin result is almost always an eToro hiccup (empty rankings, timeouts), not a real
        # change in who's good - keep the current watchlist rather than wiping it
        db.set("last_scout", now())
        db.log(f"Scout: only {len(picked)} picked ({len(rows)} ranked, {len(cands)} passed filters) - "
               f"keeping the current {have} traders", "warn")
        return picked
    db.x("UPDATE watchlist SET active=0")
    for col in ("beta", "alpha"):
        try:
            db.c.execute(f"ALTER TABLE watchlist ADD COLUMN {col} REAL")
        except Exception:
            pass
    for r in picked:
        db.x("""INSERT INTO watchlist(username,score,gain,risk,drawdown,win_ratio,trades,us_pct,copiers,added_at,active)
                VALUES(?,?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(username) DO UPDATE SET score=excluded.score, gain=excluded.gain,
                  risk=excluded.risk, drawdown=excluded.drawdown, win_ratio=excluded.win_ratio,
                  trades=excluded.trades, us_pct=excluded.us_pct, copiers=excluded.copiers, active=1""",
             (r["username"], round(r["_score"], 3), r["gain"], r.get("riskScore"), r["_dd"],
              r.get("winRatio"), r.get("trades"), round(r["_us"], 3), r.get("copiers"), now()))
    for r in picked:
        s = stats.get(r["username"])
        if isinstance(s, dict):
            db.x("UPDATE watchlist SET beta=?, alpha=? WHERE username=?", (s["beta"], s["alpha"], r["username"]))
    db.set("last_scout", now())
    db.log(f"Scout ({'alpha' if use_alpha else 'excess'}): {len(rows)} ranked, {len(cands)} passed filters "
           f"({sum(r['_excess'] > 0 for r in cands)} beat {config.BENCH}'s {bench * 100:+.0f}%), watching {len(keep)}: "
           + ", ".join(sorted(keep)))
    return picked
