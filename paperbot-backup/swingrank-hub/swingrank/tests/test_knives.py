"""knives: a planted 'miss -> keeps falling' pattern must be found in both halves."""
import numpy as np
import pandas as pd

from swingrank import knives, paper, storage
from swingrank.providers import events


def test_knife_split_finds_earnings_miss(tmp_path, monkeypatch):
    monkeypatch.setenv("SWINGRANK_DB", str(tmp_path / "k.db"))
    monkeypatch.setenv("SWINGRANK_RESEARCH_UNIVERSE", "all")
    rng = np.random.default_rng(5)
    n, k = 900, 80
    idx = pd.bdate_range("2023-01-02", periods=n)
    C = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.008, (n, k)), axis=0))
    earn = []
    for j in range(k - 1):
        for d in range(380 + (j * 7) % 50, n - 60, 70):
            miss = (j + d // 70) % 2 == 0
            drop = np.linspace(1.0, 0.75, 9)
            C[d - 8:d + 1, j] = C[d - 9, j] * drop
            after = np.linspace(1.0, 0.82, 25) if miss else np.linspace(1.0, 1.15, 25)
            C[d + 1:d + 26, j] = C[d, j] * after
            C[d + 26:, j] = C[d + 25, j] * np.exp(np.cumsum(rng.normal(0.0003, 0.008, n - d - 26)))
            if miss:
                earn.append({"ticker": f"T{j}", "ann_ts": "x", "signal_date": idx[d - 3].strftime("%Y-%m-%d"),
                             "eps_est": 1.0, "eps_act": 0.8, "surprise": -0.2})
    cols = [f"T{j}" for j in range(k - 1)] + ["SPY"]
    Cdf = pd.DataFrame(C, index=idx, columns=cols)
    bars = {"Open": Cdf, "High": Cdf * 1.005, "Low": Cdf * 0.995, "Close": Cdf,
            "Volume": pd.DataFrame(1e6, index=idx, columns=cols)}
    con = storage.connect(tmp_path / "k.db")
    storage.save_bars(con, bars)
    events.save_earnings(con, pd.DataFrame(earn))
    con.close()
    out = knives.run()
    news = next(s for s in out["splits"] if s["key"] == "news")
    assert news["consistent"] and news["worst"] == "earnings miss" and news["best"] == "no news"
    rows = {r["bucket"]: r for r in news["rows"]}
    assert rows["earnings miss"]["test"]["knife"] > rows["no news"]["test"]["knife"]
    knives.print_report(out)


def test_paper_sort_and_daily_cap():
    idx = pd.bdate_range("2025-01-01", periods=10)
    C = pd.DataFrame(100.0, index=idx, columns=["A", "B", "C", "SPY"])
    bars = {"Open": C, "High": C, "Low": C, "Close": C, "Volume": C * 0 + 1e6}
    day = pd.DataFrame({"rank": [1, 2, 3], "total": [90, 80, 70], "signals": 0, "badges": "",
                        "extension_50dma": [-0.16, -0.40, -0.25]}, index=["A", "B", "C"])
    panel = {d.strftime("%Y-%m-%d"): day for d in idx[:1]}
    s = {"label": "t", "entry": {"max_rank": 10, "sort_by": "extension_50dma", "max_new_per_day": 2},
         "exit": {"max_days": 5}, "max_positions": 10, "slippage": 0.0, "start_capital": 1000,
         "regime": None, "regime_exit": False}
    res = paper.simulate(s, panel, bars)
    held = sorted(p["ticker"] for p in res.open_positions) + sorted(t["ticker"] for t in res.trades)
    assert held == ["B", "C"]                         # two most oversold, cap of 2
