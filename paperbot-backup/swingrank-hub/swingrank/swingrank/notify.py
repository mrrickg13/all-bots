"""Nightly push to your phone via ntfy (ntfy.sh or self-hosted).

.env:
  NTFY_TOPIC=your-private-topic        (required; pick something unguessable)
  NTFY_SERVER=https://ntfy.sh          (optional, default)
  NTFY_TOKEN=tk_...                    (optional, for protected topics)
  DASHBOARD_URL=https://paperbot.<tailnet>.ts.net:8446   (optional; tap opens it)
"""
from __future__ import annotations

import logging
import os

import pandas as pd
import requests
import yaml

from .paper import STRATEGIES_FILE

log = logging.getLogger(__name__)


def _pct(x) -> str:
    return "—" if x is None or pd.isna(x) else f"{x:+.1%}"


def primary_strategy() -> str | None:
    try:
        data = yaml.safe_load(STRATEGIES_FILE.read_text()) or {}
        return (data.get("defaults") or {}).get("primary") or next(iter(data.get("strategies") or {}), None)
    except OSError:
        return None


def build_message(table: pd.DataFrame, info: dict, research: dict | None,
                  mkt: dict | None = None) -> tuple[str, str]:
    from . import canslim
    ranked = table[table["rank"].notna()].sort_values("rank")
    top5 = ranked.head(5)
    def earn(r):
        d = r.get("days_to_earnings")
        return f" E{int(d)}" if d is not None and pd.notna(d) and d <= 10 else ""
    lines = ["Top 5: " + ", ".join(
        f"{t} {r.total:.0f}" + (f" ({r.badges})" if r.badges else "") + earn(r) for t, r in top5.iterrows())]
    if mkt:
        lines.insert(0, f"Market: {mkt['text']}")
    bo = [t for t, r in table.iterrows() if canslim.breakout_today(r)]
    if bo:
        bo = sorted(bo, key=lambda t: -(table.at[t, "total"] if pd.notna(table.at[t, "total"]) else -1))
        lines.append("CAN SLIM buy points: " + ", ".join(
            f"{t} {canslim.summary(table.loc[t], mkt)[0]}/7" for t in bo[:8]))
    try:
        from . import storage as _st
        from .config import db_path as _db
        c = _st.connect(_db())
        ex = pd.read_sql("SELECT ticker, earn_date, crowd_score, crowd_n, est_rev_7d FROM expectations "
                         "WHERE asof = (SELECT MAX(asof) FROM expectations) AND days_to BETWEEN 0 AND 5 "
                         "AND crowd_n >= 5", c)
        c.close()
        if len(ex):
            top = ex.reindex(ex.crowd_score.abs().sort_values(ascending=False).index).head(6)
            lines.append("Pre-earnings crowd (≤5 days): " + ", ".join(
                f"{r.ticker} {r.crowd_score:+.2f}" for r in top.itertuples()))
    except Exception:
        pass
    soon = [t for t, r in ranked.head(25).iterrows() if earn(r)]
    if soon:
        lines.append("Top 25 reporting within 10 days: " + ", ".join(
            f"{t}{earn(ranked.loc[t])}" for t in soon[:10]))

    prev = ranked["rank"] + pd.to_numeric(ranked["rank_chg"], errors="coerce")
    new10 = ranked[(ranked["rank"] <= 10) & ~(prev <= 10)]
    if table["rank_chg"].notna().any() and len(new10):
        lines.append("New in top 10: " + ", ".join(new10.index[:8]))
    conf = ranked[ranked["signals"] >= 3].head(6)
    if len(conf):
        lines.append("3+ signals: " + ", ".join(f"{t} ({r.badges})" for t, r in conf.iterrows()))

    if research:
        coh = [c for c in research.get("cohorts", []) if c.get("x1") is not None]
        if coh:
            c = coh[0]
            hit = c.get("hit1")
            lines.append(f"Top 10 from {c['asof']}: {_pct(c['x1'])} vs SPY next day"
                         + (f" ({hit:.0%} beat SPY)" if hit is not None else ""))
        name = primary_strategy()
        st = next((s for s in research.get("strategies", []) if s["name"] == name), None)
        if st:
            a = st.get("actions") or {}
            buys = ", ".join(a.get("buy") or []) or "none"
            sells = ", ".join(f"{x['ticker']} ({x['reason']})" for x in a.get("sell") or []) or "none"
            lines.append(f"Paper [{st['label']}] at open: buy {buys} · sell {sells}")
            s = st.get("stats") or {}
            if s.get("total_return") is not None:
                lines.append(f"  since {s['start']}: {_pct(s['total_return'])} vs SPY {_pct(s.get('spy_return'))}, "
                             f"max DD {_pct(s.get('max_drawdown'))}")
    title = f"SwingRank {info.get('asof', '')}"
    if info.get("notes"):
        lines.append(f"Notes: {info['notes']}")
    return title, "\n".join(lines)


def send(title: str, body: str) -> bool:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        log.info("notify: NTFY_TOPIC not set, skipping")
        return False
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Tags": "chart_with_upwards_trend"}
    if os.environ.get("DASHBOARD_URL"):
        headers["Click"] = os.environ["DASHBOARD_URL"]
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers, timeout=20)
    r.raise_for_status()
    log.info("notify: sent to %s/%s", server, topic)
    return True


def run(weights: str | None = None) -> bool:
    from . import research
    from .ranking import rank
    table, _, _, info = rank(weights=weights)
    from . import market
    title, body = build_message(table, info, research.load(), market.latest())
    print(f"{title}\n{body}")
    return send(title, body)
