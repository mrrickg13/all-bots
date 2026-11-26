import numpy as np
import pandas as pd
import pytest

from swingrank import backfill, buckets, form4study, storage
from swingrank.pipeline import assemble
from swingrank.providers import demo


@pytest.fixture(scope="module")
def f4world(tmp_path_factory):
    import os
    d = tmp_path_factory.mktemp("f4")
    db = d / "f4.db"
    os.environ["SWINGRANK_DB"] = str(db)
    bars = demo.generate_bars()
    con = storage.connect(db)
    storage.save_bars(con, bars)
    live_day = bars["Close"].index[-2]
    cut = {k: v.loc[:live_day] for k, v in bars.items()}
    tick = [c for c in cut["Close"].columns if c != "SPY"]
    rng = np.random.default_rng(1)
    fund = pd.DataFrame({"name": [f"{t} Inc" for t in tick], "sector": rng.choice(["Tech", "Energy", "Health"], len(tick)),
                         "roe": rng.normal(0.1, 0.1, len(tick))}, index=tick)
    trades = pd.DataFrame({"ticker": tick[:5], "insider": list("abcde"), "side": "P", "value_usd": 1e5})
    f, m = assemble(cut["Close"][tick], cut["Volume"][tick], cut["Close"]["SPY"], fund, trades, None, None)
    storage.save_run(con, live_day.strftime("%Y-%m-%d"), f, m, "x", False)
    hist = backfill.build_history(bars, skip_dates={live_day.strftime("%Y-%m-%d")})
    hist.to_sql("hist_factors", con, index=False)
    con.commit()
    con.close()

    # fake signal-study events: random tickers/dates in the history, real forward returns from the bars
    days = sorted(hist["asof"].unique())
    C, O = bars["Close"], bars["Open"]
    rows = []
    for i in range(400):
        t = tick[i % len(tick)]
        d0 = days[int(rng.integers(0, len(days) - 50))]
        k = C.index.get_loc(pd.Timestamp(d0))
        e = O[t].iloc[k + 1]
        r = {"ticker": t, "group": "cluster" if i % 3 else "big buy", "filed": d0,
             "entry_date": C.index[k + 1].strftime("%Y-%m-%d"), "value": 1e5}
        for h in (1, 3, 5, 10, 21, 42, 63):
            if k + h < len(C):
                raw = C[t].iloc[k + h] / e - 1
                spy = C["SPY"].iloc[k + h] / O["SPY"].iloc[k + 1] - 1
                r[str(h)], r[f"x{h}"], r[f"s{h}"] = raw, raw - spy, max(raw, -0.15)
        rows.append(r)
    rows.append({"ticker": "NOTREAL", "group": "cluster", "filed": days[100], "entry_date": days[101],
                 "value": 1e5, "21": 0.05, "x21": 0.04, "s21": 0.05})
    rows.append({"ticker": tick[0], "group": "single $50k+ (not traded)", "filed": days[100],
                 "entry_date": days[101], "value": 1e5, "21": 0.05, "x21": 0.04, "s21": 0.05})
    ev = pd.DataFrame(rows)
    path = d / "events.csv"
    ev.to_csv(path, index=False)
    return path, bars, live_day, tick


def test_norm_ticker():
    assert buckets.norm_ticker("brk.b") == ["BRK.B", "BRK-B"]
    assert buckets.bucket(0.9) == "top" and buckets.bucket(0.5) == "mid" and buckets.bucket(0.1) == "bottom"
    assert buckets.bucket(float("nan")) == "unranked" and buckets.bucket(None) == "unranked"


def test_total_without_smart_money():
    cfg = {"pillars": {"momentum": 1, "smart_money": 1}, "factors": {"momentum": {"ret_3m": 1},
                                                                     "smart_money": {"insider_cluster_30d": 1}}}
    t = pd.DataFrame({"total": [60, 40], "pillar_momentum": [80, np.nan], "pillar_smart_money": [40, 40]},
                     index=["A", "B"])
    ex = buckets.total_without(t, cfg)
    assert ex["A"] == 80 and np.isnan(ex["B"])


def test_study_runs_and_buckets(f4world):
    path, *_ = f4world
    out, text = form4study.run(str(path), horizon=21, universe="all", csv=True)
    assert out["n"] > 300
    sc = next(s for s in out["splits"] if s["key"] == "score")
    labels = {r["label"] for r in sc["rows"]}
    assert {"top", "mid", "bottom", "unranked"} <= labels      # NOTREAL is unranked
    assert sum(r["all"]["n"] for r in sc["rows"]) == out["n"]
    assert out["meta"]["groups"] == "traded"                   # the single $50k+ row is excluded
    assert "held-out" in text and "SwingRank total score" in text
    assert form4study.out_file().exists()
    assert (form4study.out_file().parent / "form4_study_events.csv").exists()
    out_all, _ = form4study.run(str(path), horizon=21, groups="all", universe="all")
    assert out_all["n"] == out["n"] + 1


def test_point_in_time_lookup(f4world):
    """The score attached to an event must be the one from its filing day, not later."""
    path, *_ = f4world
    ev = form4study.load_events(path)
    seen = {}

    def fake(ds):
        seen["dates"] = ds
        return {d: pd.DataFrame({"total": [1.0], "pct": [0.9], "bucket": ["top"], "bucket_ex_sm": ["top"]},
                                index=[ev.ticker.iloc[0]]) for d in ds}
    panel = sorted(ev["filed"].unique())
    ev2 = form4study.attach(ev.head(5), panel, fake)
    assert list(ev2["asof"]) == list(ev.head(5)["filed"])       # exact day when it's a scored day
    late = ev.head(1).assign(filed="2099-01-01")
    assert form4study.attach(late, panel, fake)["in_panel"].iloc[0] == False   # noqa: E712


def test_edge_detects_planted_signal():
    rng = np.random.default_rng(3)
    n = 600
    filed = pd.date_range("2025-01-01", periods=n, freq="D").strftime("%Y-%m-%d")
    b = rng.choice(["top", "mid", "bottom"], n)
    x = rng.normal(0, 0.05, n) + np.where(b == "top", 0.03, np.where(b == "bottom", -0.03, 0))
    ev = pd.DataFrame({"ticker": "A", "filed": filed, "bucket": b, "bucket_ex_sm": b, "in_panel": True,
                       "x21": x, "xs21": x})
    res = form4study.analyze(ev, 21)
    sc = next(s for s in res["splits"] if s["key"] == "score")
    assert sc["verdict"] == "HOLDS on held-out"
    ev["x21"] = ev["xs21"] = rng.normal(0, 0.05, n)
    res = form4study.analyze(ev, 21)
    assert next(s for s in res["splits"] if s["key"] == "score")["verdict"] != "HOLDS on held-out"


def test_api_score(f4world):
    from fastapi.testclient import TestClient
    from swingrank.web import app
    _, bars, live_day, tick = f4world
    c = TestClient(app)
    r = c.get(f"/api/score/{tick[0]}").json()
    assert r["asof"] == live_day.strftime("%Y-%m-%d") and r["in_universe"]
    assert r["bucket"] in ("top", "mid", "bottom") and 0 < r["pct"] < 1
    assert "momentum" in r["pillars"] and r["bucket_ex_sm"] in ("top", "mid", "bottom")
    assert c.get("/api/score/NOTREAL").json()["bucket"] == "unranked"
    assert c.get(f"/api/score/{tick[0]}?date=2000-01-01").status_code == 404
    assert c.get(f"/api/score/{tick[0]}?date=garbage").status_code == 400
    later = c.get(f"/api/score/{tick[0]}?date=2099-01-01").json()
    assert later["asof"] == r["asof"] and later["age_days"] > 1000
