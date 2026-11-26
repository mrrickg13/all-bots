"""Load a snapshot and score it with the *current* weights file."""
from __future__ import annotations

import pandas as pd

from . import signals, storage
from .config import db_path, load_profile
from .scoring import score


INFO_COLS = ("days_to_earnings", "analyst_net_30d",
             # CAN SLIM checklist inputs
             "eps_q_yoy", "eps_q_yoy_prev", "eps_accel", "eps_ttm_yoy", "eps_growth_yoy", "roe",
             "pivot_dist", "base_weeks", "base_depth", "prior_uptrend", "ud_vol_ratio", "volume_surge",
             "rs_rating", "inst_ownership", "ext_200dma")


def rank(asof: str | None = None, weights: str | None = None, with_delta: bool = True):
    cfg = load_profile(weights)
    con = storage.connect(db_path())
    try:
        dates = storage.run_dates(con)
        if not dates:
            raise LookupError("no snapshots yet — run `python -m swingrank run`")
        asof = asof or dates[0]
        raw, meta = storage.load_snapshot(con, asof)
        table, contrib = score(raw, meta, cfg)
        table = table.join(signals.compute(table, raw, cfg))
        for c in INFO_COLS:                                    # shown as info / checklist, not scored
            if c in raw.columns and c not in table.columns:
                table[c] = raw[c].reindex(table.index)
        table["rank_chg"] = pd.NA
        if with_delta:
            prev = [d for d in dates if d < asof]
            if prev:
                praw, pmeta = storage.load_snapshot(con, prev[0])
                ptable, _ = score(praw, pmeta, cfg)    # same weights, so deltas are apples to apples
                table["rank_chg"] = ptable["rank"].reindex(table.index) - table["rank"]
        info = storage.run_info(con, asof)
    finally:
        con.close()
    return table, contrib, cfg, info
