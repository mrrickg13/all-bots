"""Pre-earnings expectations: what the data and the crowd expect before a company reports.

For each stock reporting within EXPECT_DAYS:
  data   estimate revisions into the report, analyst actions in the last 14 days, the company's
         own beat history (last 8 quarters), the move options price in vs its usual move
  crowd  news headlines, Yahoo headlines, StockTwits, Reddit, X search, the elite traders' posts —
         each post labelled beat / miss / neutral / irrelevant (Claude API if ANTHROPIC_API_KEY is
         set, keyword rules otherwise), combined into a crowd score from −1 (expects a miss) to +1

Everything is stored point-in-time, so after each report `grade()` can check what the signals
said beforehand against what actually happened (surprise and the 2-day price reaction). These
signals cannot be backtested — no free archive of old posts exists — so the scorecard built
from here on is the only evidence for or against them.
"""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

from . import storage
from .config import db_path
from .providers import chatter

log = logging.getLogger(__name__)

EXPECT_DAYS = int(os.environ.get("SWINGRANK_EXPECT_DAYS", 14))
MAX_TICKERS = int(os.environ.get("SWINGRANK_EXPECT_MAX", 300))
SOURCE_WEIGHT = {"x_elite": 2.0, "news": 1.0, "yahoo": 1.0, "x": 1.0, "reddit": 1.0, "stocktwits": 0.5}
LLM_MODEL = os.environ.get("SWINGRANK_LLM_MODEL", "claude-haiku-5-5")

SCHEMA = """
CREATE TABLE IF NOT EXISTS expect_posts (
  source TEXT, id TEXT, ticker TEXT, created TEXT, author TEXT, text TEXT, url TEXT, tag TEXT,
  label TEXT, labeler TEXT, collected TEXT, PRIMARY KEY (source, id, ticker));
CREATE INDEX IF NOT EXISTS ix_expect_posts_t ON expect_posts (ticker, created);
CREATE TABLE IF NOT EXISTS expectations (
  asof TEXT, ticker TEXT, earn_date TEXT, days_to INTEGER,
  est_rev_7d REAL, est_rev_30d REAL, analyst_net_14d REAL,
  beat_rate_8q REAL, avg_surprise_8q REAL, n_hist INTEGER, hist_move REAL, implied_move REAL, move_ratio REAL,
  crowd_score REAL, crowd_n INTEGER, by_source TEXT, summary TEXT, labeler TEXT,
  PRIMARY KEY (asof, ticker));
"""

FACTOR_MAP = {"pre_crowd": "crowd_score", "pre_est_rev_7d": "est_rev_7d", "pre_beat_rate": "beat_rate_8q",
              "pre_analyst_14d": "analyst_net_14d", "pre_move_ratio": "move_ratio"}


def ensure(con):
    con.executescript(SCHEMA)


# ------------------------------------------------------------ labelling

BEAT_WORDS = [
    (r"\bbeat(s|ing)? (and|&) raise", 3), (r"\bblow(out|s out)\b", 2), (r"\bcrush(es|ed|ing)?\b", 2),
    (r"\bbeat(s)?\b", 1.5), (r"\btop(s|ped)? (estimates|expectations)\b", 2), (r"\bupside\b", 1),
    (r"\braise[sd]? (guidance|outlook|forecast)\b", 2), (r"\bguid(e|ance) (up|higher)\b", 2),
    (r"\bstrong (quarter|demand|results|sales)\b", 1.5), (r"\bbullish\b", 1), (r"\bcalls?\b", 0.5),
    (r"\bupgrade[sd]?\b", 1), (r"\bprice target (raised|hike|increase)", 1.5), (r"\b(rip|moon|squeeze)\b", 0.5),
    (r"🚀", 0.5), (r"\boutperform\b", 0.5), (r"\brecord (revenue|quarter|sales)\b", 1),
]
MISS_WORDS = [
    (r"\bmiss(es|ed|ing)?\b", 1.5), (r"\bdisappoint", 2), (r"\bcut[s]? (guidance|outlook|forecast)\b", 2),
    (r"\bguid(e|ance) (down|lower)\b", 2), (r"\blower(ed)? (guidance|outlook)\b", 2), (r"\bweak(er|ness)?\b", 1),
    (r"\bbearish\b", 1), (r"\bputs?\b", 0.5), (r"\bdowngrade[sd]?\b", 1), (r"\bprice target (cut|lowered)", 1.5),
    (r"\bwarn(s|ing)?\b", 1.5), (r"\bslowdown\b", 1), (r"\bshort(ing)?\b", 0.5), (r"\b(dump|tank|crater)", 1),
    (r"\bheadwinds?\b", 1), (r"\bbelow (estimates|expectations)\b", 2),
]


def keyword_label(text: str, tag: str = "") -> str:
    t = text.lower()
    b = sum(w for p, w in BEAT_WORDS if re.search(p, t))
    m = sum(w for p, w in MISS_WORDS if re.search(p, t))
    if tag == "bullish":
        b += 1
    elif tag == "bearish":
        m += 1
    if b >= 1 and b >= m * 1.5:
        return "beat"
    if m >= 1 and m >= b * 1.5:
        return "miss"
    return "neutral"


def llm_labels(posts: list[dict], ticker: str, name: str | None, earn_date: str | None) -> tuple[dict, str] | None:
    """{post_key: label}, summary — or None if no key / the call failed."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not posts:
        return None
    lines = [f'[{i}] ({p["source"]}{", tagged " + p["tag"] if p.get("tag") else ""}) {p["text"][:300]}'
             for i, p in enumerate(posts[:80])]
    who = f"{name} ({ticker})" if name else ticker
    prompt = (
        f"These are recent posts and headlines mentioning {who}, which reports earnings"
        f"{' on ' + earn_date if earn_date else ' soon'}.\n"
        "Label each by what it implies about the UPCOMING report or the stock's reaction to it:\n"
        "  beat = expects results/guidance above expectations, or a positive reaction\n"
        "  miss = expects results/guidance below expectations, or a negative reaction\n"
        "  neutral = about this company's report but no lean either way\n"
        "  irrelevant = not about this company, or not about its prospects\n"
        "Count sarcasm by its real meaning. Past results already reported are 'neutral' unless they "
        "argue for the next report.\n"
        'Reply with ONLY this JSON object and nothing else: {"labels": {"0": "beat", "1": "neutral", ...}, '
        '"summary": "<one sentence on what people expect and why>"}. Use the bare post numbers as keys.\n\n'
        + "\n".join(lines))
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=90, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": LLM_MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        body = r.json()
        text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
    except Exception as e:
        log.warning("expect: Claude call failed for %s (%s) — using keyword rules", ticker, e)
        return None
    labels, summary = parse_llm_reply(text, posts[:80])
    if not labels:
        log.warning("expect: couldn't read Claude's reply for %s (stop: %s): %r — using keyword rules",
                    ticker, body.get("stop_reason"), text[:200])
        return None
    return labels, summary


def parse_llm_reply(text: str, posts: list[dict]) -> tuple[dict, str]:
    """Tolerant: labels as {"0": ..}, {"[0]": ..}, {0: ..} or a list in post order; JSON may be
    wrapped in prose or ```fences```, or cut off (then the labels that did arrive are kept)."""
    t = re.sub(r"```(?:json)?", "", text or "")
    data = None
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
        except ValueError:
            data = None
    if data is None:                                   # truncated: salvage "n": "label" pairs
        pairs = re.findall(r'"\[?(\d+)\]?"\s*:\s*"(beat|miss|neutral|irrelevant)"', t, re.I)
        data = {"labels": {k: v for k, v in pairs}}
        sm = re.search(r'"summary"\s*:\s*"([^"]*)', t)
        data["summary"] = sm.group(1) if sm else ""
    raw = data.get("labels") if isinstance(data, dict) else None
    if isinstance(raw, list):
        raw = {str(i): v for i, v in enumerate(raw)}
    raw = {re.sub(r"[\[\]\s]", "", str(k)): v for k, v in (raw or {}).items()}
    labels = {}
    for i, p in enumerate(posts):
        lab = str(raw.get(str(i), "")).lower().strip()
        if lab in ("beat", "miss", "neutral", "irrelevant"):
            labels[_key(p)] = lab
    return labels, str((data or {}).get("summary") or "")[:400]


def _key(p: dict) -> str:
    return f'{p["source"]}:{p["id"]}'


def crowd_score(posts: list[dict]) -> tuple[float | None, int, dict]:
    """Weighted (beat − miss) / (relevant + 2): shrinks toward 0 when there are few posts."""
    by_src: dict[str, dict] = {}
    b = m = tot = 0.0
    n = 0
    for p in posts:
        lab = p.get("label")
        if lab not in ("beat", "miss", "neutral"):
            continue
        w = SOURCE_WEIGHT.get(p["source"], 1.0)
        s = by_src.setdefault(p["source"], {"beat": 0, "miss": 0, "neutral": 0})
        s[lab] += 1
        n += 1
        tot += w
        if lab == "beat":
            b += w
        elif lab == "miss":
            m += w
    if n == 0:
        return None, 0, by_src
    return float((b - m) / (tot + 2.0)), n, by_src


# ---------------------------------------------------------------- data

def _yf():
    from .providers.yahoo import _yf as y
    return y()


def estimate_revisions(ticker: str) -> dict:
    out = {"est_rev_7d": np.nan, "est_rev_30d": np.nan}
    try:
        et = _yf().Ticker(ticker).eps_trend
        if et is not None and len(et) and "0q" in et.index:
            r = et.loc["0q"]
            cur, d7, d30 = (float(r.get(c, np.nan)) for c in ("current", "7daysAgo", "30daysAgo"))
            if d7 and np.isfinite(d7) and abs(d7) > 0.01:
                out["est_rev_7d"] = (cur - d7) / abs(d7)
            if d30 and np.isfinite(d30) and abs(d30) > 0.01:
                out["est_rev_30d"] = (cur - d30) / abs(d30)
    except Exception as e:
        log.debug("eps_trend %s: %s", ticker, e)
    return out


def implied_move(ticker: str, earn_date: str | None) -> float:
    """At-the-money straddle for the first expiry on/after the report, as % of price."""
    if not earn_date:
        return np.nan
    try:
        tk = _yf().Ticker(ticker)
        exps = [e for e in (tk.options or []) if e >= earn_date]
        if not exps:
            return np.nan
        ch = tk.option_chain(exps[0])
        spot = float(tk.fast_info["last_price"])
        return straddle_pct(ch.calls, ch.puts, spot)
    except Exception as e:
        log.debug("options %s: %s", ticker, e)
        return np.nan


def straddle_pct(calls: pd.DataFrame, puts: pd.DataFrame, spot: float) -> float:
    def mid(df):
        b, a = df.get("bid", 0), df.get("ask", 0)
        m = (b + a) / 2
        return m.where((b > 0) & (a > 0), df.get("lastPrice"))
    if calls is None or puts is None or not spot:
        return np.nan
    k = calls.strike.iloc[(calls.strike - spot).abs().argsort().iloc[0]]
    c, p = calls[calls.strike == k], puts[puts.strike == k]
    if c.empty or p.empty:
        return np.nan
    return float((mid(c).iloc[0] + mid(p).iloc[0]) / spot)


def history(con, ticker: str, before: str) -> dict:
    """Beat rate and average surprise over the last 8 reports; usual 2-day price reaction."""
    e = pd.read_sql("SELECT signal_date, surprise FROM earnings WHERE ticker=? AND eps_act IS NOT NULL "
                    "AND signal_date < ? ORDER BY signal_date DESC LIMIT 8", con, params=(ticker, before))
    out = {"beat_rate_8q": np.nan, "avg_surprise_8q": np.nan, "n_hist": int(len(e)), "hist_move": np.nan}
    if len(e):
        s = e.surprise.dropna()
        if len(s):
            out["beat_rate_8q"] = float((s > 0).mean())
            out["avg_surprise_8q"] = float(s.clip(-1, 1).mean())
        b = pd.read_sql("SELECT date, close FROM bars WHERE ticker=? ORDER BY date", con, params=(ticker,))
        if len(b) > 10:
            c = b.set_index(pd.to_datetime(b.date))["close"]
            moves = []
            for d in pd.to_datetime(e.signal_date):
                i = c.index.searchsorted(d)
                if 1 <= i < len(c) - 1:
                    moves.append(abs(c.iloc[i + 1] / c.iloc[i - 1] - 1))
            if moves:
                out["hist_move"] = float(np.mean(moves))
    return out


def analyst_net(con, ticker: str, asof: str, days: int = 14) -> float:
    lo = (pd.Timestamp(asof) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        r = con.execute("SELECT COALESCE(SUM(score),0) FROM analyst_actions WHERE ticker=? AND date > ? AND date <= ?",
                        (ticker, lo, asof)).fetchone()
        return float(r[0])
    except Exception:
        return np.nan


def next_earnings(con, ticker: str, asof: str) -> str | None:
    r = con.execute("SELECT MIN(signal_date) FROM earnings WHERE ticker=? AND signal_date >= ?", (ticker, asof)).fetchone()
    return r[0] if r and r[0] else None


# ------------------------------------------------------------- collect

def collect_posts(con, ticker: str, name: str | None, budget: chatter.XBudget) -> list[dict]:
    name = chatter.short_name(name)
    posts = []
    for fn in (lambda: chatter.google_news(ticker, name), lambda: chatter.yahoo_news(ticker),
               lambda: chatter.stocktwits(ticker), lambda: chatter.reddit(ticker, name),
               lambda: chatter.x_search(ticker, budget), lambda: chatter.x_elite(con, ticker)):
        try:
            posts += fn()
        except Exception as e:
            log.debug("chatter %s: %s", ticker, e)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=EXPECT_DAYS + 7)).isoformat()
    seen, out = set(), []
    for p in posts:
        k = _key(p)
        if k in seen or (p.get("created") and p["created"] < cutoff):
            continue
        seen.add(k)
        out.append(p)
    return out


class LLMBudget:
    """Claude reads at most this many tickers per run (closest reports first); the rest use keywords."""
    def __init__(self, n: int):
        import threading
        self.left, self._lock = n, threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.left <= 0:
                return False
            self.left -= 1
            return True


LLM_BUDGET = LLMBudget(int(os.environ.get("SWINGRANK_LLM_MAX_TICKERS", 60)))


def label_posts(con, posts: list[dict], ticker: str, name: str | None, earn_date: str | None) -> tuple[list[dict], str, str]:
    """Label posts beat/miss/neutral/irrelevant. Claude labels are cached per post; when Claude is
    available, anything not yet read by Claude (new posts, old keyword labels) sends the whole set
    to Claude once, so the summary covers everything. Returns posts, summary, labeler."""
    rows = con.execute("SELECT source, id, label, labeler FROM expect_posts WHERE ticker=? AND label IS NOT NULL",
                       (ticker,)).fetchall() if posts else []
    stored = {f"{s}:{i}": (lab, lb) for s, i, lab, lb in rows}
    use_llm = bool(os.environ.get("ANTHROPIC_API_KEY"))
    need_llm = use_llm and any(stored.get(_key(p), (None, None))[1] != "claude" for p in posts)
    summary, labeler, labels = "", "keywords", {}
    if need_llm and LLM_BUDGET.take():
        got = llm_labels(posts, ticker, name, earn_date)
        if got:
            labels, summary = got
            labeler = "claude"
    elif use_llm and posts and not need_llm:                 # nothing new: keep yesterday's reading
        labeler = "claude"
        r = con.execute("SELECT summary FROM expectations WHERE ticker=? AND summary IS NOT NULL AND summary != '' "
                        "ORDER BY asof DESC LIMIT 1", (ticker,)).fetchone()
        summary = r[0] if r else ""
    for p in posts:
        k = _key(p)
        if k in labels:
            p["label"], p["labeler"] = labels[k], "claude"
        elif k in stored and (stored[k][1] == "claude" or not use_llm or labeler != "claude"):
            p["label"], p["labeler"] = stored[k]
        else:
            p["label"], p["labeler"] = keyword_label(p["text"], p.get("tag", "")), "keywords"
    return posts, summary, labeler


def save_posts(con, posts: list[dict]):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with con:
        con.executemany("INSERT OR REPLACE INTO expect_posts VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            (p["source"], p["id"], p["ticker"], p.get("created"), p.get("author"), p.get("text"), p.get("url"),
             p.get("tag", ""), p.get("label"), p.get("labeler"), now) for p in posts])


def analyse(con, ticker: str, name: str | None, asof: str, budget: chatter.XBudget,
            earn_date: str | None = None) -> dict:
    earn_date = earn_date or next_earnings(con, ticker, asof)
    days_to = int(np.busday_count(asof, earn_date)) if earn_date else None
    row = {"asof": asof, "ticker": ticker, "earn_date": earn_date, "days_to": days_to}
    row.update(estimate_revisions(ticker))
    row["analyst_net_14d"] = analyst_net(con, ticker, asof)
    row.update(history(con, ticker, earn_date or asof))
    # options: only meaningful when the first expiry after the report is close (else it's mostly
    # ordinary volatility over months, not the earnings move)
    near = days_to is not None and days_to <= EXPECT_DAYS + 5
    row["implied_move"] = implied_move(ticker, earn_date) if near else np.nan
    row["move_ratio"] = (row["implied_move"] / row["hist_move"]
                         if np.isfinite(row.get("implied_move", np.nan)) and row.get("hist_move") else np.nan)
    raw_posts = collect_posts(con, ticker, name, budget)
    row["fetched"] = {s: sum(1 for p in raw_posts if p["source"] == s) for s in SOURCE_WEIGHT}
    # only chatter from after the last report has settled counts as a guess about the NEXT one
    last = con.execute("SELECT MAX(signal_date) FROM earnings WHERE ticker=? AND eps_act IS NOT NULL AND signal_date <= ?",
                       (ticker, asof)).fetchone()[0]
    since = (pd.Timestamp(last) + pd.offsets.BDay(3)).strftime("%Y-%m-%d") if last else None
    row["since"] = since
    posts = [p for p in raw_posts if not since or str(p.get("created") or "")[:10] >= since]
    row["dropped_old"] = len(raw_posts) - len(posts)
    posts, summary, labeler = label_posts(con, posts, ticker, name, earn_date)
    cs, n, by_src = crowd_score(posts)
    row.update(crowd_score=cs, crowd_n=n, by_source=json.dumps(by_src), summary=summary, labeler=labeler)
    row["_posts"] = posts                  # caller saves (one writer: sqlite + threads don't mix)
    return row


def save_rows(con, rows: list[dict]):
    cols = ["asof", "ticker", "earn_date", "days_to", "est_rev_7d", "est_rev_30d", "analyst_net_14d",
            "beat_rate_8q", "avg_surprise_8q", "n_hist", "hist_move", "implied_move", "move_ratio",
            "crowd_score", "crowd_n", "by_source", "summary", "labeler"]
    def v(x):
        return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else x
    with con:
        con.executemany(f"INSERT OR REPLACE INTO expectations VALUES ({','.join('?' * len(cols))})",
                        [tuple(v(r.get(c)) for c in cols) for r in rows])


def run_for(con, tickers: list[str], names: dict, asof: str, workers: int = 4,
            keep: list | None = None) -> pd.DataFrame:
    """Analyse many tickers; returns ticker-indexed factor frame (pre_* columns).
    keep: optional list that receives the full rows (with posts) for printing."""
    ensure(con)
    chatter.reset()
    LLM_BUDGET.left = int(os.environ.get("SWINGRANK_LLM_MAX_TICKERS", 60))
    budget = chatter.XBudget(int(os.environ.get("X_EXPECT_MAX_POSTS", 100)))
    lock_rows: list[dict] = []
    # sqlite connections aren't thread-safe: threads fetch, the main thread writes
    def fetch(t):
        c2 = storage.connect(db_path())
        try:
            return analyse(c2, t, names.get(t), asof, budget)
        except Exception as e:
            log.warning("expect %s failed: %s", t, e)
            return None
        finally:
            c2.close()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, r in enumerate(ex.map(fetch, tickers), 1):
            if r:
                lock_rows.append(r)
            if i % 25 == 0:
                log.info("expect: %d/%d tickers", i, len(tickers))
    for r in lock_rows:
        save_posts(con, r.get("_posts", []))
    save_rows(con, lock_rows)
    if keep is not None:
        keep.extend(lock_rows)
    dead = chatter.dead_sources()
    if dead:
        log.warning("expect: sources unavailable tonight: %s", ", ".join(f"{k} ({v})" for k, v in dead.items()))
    df = pd.DataFrame([{k: v for k, v in r.items() if k != "_posts"} for r in lock_rows]).set_index("ticker") \
        if lock_rows else pd.DataFrame()
    out = pd.DataFrame(index=df.index)
    for f, c in FACTOR_MAP.items():
        out[f] = pd.to_numeric(df.get(c), errors="coerce") if len(df) else np.nan
    return out


def nightly(con, factors: pd.DataFrame, meta: pd.DataFrame, asof: str) -> pd.DataFrame:
    """Called by the pipeline: every stock reporting within EXPECT_DAYS business days, closest first."""
    if os.environ.get("SWINGRANK_EXPECT", "1") == "0" or "days_to_earnings" not in factors:
        return pd.DataFrame()
    dte = factors["days_to_earnings"].dropna()
    tick = dte[(dte >= 0) & (dte <= EXPECT_DAYS)].sort_values().index[:MAX_TICKERS].tolist()
    if not tick:
        return pd.DataFrame()
    log.info("expect: researching %d stocks reporting within %d business days", len(tick), EXPECT_DAYS)
    names = meta["name"].to_dict() if "name" in meta else {}
    return run_for(con, tick, names, asof)


# ---------------------------------------------------------------- grade

def grade(con) -> dict:
    """Last expectation snapshot before each report vs what happened."""
    ensure(con)
    ex = pd.read_sql("SELECT * FROM expectations WHERE earn_date IS NOT NULL AND days_to >= 1", con)
    if ex.empty:
        return {"n": 0}
    ex = ex.sort_values("asof").groupby(["ticker", "earn_date"]).tail(1)
    er = pd.read_sql("SELECT ticker, signal_date, surprise FROM earnings WHERE eps_act IS NOT NULL", con)
    m = ex.merge(er, left_on=["ticker", "earn_date"], right_on=["ticker", "signal_date"], how="inner")
    if m.empty:
        return {"n": 0, "pending": int(len(ex))}
    tick = sorted(set(m.ticker) | {"SPY"})
    b = pd.read_sql(f"SELECT date, ticker, close FROM bars WHERE ticker IN ({','.join('?' * len(tick))})",
                    con, params=tick)
    C = b.pivot(index="date", columns="ticker", values="close")
    C.index = pd.to_datetime(C.index)
    def react(t, d):
        i = C.index.searchsorted(pd.Timestamp(d))
        if not (1 <= i < len(C) - 1) or t not in C:
            return np.nan
        r = C[t].iloc[i + 1] / C[t].iloc[i - 1] - 1
        s = C["SPY"].iloc[i + 1] / C["SPY"].iloc[i - 1] - 1 if "SPY" in C else 0
        return r - s
    m["reaction"] = [react(t, d) for t, d in zip(m.ticker, m.earn_date)]
    out = {"n": int(len(m)), "pending": int(len(ex) - len(m)), "signals": []}
    for f, c in FACTOR_MAP.items():
        x = pd.to_numeric(m[c], errors="coerce")
        row = {"factor": f, "n": int(x.notna().sum())}
        for tgt in ("surprise", "reaction"):
            ok = x.notna() & m[tgt].notna()
            row[f"ic_{tgt}"] = float(x[ok].rank().corr(m[tgt][ok].rank())) if ok.sum() >= 10 else None
        out["signals"].append(row)
    cs = pd.to_numeric(m.crowd_score, errors="coerce")
    buckets = pd.cut(cs, [-1.01, -0.1, 0.1, 1.01], labels=["expects miss", "no lean", "expects beat"])
    out["crowd_buckets"] = [{"bucket": str(k), "n": int(len(g)), "beat_rate": float((g.surprise > 0).mean()),
                             "avg_surprise": float(g.surprise.clip(-1, 1).mean()),
                             "avg_reaction": float(g.reaction.mean()) if g.reaction.notna().any() else None}
                            for k, g in m.groupby(buckets, observed=True)]
    (db_path().parent / "expect_grade.json").write_text(json.dumps(out))
    return out


# ---------------------------------------------------------------- print

def print_report(rows: list[dict], show_posts: int = 8) -> None:
    pc = lambda x: "—" if x is None or not np.isfinite(x) else f"{x:+.1%}"
    pp = lambda x: "—" if x is None or not np.isfinite(x) else f"{x:.1%}"
    for r in rows:
        print(f"\n{r['ticker']}  ·  next report {r.get('earn_date') or 'unknown'}"
              + (f" (in {r['days_to']} business days)" if r.get("days_to") is not None else ""))
        if r.get("days_to") is None:
            print("  ⚠ no upcoming report found on Yahoo — check the ticker")
        elif r["days_to"] > EXPECT_DAYS:
            print(f"  ⚠ report is more than {EXPECT_DAYS} business days away — chatter is thin and options "
                  "can't isolate the earnings move yet; most useful in the last ~2 weeks before it")
        print(f"  estimates (current quarter): {pc(r.get('est_rev_7d'))} last 7 days, {pc(r.get('est_rev_30d'))} last 30")
        print(f"  analyst actions, last 14 days (up − down): {r.get('analyst_net_14d', float('nan')):+.0f}"
              if np.isfinite(r.get("analyst_net_14d", np.nan)) else "  analyst actions, last 14 days: —")
        print(f"  track record: beat {pp(r.get('beat_rate_8q'))} of last {r.get('n_hist', 0)} reports, "
              f"avg surprise {pc(r.get('avg_surprise_8q'))}, usual 2-day move ±{pp(r.get('hist_move'))}")
        print(f"  options price in ±{pp(r.get('implied_move'))}"
              + (f" ({r['move_ratio']:.1f}× its usual move)" if np.isfinite(r.get("move_ratio", np.nan)) else ""))
        fx = r.get("fetched") or {}
        dead = chatter.dead_sources()
        print("  fetched: " + "  ".join(f"{k} {'blocked' if k in dead else fx.get(k, 0)}" for k in SOURCE_WEIGHT)
              + (f"   (ignored {r['dropped_old']} posts from before {r['since']}: about the last report)"
                 if r.get("dropped_old") else ""))
        bs = json.loads(r.get("by_source") or "{}")
        cs = r.get("crowd_score")
        lean = "—" if cs is None else ("expects a beat" if cs > 0.1 else "expects a miss" if cs < -0.1 else "no clear lean")
        print(f"  crowd: {'—' if cs is None else f'{cs:+.2f}'} ({lean}) from {r.get('crowd_n', 0)} relevant posts, "
              f"read by {r.get('labeler')}")
        for s, c in bs.items():
            print(f"     {s:<11} beat {c['beat']:>3}  miss {c['miss']:>3}  neutral {c['neutral']:>3}")
        if r.get("summary"):
            print(f"  summary: {r['summary']}")
        posts = [p for p in r.get("_posts", []) if p.get("label") in ("beat", "miss")]
        posts.sort(key=lambda p: p.get("created") or "", reverse=True)
        for p in posts[:show_posts]:
            print(f"     [{p['label']:<4}] {p['source']:<10} {str(p.get('created'))[:10]}  {p['text'][:110]}")
    dead = chatter.dead_sources()
    if dead:
        print("\nunavailable this run: " + ", ".join(f"{k} ({v})" for k, v in dead.items()))
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("posts read by keyword rules — set ANTHROPIC_API_KEY in .env for Claude to read them")


def print_grade(g: dict) -> None:
    if not g.get("n"):
        print(f"nothing to grade yet — {g.get('pending', 0)} reports pending. Grades appear as companies report.")
        return
    print(f"pre-earnings signals vs what happened · {g['n']} reports graded, {g.get('pending', 0)} pending")
    print(f"  {'signal':<18}{'n':>5}{'IC vs surprise':>16}{'IC vs 2-day move':>18}")
    for s in g["signals"]:
        f = lambda x: "—" if x is None else f"{x:+.2f}"
        print(f"  {s['factor']:<18}{s['n']:>5}{f(s['ic_surprise']):>16}{f(s['ic_reaction']):>18}")
    print(f"\n  {'crowd said':<16}{'n':>5}{'beat rate':>11}{'avg surprise':>14}{'avg 2-day move vs SPY':>23}")
    for b in g.get("crowd_buckets", []):
        r = "—" if b["avg_reaction"] is None else f"{b['avg_reaction']:+.2%}"
        print(f"  {b['bucket']:<16}{b['n']:>5}{b['beat_rate']:>11.0%}{b['avg_surprise']:>+14.1%}{r:>23}")
    print("\n  IC = rank correlation (+1 perfect, 0 none). Needs ~100+ reports before it means much.")
