import numpy as np
import pandas as pd
import pytest

from swingrank.factors import (compute_fundamental_factors, compute_insider_factors,
                               compute_price_factors, compute_revision_factors, headline_score)
from swingrank.providers import alt

OI_HTML = """<html><body><table class="tinytable"><thead><tr>
<th>X</th><th>Filing&nbsp;Date</th><th>Trade&nbsp;Date</th><th>Ticker</th><th>Insider Name</th>
<th>Title</th><th>Trade&nbsp;Type</th><th>Price</th><th>Qty</th><th>Owned</th><th>&Delta;Own</th><th>Value</th>
</tr></thead><tbody>
<tr><td>M</td><td>2026-10-20</td><td>2026-10-17</td><td>ABC</td><td>Doe Jane</td><td>CEO</td><td>P - Purchase</td><td>$10.00</td><td>+1,000</td><td>5,000</td><td>+25%</td><td>+$10,000</td></tr>
<tr><td></td><td>2026-10-21</td><td>2026-10-18</td><td>ABC</td><td>Roe Rick</td><td>CFO</td><td>P - Purchase</td><td>$10.00</td><td>+500</td><td>2,000</td><td>+33%</td><td>+$5,000</td></tr>
<tr><td></td><td>2026-10-21</td><td>2026-10-18</td><td>BRK.B</td><td>Smith Al</td><td>Dir</td><td>P - Purchase</td><td>$400</td><td>+10</td><td>100</td><td>+11%</td><td>+$4,000</td></tr>
</tbody></table></body></html>"""


class R:
    def __init__(self, text):
        self.text = text


def test_openinsider_parse_and_insider_factors(monkeypatch):
    monkeypatch.setattr(alt.requests, "get", lambda *a, **k: R(OI_HTML))
    trades = alt.fetch_insider_trades()
    assert set(trades.side) == {"P", "S"} and "BRK-B" in set(trades.ticker)
    f = compute_insider_factors(trades, ["ABC", "BRK-B", "ZZZ"])
    assert f.loc["ABC", "insider_cluster_30d"] == 2
    assert f.loc["ZZZ", "insider_cluster_30d"] == 0          # fetch ok -> zero, not missing
    # same fixture served for both buys and sells, so net is 0
    assert f.loc["ABC", "insider_net_buy_usd"] == pytest.approx(0)


def test_insider_fetch_failure_is_missing():
    f = compute_insider_factors(None, ["ABC"])
    assert f.isna().all().all()


def test_revisions_and_fundamentals():
    trend = pd.DataFrame({"current": [1.1, 1.2, 4.4, 5.0], "30daysAgo": [1.0, 1.2, 4.0, 5.0]},
                         index=["0q", "+1q", "0y", "+1y"])
    hist = pd.DataFrame({"surprisePercent": [0.02, 0.07]},
                        index=pd.to_datetime(["2026-06-30", "2026-03-31"]))
    r = compute_revision_factors(trend, hist)
    assert r["eps_est_change_30d"] == pytest.approx(0.1)
    assert r["earnings_surprise"] == pytest.approx(0.02)     # most recent quarter
    f = compute_fundamental_factors({"marketCap": 1e9, "freeCashflow": 5e7, "enterpriseToEbitda": -3,
                                     "sector": "Technology"})
    assert f["fcf_yield"] == pytest.approx(0.05) and np.isnan(f["ev_ebitda"])


def test_price_factors_shapes():
    idx = pd.bdate_range("2025-01-01", periods=260)
    close = pd.DataFrame({"UP": np.linspace(10, 20, 260), "DN": np.linspace(20, 10, 260)}, index=idx)
    vol = pd.DataFrame(1e6, index=idx, columns=close.columns)
    pf = compute_price_factors(close, vol, pd.Series(np.linspace(100, 110, 260), index=idx))
    assert pf.loc["UP", "above_50_200dma"] == 3 and pf.loc["DN", "above_50_200dma"] == 0
    assert pf.loc["UP", "rs_vs_spy"] > 0 > pf.loc["DN", "rs_vs_spy"]
    assert pf.loc["UP", "max_drawdown_90d"] == pytest.approx(0)
    assert pf.loc["UP", "extension_50dma"] > 0 > pf.loc["DN", "extension_50dma"]
    # straight-line rise: RSI pinned at 100 -> 25 points above the zone; straight fall -> 50 below
    assert pf.loc["UP", "rsi_out_of_zone"] == pytest.approx(25)
    assert pf.loc["DN", "rsi_out_of_zone"] == pytest.approx(50)
    assert headline_score(["Acme beats estimates, raises guidance"]) > 0
