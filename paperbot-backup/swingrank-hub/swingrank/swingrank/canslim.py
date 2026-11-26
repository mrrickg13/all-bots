"""CAN SLIM checklist (William O'Neil, How to Make Money in Stocks).

Each letter becomes a pass / fail / unknown check on factors SwingRank already stores. The
thresholds are the book's, written down once here so the page, the CLI and the push agree.
This is a checklist to read alongside the score — not part of the score.
"""
from __future__ import annotations

import pandas as pd

from . import market

# (letter, title, rule text, test(row, mkt) -> True/False/None)


def _v(row, k):
    x = row.get(k) if row is not None else None
    return None if x is None or pd.isna(x) else float(x)


def _c(row, mkt):
    q, p = _v(row, "eps_q_yoy"), _v(row, "eps_q_yoy_prev")
    if q is None:
        return None
    return q >= 0.25 and (p is None or p >= 0.20)


def _a(row, mkt):
    a = _v(row, "eps_ttm_yoy")
    if a is None:
        a = _v(row, "eps_growth_yoy")
    roe = _v(row, "roe")
    if a is None:
        return None
    return a >= 0.25 and (roe is None or roe >= 0.17)


def _n(row, mkt):
    pd_, bw, dep = _v(row, "pivot_dist"), _v(row, "base_weeks"), _v(row, "base_depth")
    if pd_ is None:
        return None
    sound = (bw or 0) >= 6 and (dep is None or dep <= 0.35)
    return -0.05 <= pd_ <= 0.05 and (sound or pd_ < 0)


def _s(row, mkt):
    ud, vs, pdist = _v(row, "ud_vol_ratio"), _v(row, "volume_surge"), _v(row, "pivot_dist")
    if ud is None and vs is None:
        return None
    breakout_vol = vs is not None and pdist is not None and pdist >= 0 and vs >= 1.5
    return (ud is not None and ud >= 1.0) or breakout_vol


def _l(row, mkt):
    rs = _v(row, "rs_rating")
    return None if rs is None else rs >= 80


def _i(row, mkt):
    io = _v(row, "inst_ownership")
    return None if io is None else 0.10 <= io <= 0.95


def _m(row, mkt):
    if not mkt:
        return None
    return mkt.get("state") in (market.UPTREND, market.PRESSURE)


CHECKS = [
    ("C", "Current quarterly EPS", "latest quarter ≥ +25% vs a year ago (and the quarter before ≥ +20%)", _c),
    ("A", "Annual EPS growth", "12-month EPS ≥ +25% vs a year ago; ROE ≥ 17%", _a),
    ("N", "New high / buy point", "within 5% of the pivot of a 6-week+ base no deeper than 35%", _n),
    ("S", "Supply & demand", "up-day volume ≥ down-day volume (50d), or breakout on ≥ 1.5× volume", _s),
    ("L", "Leader", "relative strength rating ≥ 80", _l),
    ("I", "Institutional sponsorship", "some institutions, not over-owned (10–95%)", _i),
    ("M", "Market direction", "confirmed uptrend (follow-through, < 7 distribution days)", _m),
]


def checklist(row, mkt: dict | None) -> list[dict]:
    out = []
    for letter, title, rule, fn in CHECKS:
        try:
            ok = fn(row, mkt)
        except Exception:
            ok = None
        out.append({"letter": letter, "title": title, "rule": rule, "ok": ok})
    return out


def summary(row, mkt: dict | None) -> tuple[int, int]:
    cl = checklist(row, mkt)
    known = [c for c in cl if c["ok"] is not None]
    return sum(1 for c in known if c["ok"]), len(known)


def text(row, mkt: dict | None) -> str:
    return " ".join(f"{c['letter']}{'✓' if c['ok'] else ('✗' if c['ok'] is False else '?')}"
                    for c in checklist(row, mkt))


def breakout_today(row) -> bool:
    """The book's buy point, as tested in the lab ('canslim' entry)."""
    v = lambda k: _v(row, k)
    return all(x is not None for x in (v("pivot_dist"), v("base_weeks"), v("rs_rating"), v("volume_surge"))) \
        and 0 <= v("pivot_dist") <= 0.05 and v("base_weeks") >= 6 and (v("base_depth") or 0) <= 0.35 \
        and (v("prior_uptrend") or 0) >= 0.30 and v("rs_rating") >= 80 and v("volume_surge") >= 1.5
