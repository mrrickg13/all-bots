"""Rank eToro investors and keep a watchlist of the best US-stock traders."""
from datetime import datetime, timedelta, timezone

from concurrent.futures import ThreadPoolExecutor

import config
from db import DB, now
from etoro import AuthError, EToro, OptedOut, is_us_equity
from watchdog import alive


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


def run_scout(db: DB, api: EToro):
    rows = []
    for page in range(1, config.SCOUT_PAGES + 1):
        res = api.rankings(config.SCOUT_PERIOD, page=page, page_size=100, sort=config.SCOUT_SORT,
                           riskScoreMin=1, riskScoreMax=config.MAX_RISK, gainMin=0)
        rows += res.get("results", [])
        if not res.get("pagination", {}).get("hasNext"):
            break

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
        # cap gain so 1000%-on-2-trades outliers don't dominate
        r["_base"] = (min(gain, 3.0) / max(dd, 0.05)) * ((r.get("winRatio") or 50) / 50)
        cands.append(r)
    cands.sort(key=lambda r: -r["_base"])

    def profile(r):
        try:
            return r, portfolio_profile(api, r["username"]), None
        except Exception as ex:
            return r, None, ex

    picked = []
    pool = cands[: config.WATCH_COUNT * 4]
    batch = max(1, config.POLL_WORKERS) * 2
    with ThreadPoolExecutor(max_workers=max(1, config.POLL_WORKERS)) as ex:
        for i in range(0, len(pool), batch):
            alive()
            for r, prof, err in ex.map(profile, pool[i:i + batch]):   # results come back in rank order
                if len(picked) >= config.WATCH_COUNT:
                    break
                if isinstance(err, OptedOut):
                    continue
                if isinstance(err, AuthError):
                    api.check()   # keys bad -> raises; otherwise this one portfolio is restricted
                    print(f"  skip {r['username']}: portfolio returned 401", flush=True)
                    continue
                if err is not None:
                    print(f"  skip {r['username']}: {err}", flush=True)
                    continue
                if prof["us_pct"] < config.MIN_US_PCT or prof["lev_pct"] > 0.5:
                    continue
                r["_us"] = prof["us_pct"]
                r["_score"] = r["_base"] * prof["us_pct"]
                picked.append(r)
            if len(picked) >= config.WATCH_COUNT:
                break
            print(f"  scout: checked {min(i + batch, len(pool))}/{len(pool)}, picked {len(picked)}", flush=True)

    keep = {r["username"] for r in picked}
    db.x("UPDATE watchlist SET active=0")
    for r in picked:
        db.x("""INSERT INTO watchlist(username,score,gain,risk,drawdown,win_ratio,trades,us_pct,copiers,added_at,active)
                VALUES(?,?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(username) DO UPDATE SET score=excluded.score, gain=excluded.gain,
                  risk=excluded.risk, drawdown=excluded.drawdown, win_ratio=excluded.win_ratio,
                  trades=excluded.trades, us_pct=excluded.us_pct, copiers=excluded.copiers, active=1""",
             (r["username"], round(r["_score"], 3), r["gain"], r.get("riskScore"), r["_dd"],
              r.get("winRatio"), r.get("trades"), round(r["_us"], 3), r.get("copiers"), now()))
    db.set("last_scout", now())
    db.log(f"Scout: {len(rows)} ranked, {len(cands)} passed filters, watching {len(keep)}: "
           + ", ".join(sorted(keep)))
    return picked
