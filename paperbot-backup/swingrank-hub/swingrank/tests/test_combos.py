"""Signal stacking finds a planted pair that only works together."""
import numpy as np
import pandas as pd

from swingrank import combos, storage
from swingrank.providers import events


def test_planted_pair_is_found_and_holds(tmp_path, monkeypatch):
    monkeypatch.setenv("SWINGRANK_DB", str(tmp_path / "c.db"))
    monkeypatch.setenv("SWINGRANK_RESEARCH_UNIVERSE", "all")
    rng = np.random.default_rng(7)
    n, k = 900, 120
    idx = pd.bdate_range("2023-01-02", periods=n)
    C = 100 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, (n, k)), axis=0))
    V = np.full((n, k), 1e6)
    earn, ana = [], []
    # plant: earnings beat + analyst raise within the same week -> +25% over the next 15 days
    for j in range(k - 1):
        for d in range(320 + j % 40, n - 40, 60):
            earn.append({"ticker": f"T{j}", "ann_ts": "x", "signal_date": idx[d].strftime("%Y-%m-%d"),
                         "eps_est": 1.0, "eps_act": 1.2, "surprise": 0.2})
            if (d // 60 + j) % 2 == 0:
                ana.append((idx[d + 2], f"T{j}"))
                C[d + 3:, j] *= np.r_[np.linspace(1.0, 1.25, 15), np.full(n - d - 18, 1.25)]
    cols = [f"T{j}" for j in range(k - 1)] + ["SPY"]
    Cdf = pd.DataFrame(C, index=idx, columns=cols)
    bars = {"Open": Cdf, "High": Cdf * 1.01, "Low": Cdf * 0.99, "Close": Cdf,
            "Volume": pd.DataFrame(V, index=idx, columns=cols)}
    con = storage.connect(tmp_path / "c.db")
    storage.save_bars(con, bars)
    events.save_earnings(con, pd.DataFrame(earn))
    a = pd.concat([events.parse_analyst(pd.DataFrame({"GradeDate": [d], "Firm": ["F"], "ToGrade": ["Buy"],
                                                      "FromGrade": ["Hold"], "Action": ["up"]}).set_index("GradeDate"), t)
                   for d, t in ana])
    events.save_analyst(con, a)
    con.close()
    out = combos.run(max_size=2, min_n=20)
    best = out["top"][0]
    assert "analyst_up" in best["combo"]
    pair = next(r for r in out["top"] if set(r["combo"]) == {"analyst_up"})   # pair collapses: same events
    assert pair["train"]["lift"] > 2 and pair["test"]["lift"] > 2
    labels = [r["label"] for r in out["top"]]
    assert not any("≥ 5%" in l and "≥ 15%" in l for l in labels)            # nested signals not stacked
    assert len(labels) == len(set(labels))
    assert any(set(r["combo"]) >= {"analyst_up"} for r in out["holds_up"])
    single = {r["combo"][0]: r for r in out["singles"]}
    assert single["earn_beat"]["train"]["lift"] < pair["train"]["lift"]
    combos.print_report(out)
