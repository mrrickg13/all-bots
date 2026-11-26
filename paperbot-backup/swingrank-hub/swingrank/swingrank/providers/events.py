"""Point-in-time event history: earnings surprises (Yahoo) and insider trades (OpenInsider).

Both carry a public timestamp, so they can be backfilled honestly: each event is usable only
from its "signal date", the trading evening on which SwingRank could first have known it.
  * earnings: announced before 6pm ET -> that evening; later -> the next business day
  * insider:  Form 4 filed before 6pm ET -> that evening; later -> the next business day
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import requests

from .alt import parse_openinsider  # noqa: F401

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS earnings (
  ticker TEXT, ann_ts TEXT, signal_date TEXT, eps_est REAL, eps_act REAL, surprise REAL,
  PRIMARY KEY (ticker, signal_date));
CREATE TABLE IF NOT EXISTS insider_trades (
  ticker TEXT, insider TEXT, side TEXT, value_usd REAL, filing_dt TEXT, signal_date TEXT, trade_date TEXT,
  PRIMARY KEY (ticker, insider, side, filing_dt, value_usd));
CREATE INDEX IF NOT EXISTS ix_insider_signal ON insider_trades (signal_date);
CREATE TABLE IF NOT EXISTS events_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS analyst_actions (
  ticker TEXT, date TEXT, firm TEXT, action TEXT, to_grade TEXT, from_grade TEXT,
  pt_action TEXT, pt_current REAL, pt_prior REAL, score INTEGER,
  PRIMARY KEY (ticker, date, firm, action, to_grade));
CREATE INDEX IF NOT EXISTS ix_analyst_date ON analyst_actions (date);
"""
NEXT_EARN_MAX_DAYS = 90    # business days; beyond this the next date is treated as unknown
ANALYST_WINDOW = 30        # calendar days
CUTOFF_HOUR = 18           # SwingRank runs ~6:40pm ET; anything later counts for the next evening
EARN_STALE_DAYS = 70       # trading days after which a surprise is "last quarter's news"
INSIDER_WINDOW = 30        # calendar days, same as the live factor

OI_RANGE = ("http://openinsider.com/screener?s=&o=&pl=&ph=&ll=&lh=&fd=-1&fdr={a}+-+{b}&td=0&tdr="
            "&fdlyl=&fdlyh=&daysago=&{side}=1&vl=&vh=&ocl=&och=&sic1=-1&sicl=100&sich=9999"
            "&grp=0&nfl=&nfh=&nil=&nih=&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0&cnt={cnt}&page={page}")
OI_CAP = 5000


def ensure(con) -> None:
    con.executescript(SCHEMA)


def _set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO events_meta VALUES (?,?)", (key, str(value)))


def get_meta(con, key):
    ensure(con)
    r = con.execute("SELECT value FROM events_meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def signal_date(ts) -> str:
    """Timestamp (any tz, or naive = ET) -> the evening it becomes known to SwingRank."""
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("America/New_York").tz_localize(None)
    d = t.normalize()
    if t.hour >= CUTOFF_HOUR:
        d += pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d += pd.Timedelta(days=1)
    return d.strftime("%Y-%m-%d")


# ------------------------------------------------------------- earnings

def parse_earnings(df: pd.DataFrame, ticker: str, now=None) -> pd.DataFrame:
    """yfinance get_earnings_dates() frame -> reported rows plus upcoming scheduled ones
    (eps_act empty). Past rows that never got an actual are dropped."""
    if df is None or len(df) == 0:
        return pd.DataFrame()
    cols = {c.lower(): c for c in df.columns}
    est = next((cols[c] for c in cols if "estimate" in c), None)
    act = next((cols[c] for c in cols if "reported" in c or "actual" in c), None)
    sur = next((cols[c] for c in cols if "surprise" in c), None)
    out = pd.DataFrame({"ann_ts": [str(i) for i in df.index]})
    out["ticker"] = ticker
    out["signal_date"] = [signal_date(i) for i in df.index]
    out["eps_est"] = pd.to_numeric(df[est], errors="coerce").values if est else np.nan
    out["eps_act"] = pd.to_numeric(df[act], errors="coerce").values if act else np.nan
    if sur:
        out["surprise"] = pd.to_numeric(df[sur], errors="coerce").values / 100.0     # Yahoo gives percent
    else:
        out["surprise"] = (out.eps_act - out.eps_est) / out.eps_est.abs()
    today = pd.Timestamp(now or datetime.now()).strftime("%Y-%m-%d")
    out = out[out.eps_act.notna() | (out.signal_date >= today)]
    return out[["ticker", "ann_ts", "signal_date", "eps_est", "eps_act", "surprise"]]


def parse_analyst(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """yfinance upgrades_downgrades -> one row per action with a +1 / 0 / -1 score:
    +1 upgrade or target raise, -1 downgrade or target cut."""
    if df is None or len(df) == 0:
        return pd.DataFrame()
    d = df.reset_index()
    low = {str(c).lower(): c for c in d.columns}
    def col(*names):
        return next((low[n] for n in low if any(k in n for k in names)), None)
    dc, fc, ac = col("date"), col("firm"), col("action")
    tg, fg = col("tograde", "to_grade", "to grade"), col("fromgrade", "from_grade", "from grade")
    pa, pcur, ppri = col("pricetargetaction"), col("currentpricetarget"), col("priorpricetarget")
    if dc is None:
        return pd.DataFrame()
    if pa is not None and ac is not None and pa == ac:     # 'action' also matched 'priceTargetAction'
        ac = next((low[n] for n in low if n == "action"), None)
    out = pd.DataFrame({
        "ticker": ticker,
        "date": pd.to_datetime(d[dc]).dt.strftime("%Y-%m-%d"),
        "firm": d[fc].astype(str) if fc else "",
        "action": d[ac].astype(str).str.lower() if ac else "",
        "to_grade": d[tg].astype(str) if tg else "",
        "from_grade": d[fg].astype(str) if fg else "",
        "pt_action": d[pa].astype(str) if pa else "",
        "pt_current": pd.to_numeric(d[pcur], errors="coerce") if pcur else np.nan,
        "pt_prior": pd.to_numeric(d[ppri], errors="coerce") if ppri else np.nan,
    })
    up = out.action.eq("up") | out.pt_action.str.contains("rais", case=False) | \
        (out.pt_current > out.pt_prior)
    down = out.action.eq("down") | out.pt_action.str.contains("lower", case=False) | \
        (out.pt_current < out.pt_prior)
    out["score"] = np.where(up & ~down, 1, np.where(down & ~up, -1, 0))
    return out


def fetch_yahoo_events(tickers: list[str], limit: int = 12, analyst: bool = True,
                       workers: int = 3, gap: float = 0.5) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Earnings dates (reported + scheduled) and, optionally, analyst actions, per ticker."""
    from .yahoo import _Throttle, _rate_limited, _yf
    yf = _yf()
    th = _Throttle(gap)
    earn, ana, failed = [], [], []

    def call(fn):
        for attempt in range(3):
            th.wait()
            try:
                return fn()
            except Exception as e:
                if _rate_limited(e):
                    th.cool_down(30 * (attempt + 1))
                    continue
                return None
        raise RuntimeError("rate limited")

    def one(t):
        tk = yf.Ticker(t)
        e = call(lambda: tk.get_earnings_dates(limit=limit))
        a = call(lambda: tk.upgrades_downgrades) if analyst else None
        return parse_earnings(e, t), parse_analyst(a, t)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, t): t for t in tickers}
        for n, f in enumerate(as_completed(futs), 1):
            try:
                e, a = f.result()
                if len(e):
                    earn.append(e)
                if len(a):
                    ana.append(a)
            except Exception:
                failed.append(futs[f])
            if n % 200 == 0:
                log.info("yahoo events: %d/%d tickers (%d failed)", n, len(tickers), len(failed))
    log.info("yahoo events: earnings for %d, analyst actions for %d tickers, %d failed",
             len(earn), len(ana), len(failed))
    return (pd.concat(earn, ignore_index=True) if earn else pd.DataFrame(),
            pd.concat(ana, ignore_index=True) if ana else pd.DataFrame())


def fetch_earnings(tickers: list[str], limit: int = 12, workers: int = 3, gap: float = 0.5) -> pd.DataFrame:
    return fetch_yahoo_events(tickers, limit, analyst=False, workers=workers, gap=gap)[0]


def save_earnings(con, df: pd.DataFrame) -> int:
    ensure(con)
    if df is None or df.empty:
        return 0
    today = datetime.now().strftime("%Y-%m-%d")
    with con:
        # scheduled dates move; drop this batch's old not-yet-reported rows before re-adding
        con.executemany("DELETE FROM earnings WHERE ticker=? AND eps_act IS NULL AND signal_date >= ?",
                        [(t, today) for t in df.ticker.unique()])
        con.executemany("INSERT OR REPLACE INTO earnings VALUES (?,?,?,?,?,?)", [
            (r.ticker, r.ann_ts, r.signal_date, *(None if pd.isna(v) else float(v) for v in (r.eps_est, r.eps_act, r.surprise)))
            for r in df.itertuples(index=False)])
        _set_meta(con, "earnings_updated", datetime.now().isoformat(timespec="seconds"))
    return len(df)


def save_analyst(con, df: pd.DataFrame) -> int:
    ensure(con)
    if df is None or df.empty:
        return 0
    with con:
        con.executemany("INSERT OR REPLACE INTO analyst_actions VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (r.ticker, r.date, r.firm, r.action, r.to_grade, r.from_grade, r.pt_action,
             None if pd.isna(r.pt_current) else float(r.pt_current),
             None if pd.isna(r.pt_prior) else float(r.pt_prior), int(r.score))
            for r in df.itertuples(index=False)])
        start = df.date.min()
        prev = get_meta(con, "analyst_start")
        _set_meta(con, "analyst_start", min(prev, start) if prev else start)
    return len(df)


GROWTH_COLS = ["eps_q_yoy", "eps_q_yoy_prev", "eps_accel", "eps_ttm_yoy"]
EPS_MIN_BASE = 0.05     # year-ago EPS below this -> growth % is meaningless (O'Neil's 1c-vs-10c warning)


def _growth(cur, prior):
    g = (cur - prior) / prior.abs()
    return g.where(prior >= EPS_MIN_BASE).clip(-1.0, 5.0)


def eps_growth_rows(rep: pd.DataFrame) -> pd.DataFrame:
    """Per reported quarter: YoY EPS growth for it and the quarter before, acceleration, and
    trailing-12-month growth. Rows must be consecutive quarters; a missing quarter blanks
    anything that would compare across the gap."""
    r = rep.sort_values(["ticker", "sd"]).drop_duplicates(["ticker", "sd"]).copy()
    g = r.groupby("ticker", sort=False)
    eps = r.eps_act
    sd = r.sd
    def lag(k):
        return g.eps_act.shift(k), g.sd.shift(k)
    e4, d4 = lag(4)
    ok4 = ((sd - d4).dt.days.between(300, 430))
    r["eps_q_yoy"] = _growth(eps, e4).where(ok4)
    r["eps_q_yoy_prev"] = g.eps_q_yoy.shift(1)
    _, d1 = lag(1)
    r["eps_q_yoy_prev"] = r.eps_q_yoy_prev.where((sd - d1).dt.days.between(45, 140))
    r["eps_accel"] = r.eps_q_yoy - r.eps_q_yoy_prev
    ttm = g.eps_act.rolling(4, min_periods=4).sum().reset_index(level=0, drop=True)
    r["ttm"] = ttm
    t4 = r.groupby("ticker", sort=False).ttm.shift(4)
    _, d7 = lag(7)
    ok8 = ok4 & (sd - d7).dt.days.between(600, 800)
    r["eps_ttm_yoy"] = _growth(r.ttm, t4).where(ok8)
    return r


def earnings_panel(con, dates: list[str], tickers: list[str]) -> pd.DataFrame:
    """MultiIndex (asof, ticker): earnings_surprise (latest report, while fresh),
    days_since_earnings (trading days), days_to_earnings (business days to the next report)."""
    ensure(con)
    e = pd.read_sql("SELECT ticker, signal_date, eps_act, surprise FROM earnings", con)
    if e.empty or not dates:
        return pd.DataFrame()
    e = e[e.ticker.isin(set(tickers))].copy()
    days = pd.DatetimeIndex(sorted(pd.to_datetime(dates)))
    e["sd"] = pd.to_datetime(e.signal_date)
    grid = pd.DataFrame({"asof": np.repeat(days, len(tickers)),
                         "ticker": np.tile(np.array(tickers, dtype=object), len(days))})
    grid["dpos"] = np.repeat(np.arange(len(days)), len(tickers))
    grid = grid.sort_values("dpos")

    rep = eps_growth_rows(e[e.eps_act.notna()])
    rep["epos"] = days.searchsorted(rep.sd)                 # first panel day on/after the report
    rep = rep.sort_values("epos")
    m = pd.merge_asof(grid, rep[["ticker", "epos", "surprise", *GROWTH_COLS]],
                      left_on="dpos", right_on="epos", by="ticker", direction="backward")
    m["days_since_earnings"] = (m.dpos - m.epos).astype(float)
    m["earnings_surprise"] = m.surprise.where(m.days_since_earnings <= EARN_STALE_DAYS)
    m["days_since_earnings"] = m.days_since_earnings.where(m.epos.notna())
    for c in GROWTH_COLS:                                   # quarterly numbers: stale after ~1 quarter
        m[c] = m[c].where(m.days_since_earnings <= EARN_STALE_DAYS)

    nxt = e[["ticker", "sd"]].sort_values("sd")
    m = m.sort_values("asof")
    m = pd.merge_asof(m, nxt.rename(columns={"sd": "next_sd"}), left_on="asof", right_on="next_sd",
                      by="ticker", direction="forward", allow_exact_matches=False)
    ok = m.next_sd.notna()
    dte = pd.Series(np.nan, index=m.index)
    dte[ok] = np.busday_count(m.loc[ok, "asof"].values.astype("datetime64[D]"),
                              m.loc[ok, "next_sd"].values.astype("datetime64[D]"))
    m["days_to_earnings"] = dte.where(dte <= NEXT_EARN_MAX_DAYS)
    m["asof"] = m["asof"].dt.strftime("%Y-%m-%d")
    return m.set_index(["asof", "ticker"])[["earnings_surprise", "days_since_earnings", "days_to_earnings",
                                            *GROWTH_COLS]].sort_index()


def analyst_panel(con, dates: list[str], tickers: list[str]) -> pd.DataFrame:
    """MultiIndex (asof, ticker): analyst_net_30d = upgrades + target raises - downgrades - cuts
    dated within the last 30 days. Zero where covered but no actions."""
    ensure(con)
    start = get_meta(con, "analyst_start")
    if not start or not dates:
        return pd.DataFrame()
    a = pd.read_sql("SELECT ticker, date, score FROM analyst_actions WHERE score != 0", con)
    a = a[a.ticker.isin(set(tickers))].sort_values("date").reset_index(drop=True)
    ad = a.date.to_numpy()
    first_ok = (pd.Timestamp(start) + pd.Timedelta(days=ANALYST_WINDOW)).strftime("%Y-%m-%d")
    frames = []
    for d in sorted(dates):
        if d < first_ok:
            continue
        lo = (pd.Timestamp(d) - pd.Timedelta(days=ANALYST_WINDOW)).strftime("%Y-%m-%d")
        w = a.iloc[np.searchsorted(ad, lo, side="right"):np.searchsorted(ad, d, side="right")]
        f = pd.DataFrame(0.0, index=pd.Index(tickers, name="ticker"), columns=["analyst_net_30d"])
        if len(w):
            f["analyst_net_30d"] = w.groupby("ticker").score.sum().reindex(f.index).fillna(0)
        f.insert(0, "asof", d)
        frames.append(f.reset_index())
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames).set_index(["asof", "ticker"]).sort_index()


# -------------------------------------------------------------- insider

def _fmt(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def fetch_insider_range(a: date, b: date, code: str) -> pd.DataFrame:
    """All P or S filings with filing date in [a, b], reading every results page."""
    from .alt import fetch_openinsider_pages
    side = "xp" if code == "P" else "xs"
    df = fetch_openinsider_pages(
        lambda pg: OI_RANGE.format(a=_fmt(a), b=_fmt(b), side=side, cnt=OI_CAP, page=pg), code, pause=1.5)
    return pd.DataFrame() if df is None else df


def save_insider(con, df: pd.DataFrame) -> int:
    ensure(con)
    if df is None or df.empty:
        return 0
    df = df.dropna(subset=["filing_dt", "ticker"]).copy()
    df["signal_date"] = [signal_date(x) for x in df.filing_dt]
    with con:
        con.executemany("INSERT OR IGNORE INTO insider_trades VALUES (?,?,?,?,?,?,?)", [
            (r.ticker, r.insider, r.side, None if pd.isna(r.value_usd) else float(r.value_usd),
             str(r.filing_dt), r.signal_date, None if r.trade_date is None else str(r.trade_date))
            for r in df.itertuples(index=False)])
    return len(df)


def backfill_insider(con, start: date, end: date, chunk_days: int = 30) -> int:
    ensure(con)
    n, a = 0, start
    while a <= end:
        b = min(a + timedelta(days=chunk_days - 1), end)
        for code in ("P", "S"):
            df = fetch_insider_range(a, b, code)
            n += save_insider(con, df)
            log.info("insider: %s %s–%s: %d filings", code, a, b, len(df))
        a = b + timedelta(days=1)
    with con:
        prev = get_meta(con, "insider_start")
        _set_meta(con, "insider_start", min(prev, start.isoformat()) if prev else start.isoformat())
        _set_meta(con, "insider_end", max(get_meta(con, "insider_end") or "", end.isoformat()))
    return n


def note_insider_coverage(con, day: str) -> None:
    """Called nightly after the live fetch is saved, so coverage keeps extending."""
    ensure(con)
    with con:
        if get_meta(con, "insider_start") is None:
            _set_meta(con, "insider_start", (pd.Timestamp(day) - pd.Timedelta(days=INSIDER_WINDOW)).strftime("%Y-%m-%d"))
        _set_meta(con, "insider_end", max(get_meta(con, "insider_end") or "", day))


def insider_panel(con, dates: list[str], tickers: list[str]) -> pd.DataFrame:
    """MultiIndex (asof, ticker): insider_cluster_30d, insider_net_buy_usd — same definitions as the
    live factors, windowed by signal date. Zero where covered but no trades; absent where not covered."""
    ensure(con)
    start, end = get_meta(con, "insider_start"), get_meta(con, "insider_end")
    if not start or not dates:
        return pd.DataFrame()
    tr = pd.read_sql("SELECT ticker, insider, side, value_usd, signal_date FROM insider_trades", con)
    tr = tr[tr.ticker.isin(set(tickers))].sort_values("signal_date").reset_index(drop=True)
    sd = tr.signal_date.to_numpy()
    first_ok = (pd.Timestamp(start) + pd.Timedelta(days=INSIDER_WINDOW)).strftime("%Y-%m-%d")
    frames = []
    for d in sorted(dates):
        if d < first_ok or d > (pd.Timestamp(end) + pd.Timedelta(days=3)).strftime("%Y-%m-%d"):
            continue
        lo = (pd.Timestamp(d) - pd.Timedelta(days=INSIDER_WINDOW)).strftime("%Y-%m-%d")
        w = tr.iloc[np.searchsorted(sd, lo, side="right"):np.searchsorted(sd, d, side="right")]
        f = pd.DataFrame(0.0, index=pd.Index(tickers, name="ticker"),
                         columns=["insider_cluster_30d", "insider_net_buy_usd"])
        if len(w):
            b, s = w[w.side == "P"], w[w.side == "S"]
            f["insider_cluster_30d"] = b.groupby("ticker").insider.nunique().reindex(f.index).fillna(0)
            net = b.groupby("ticker").value_usd.sum().sub(s.groupby("ticker").value_usd.sum(), fill_value=0)
            f["insider_net_buy_usd"] = net.reindex(f.index).fillna(0)
        f.insert(0, "asof", d)
        frames.append(f.reset_index())
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames).set_index(["asof", "ticker"]).sort_index()


def fingerprint(con) -> str:
    """Changes whenever event data changes — part of the research cache key."""
    ensure(con)
    a = con.execute("SELECT COUNT(*), MAX(date) FROM analyst_actions").fetchone()
    e = con.execute("SELECT COUNT(*), MAX(signal_date) FROM earnings").fetchone()
    i = con.execute("SELECT COUNT(*), MAX(signal_date) FROM insider_trades").fetchone()
    return f"e{e}i{i}a{a}{get_meta(con, 'insider_start')}"
