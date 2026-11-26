from datetime import date

import numpy as np
import pandas as pd
import pytest

from swingrank import storage
from swingrank.providers import events


def test_signal_date_rules():
    ny = "America/New_York"
    assert events.signal_date(pd.Timestamp("2026-10-20 16:05", tz=ny)) == "2026-10-20"   # after close, before run
    assert events.signal_date(pd.Timestamp("2026-10-20 07:00", tz=ny)) == "2026-10-20"   # pre-market
    assert events.signal_date(pd.Timestamp("2026-10-20 19:30", tz=ny)) == "2026-10-21"   # after tonight's run
    assert events.signal_date(pd.Timestamp("2026-10-23 19:30", tz=ny)) == "2026-10-26"   # Fri late -> Mon
    assert events.signal_date("2026-10-24 10:00:00") == "2026-10-26"                     # Saturday filing
    assert events.signal_date(pd.Timestamp("2026-10-20 21:00", tz="UTC")) == "2026-10-20"  # 5pm ET


def test_parse_earnings_keeps_scheduled_and_scales_percent():
    idx = pd.DatetimeIndex(pd.to_datetime(["2027-01-28 16:30", "2026-10-29 16:30", "2026-07-30 16:30"])
                           ).tz_localize("America/New_York")
    df = pd.DataFrame({"EPS Estimate": [2.0, 1.5, 1.4], "Reported EPS": [np.nan, 1.65, 1.33],
                       "Surprise(%)": [np.nan, 10.0, -5.0]}, index=idx)
    out = events.parse_earnings(df, "AAPL", now="2026-10-25")
    assert list(out.signal_date) == ["2027-01-28", "2026-10-29", "2026-07-30"]       # scheduled date kept
    assert out.surprise.iloc[1:].tolist() == pytest.approx([0.10, -0.05])
    # a past date that never got an actual is dropped
    out = events.parse_earnings(df, "AAPL", now="2027-02-15")
    assert list(out.signal_date) == ["2026-10-29", "2026-07-30"]


def test_earnings_panel_days_since_and_staleness(tmp_path):
    con = storage.connect(tmp_path / "e.db")
    events.save_earnings(con, pd.DataFrame({
        "ticker": ["AAA"], "ann_ts": ["x"], "signal_date": ["2026-01-07"], "eps_est": [1.0],
        "eps_act": [1.2], "surprise": [0.2]}))
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-05", periods=90)]
    p = events.earnings_panel(con, days, ["AAA", "BBB"])
    assert np.isnan(p.loc[("2026-01-06", "AAA"), "days_since_earnings"])           # not yet known
    assert p.loc[("2026-01-07", "AAA"), "days_since_earnings"] == 0
    assert p.loc[("2026-01-09", "AAA"), "earnings_surprise"] == pytest.approx(0.2)
    assert np.isnan(p.loc[(days[-1], "AAA"), "earnings_surprise"])                  # > 70 trading days: stale
    assert np.isnan(p.loc[("2026-01-09", "BBB"), "days_since_earnings"])


def _oi_html(n, side="P - Purchase", offset=0):
    rows = "".join(f"<tr><td></td><td>2025-01-0{1 + i % 9} 10:00:00</td><td>2025-01-01</td><td>T{i % 7}</td>"
                   f"<td>Person {i + offset}</td><td>CEO</td><td>{side}</td><td>$1</td><td>+1</td><td>1</td><td>1%</td>"
                   f"<td>+$1,000</td></tr>" for i in range(n))
    return ("<table><thead><tr><th>X</th><th>Filing&nbsp;Date</th><th>Trade&nbsp;Date</th><th>Ticker</th>"
            "<th>Insider Name</th><th>Title</th><th>Trade&nbsp;Type</th><th>Price</th><th>Qty</th><th>Owned</th>"
            f"<th>&Delta;Own</th><th>Value</th></tr></thead><tbody>{rows}</tbody></table>")


def test_insider_range_reads_all_pages(monkeypatch):
    from swingrank.providers import alt
    calls = []

    class R:
        def __init__(self, t): self.text = t

    def pages(sizes):
        def fake_get(url, headers=None, timeout=None):
            calls.append(url)
            n = sizes[len(calls) - 1] if len(calls) <= len(sizes) else 0
            offset = 0 if sizes == "same" else len(calls) * 1000
            return R(_oi_html(n, offset=offset))
        return fake_get
    monkeypatch.setattr(alt.time, "sleep", lambda s: None)

    monkeypatch.setattr(alt.requests, "get", pages([100, 100, 37]))
    df = events.fetch_insider_range(date(2025, 1, 1), date(2025, 1, 30), "P")
    assert len(calls) == 3 and len(df) == 237                       # full, full, short page -> stop
    assert "fd=-1" in calls[0] and "01/01/2025+-+01/30/2025" in calls[0] and "page=2" in calls[1]

    calls.clear()                                                    # site ignores page=: same rows again
    monkeypatch.setattr(alt.requests, "get", lambda url, headers=None, timeout=None: calls.append(url) or R(_oi_html(100)))
    df = events.fetch_insider_range(date(2025, 1, 1), date(2025, 1, 30), "P")
    assert len(calls) == 2 and len(df) == 100


def test_insider_panel_window_and_coverage(tmp_path):
    con = storage.connect(tmp_path / "i.db")
    trades = pd.DataFrame({"ticker": ["AAA", "AAA", "AAA", "BBB"], "insider": ["x", "y", "z", "q"],
                           "side": ["P", "P", "S", "P"], "value_usd": [100.0, 50.0, 30.0, 10.0],
                           "filing_dt": ["2025-03-03 10:00:00", "2025-03-10 19:00:00", "2025-03-11 09:00:00",
                                         "2025-01-02 10:00:00"], "trade_date": ["", "", "", ""]})
    events.save_insider(con, trades)
    with con:
        events._set_meta(con, "insider_start", "2025-01-01")
        events._set_meta(con, "insider_end", "2025-04-30")
    p = events.insider_panel(con, ["2025-01-15", "2025-03-10", "2025-03-11", "2025-04-20", "2025-06-30"], ["AAA", "BBB"])
    dates = set(p.index.get_level_values(0))
    assert "2025-01-15" not in dates and "2025-06-30" not in dates                 # before full window / after coverage
    assert p.loc[("2025-03-10", "AAA"), "insider_cluster_30d"] == 1                # 7pm filing counts next day
    assert p.loc[("2025-03-11", "AAA"), "insider_cluster_30d"] == 2
    assert p.loc[("2025-03-11", "AAA"), "insider_net_buy_usd"] == pytest.approx(120.0)
    assert p.loc[("2025-04-20", "AAA"), "insider_cluster_30d"] == 0                # window passed -> zero


def test_days_to_earnings_uses_next_report_or_schedule(tmp_path):
    con = storage.connect(tmp_path / "e.db")
    events.save_earnings(con, pd.DataFrame({
        "ticker": ["AAA", "AAA"], "ann_ts": ["x", "y"], "signal_date": ["2026-01-07", "2026-01-21"],
        "eps_est": [1.0, 1.1], "eps_act": [1.2, np.nan], "surprise": [0.2, np.nan]}))
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-05", "2026-01-23")]
    p = events.earnings_panel(con, days, ["AAA", "BBB"])
    assert p.loc[("2026-01-05", "AAA"), "days_to_earnings"] == 2
    assert p.loc[("2026-01-07", "AAA"), "days_to_earnings"] == 10        # report day -> next one
    assert p.loc[("2026-01-20", "AAA"), "days_to_earnings"] == 1
    assert np.isnan(p.loc[("2026-01-22", "AAA"), "days_to_earnings"])   # nothing scheduled after
    assert np.isnan(p.loc[("2026-01-05", "BBB"), "days_to_earnings"])
    # the scheduled (unreported) row never counts as a report
    assert p.loc[("2026-01-22", "AAA"), "days_since_earnings"] == 11


def test_parse_analyst_scores_and_panel(tmp_path):
    raw = pd.DataFrame({
        "GradeDate": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-03-01"]),
        "Firm": ["A", "B", "C", "D", "E"],
        "ToGrade": ["Buy", "Buy", "Hold", "Neutral", "Buy"],
        "FromGrade": ["Hold", "Buy", "Buy", "Neutral", "Buy"],
        "Action": ["up", "main", "down", "main", "main"],
        "priceTargetAction": ["Raises", "Raises", "Lowers", "Maintains", "Raises"],
        "currentPriceTarget": [120, 130, 90, 100, 150],
        "priorPriceTarget": [100, 110, 100, 100, 140],
    }).set_index("GradeDate")
    a = events.parse_analyst(raw, "AAA")
    assert a.score.tolist() == [1, 1, -1, 0, 1]
    con = storage.connect(tmp_path / "a.db")
    events.save_analyst(con, a)
    events.save_analyst(con, a)                                  # idempotent
    assert con.execute("SELECT COUNT(*) FROM analyst_actions").fetchone()[0] == 5
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-05", "2026-03-10")]
    p = events.analyst_panel(con, days, ["AAA", "BBB"])
    assert ("2026-01-09", "AAA") not in p.index                  # first 30 days: window incomplete
    assert p.loc[("2026-02-04", "AAA"), "analyst_net_30d"] == 0  # +1 (01-06) −1 (01-07); 01-05 just left the window
    assert p.loc[("2026-02-04", "BBB"), "analyst_net_30d"] == 0  # covered, no actions
    assert p.loc[("2026-03-02", "AAA"), "analyst_net_30d"] == 1


def test_paper_earnings_rules():
    from swingrank import paper
    df = pd.DataFrame({"rank": [1, 2, 3], "total": [90, 80, 70], "signals": [0, 0, 0], "badges": ["", "", ""],
                       "days_to_earnings": [3, 20, np.nan]}, index=["A", "B", "C"])
    m = paper._entry_mask(df, {"max_rank": 10, "avoid_earnings": 5})
    assert m.tolist() == [False, True, True]                         # unknown date passes
    pos = paper.Pos("A", pd.Timestamp("2026-01-05"), 10.0, 1.0, high_water=10.0)
    assert paper._signal_exit(pos, {"rank": 1, "days_to_earnings": 2}, {"exit_before_earnings": 2}) == "earnings"
    assert paper._signal_exit(pos, {"rank": 1, "days_to_earnings": 3}, {"exit_before_earnings": 2}) is None


def test_eps_growth_acceleration_and_ttm(tmp_path):
    con = storage.connect(tmp_path / "g.db")
    qs = pd.date_range("2024-02-01", periods=10, freq="91D")
    events.save_earnings(con, pd.DataFrame({
        "ticker": "AAA", "ann_ts": [str(q) for q in qs], "signal_date": [q.strftime("%Y-%m-%d") for q in qs],
        "eps_est": 1.0, "eps_act": [1.0, 1.0, 1.0, 1.0, 1.2, 1.3, 1.5, 1.8, 2.0, 2.4], "surprise": 0.1}))
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", "2026-07-01")]
    p = events.earnings_panel(con, days, ["AAA"])
    r = p.loc[("2025-10-30", "AAA")]
    assert r.eps_q_yoy == pytest.approx(0.8) and r.eps_q_yoy_prev == pytest.approx(0.5)
    assert r.eps_accel == pytest.approx(0.3)
    assert r.eps_ttm_yoy == pytest.approx(5.8 / 4 - 1)
    assert np.isnan(p.loc[("2025-01-29", "AAA"), "eps_q_yoy"])     # before the first YoY quarter
    # tiny year-ago base -> no growth % (O'Neil's 1c-vs-10c trap)
    con2 = storage.connect(tmp_path / "h.db")
    events.save_earnings(con2, pd.DataFrame({
        "ticker": "BBB", "ann_ts": [str(q) for q in qs[:5]], "signal_date": [q.strftime("%Y-%m-%d") for q in qs[:5]],
        "eps_est": 0.1, "eps_act": [0.01, 0.2, 0.2, 0.2, 0.10], "surprise": 0.1}))
    p2 = events.earnings_panel(con2, days, ["BBB"])
    assert p2["eps_q_yoy"].isna().all()


def test_robustness_splits_clustered_events():
    from swingrank import research
    idx = pd.bdate_range("2024-01-01", periods=300)
    rng = np.random.default_rng(0)
    C = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (300, 40)), axis=0)), index=idx,
                     columns=[f"T{i}" for i in range(39)] + ["SPY"])
    bars = {"Open": C, "High": C, "Low": C, "Close": C}
    ew = research.equal_weight(bars)
    # 30 events crammed into one week + 20 spread out
    ev = [(idx[100].strftime("%Y-%m-%d"), f"T{i}") for i in range(30)] + \
         [(idx[10 + 12 * k].strftime("%Y-%m-%d"), f"T{k}") for k in range(20)]
    r = research.robustness({"oversold_deep": ev}, bars, ew, keys=["oversold_deep"])[0]
    assert r["n"] == 50 and r["weeks"] == 21
    assert r["busiest_month"]["n"] >= 30 and r["ex_busiest"]["n"] <= 20
    assert {"calm", "stress", "by_quarter", "t_weekly"} <= set(r)
