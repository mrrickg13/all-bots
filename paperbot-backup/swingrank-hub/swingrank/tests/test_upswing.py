import numpy as np
import pandas as pd

from swingrank import scoring
from swingrank.upswing import outcomes


def _frames(path_hi, path_lo, n_after=25, entry=100.0):
    """One ticker: signal day 0, entry at day-1 open = 100, then given highs/lows."""
    idx = pd.bdate_range("2026-01-01", periods=2 + n_after)
    O = pd.DataFrame({"A": 100.0}, index=idx)
    O.iloc[1, 0] = entry
    H = pd.DataFrame({"A": 101.0}, index=idx)
    L = pd.DataFrame({"A": 99.0}, index=idx)
    for k, v in path_hi.items():
        H.iloc[k, 0] = v
    for k, v in path_lo.items():
        L.iloc[k, 0] = v
    C = (H + L) / 2
    return O, H, L, C


def test_up_first():
    o = outcomes(*_frames({5: 111}, {8: 90}), 0.10, 0.07, 20)
    assert o["hit"].iloc[0, 0] == 1 and o["up_now"].iloc[0, 0] == 1 and o["dn_now"].iloc[0, 0] == 0


def test_stop_first():
    o = outcomes(*_frames({8: 115}, {3: 92}), 0.10, 0.07, 20)
    assert o["hit"].iloc[0, 0] == 0 and o["dn_now"].iloc[0, 0] == 1


def test_same_day_counts_as_stop():
    o = outcomes(*_frames({4: 112}, {4: 90}), 0.10, 0.07, 20)
    assert o["hit"].iloc[0, 0] == 0 and o["dn_now"].iloc[0, 0] == 1


def test_nothing_within_window_is_zero_once_matured_and_open_before():
    O, H, L, C = _frames({}, {}, n_after=25)
    o = outcomes(O, H, L, C, 0.10, 0.07, 20)
    assert o["hit"].iloc[0, 0] == 0                      # matured, no touch
    O2, H2, L2, C2 = (x.iloc[:10] for x in (O, H, L, C))
    o2 = outcomes(O2, H2, L2, C2, 0.10, 0.07, 20)
    assert np.isnan(o2["hit"].iloc[0, 0])                # window still open
    assert o2["up_now"].iloc[0, 0] == 0


def test_touch_after_window_ignored():
    o = outcomes(*_frames({22: 120}, {}, n_after=25), 0.10, 0.07, 20)
    assert o["hit"].iloc[0, 0] == 0


def _cfg(**kw):
    return {"pillars": {"a": 1, "b": 1}, "factors": {"a": {"x": 1}, "b": {"y": 1}},
            "normalize": "universe_percentile", "universe": {"min_coverage": 0}, **kw}


def test_shrink_by_coverage_pulls_thin_rows_to_50_and_explain_adds_up():
    raw = pd.DataFrame({"x": [1, 2, 3, 4], "y": [4, 3, 2, np.nan]}, index=list("ABCD"))
    meta = pd.DataFrame({"sector": ["S"] * 4}, index=raw.index)
    t0, _ = scoring.score(raw, meta, _cfg())
    t1, c1 = scoring.score(raw, meta, _cfg(shrink_by_coverage=True))
    assert abs(t1.loc["D", "total"] - 50) < abs(t0.loc["D", "total"] - 50)          # half covered -> halved
    assert abs((t1.loc["D", "total"] - 50) - 0.5 * (t0.loc["D", "total"] - 50)) < 1e-9
    assert abs(t1.loc["A", "total"] - t0.loc["A", "total"]) < 1e-9                 # full coverage unchanged
    s = c1.groupby("ticker")["contribution"].sum() + 50
    assert np.allclose(s.reindex(t1.index), t1["total"])


def test_normalize_by_pillar_override():
    raw = pd.DataFrame({"x": [1, 2, 10, 20], "y": [1, 2, 3, 4]}, index=list("ABCD"))
    meta = pd.DataFrame({"sector": ["S1", "S1", "S2", "S2"]}, index=raw.index)
    cfg = _cfg(normalize="sector_percentile", min_sector_size=1)
    t_sec, c_sec = scoring.score(raw, meta, cfg)
    t_uni, c_uni = scoring.score(raw, meta, {**cfg, "normalize_by_pillar": {"a": "universe_percentile"}})
    xs = c_sec[c_sec.factor == "x"].set_index("ticker")["score"]
    xu = c_uni[c_uni.factor == "x"].set_index("ticker")["score"]
    assert xs["A"] == xs["C"]            # within sector, A and C are both the low one
    assert xu["C"] > xu["A"]             # across all stocks, C is higher
    ys, yu = (c[c.factor == "y"].set_index("ticker")["score"] for c in (c_sec, c_uni))
    assert ys.equals(yu)                 # other pillars untouched


def test_one_date_matches_outcomes():
    from swingrank.upswing import one_date
    O, H, L, C = _frames({5: 111}, {}, n_after=25)
    O["B"], H["B"], L["B"], C["B"] = O["A"], H["A"].clip(upper=101), L["A"], C["A"]
    L.iloc[3, 1] = 90
    bars = {"Open": O, "High": H, "Low": L, "Close": C}
    od = one_date(bars, str(O.index[0].date()), ["A", "B"], {"gain": 0.10, "stop": 0.07, "days": 20})
    o = outcomes(O, H, L, C, 0.10, 0.07, 20)
    assert od.loc["A", "status"] == "UP" and o["up_now"].iloc[0]["A"] == 1 and od.loc["A", "day"] == 5
    assert od.loc["B", "status"] == "STOP" and o["dn_now"].iloc[0]["B"] == 1 and od.loc["B", "day"] == 3


def test_save_ranking_roundtrip(tmp_path, monkeypatch):
    from swingrank import storage, upswing
    db = tmp_path / "s.db"
    monkeypatch.setenv("SWINGRANK_DB", str(db))
    con = storage.connect(db)
    f = pd.DataFrame({"x": [1.0, 2.0, 3.0], "y": [3.0, 2.0, 1.0]}, index=list("ABC"))
    m = pd.DataFrame({"name": list("ABC"), "sector": "S", "price": 10.0, "adv20": 1e9, "market_cap": 1e9}, index=f.index)
    storage.save_run(con, "2026-11-10", f, m, "x", False)
    con.close()
    monkeypatch.setattr(upswing, "load_profile", lambda w=None: _cfg())
    assert upswing.save_ranking("2026-11-10") == 3
    assert upswing.save_ranking("2026-11-10") == 3                     # rerun replaces
    con = storage.connect(db)
    r = upswing.saved_ranking(con, "2026-11-10")
    assert len(r) == 3 and r["rank"].min() == 1 and r["weights_id"].nunique() == 1
    assert con.execute("SELECT COUNT(*) FROM weights_used").fetchone()[0] == 1
