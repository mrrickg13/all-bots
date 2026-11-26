from datetime import date

import pandas as pd
import pytest

from swingrank import storage
from swingrank.factors import compute_congress_factors
from swingrank.providers import congress


def test_parse_amount():
    assert congress.parse_amount("$1,001 - $15,000") == (1001, 15000)
    assert congress.parse_amount("Over $50,000,000") == (5e7, 5e7)
    lo, hi = congress.parse_amount(None)
    assert lo != lo and hi != hi   # NaN


def trades():
    return pd.DataFrame({
        "politician_id": [1, 2, 3, 1, 4],
        "politician_name": ["Ann Lee", "Bob Ray", "Cy Fox", "Ann Lee", "Dee Kim"],
        "ticker": ["NVDA", "NVDA", "NVDA", "XOM", "BRK.B"],
        "trade_type": ["Buy", "Purchase", "Sell", "Sale (Partial)", "Exchange"],
        "amount_low": [1001, 15001, 1001, 50001, 1001],
        "amount_high": [15000, 50000, 15000, 100000, 15000],
    })


def test_congress_factors():
    f = compute_congress_factors(trades(), ["NVDA", "XOM", "BRK-B", "AAPL"], leaders=["ann lee"])
    assert f.loc["NVDA", "congress_net_buyers_30d"] == 1          # 2 buyers - 1 seller
    assert f.loc["XOM", "congress_net_buyers_30d"] == -1
    assert f.loc["BRK-B", "congress_net_buyers_30d"] == 0         # exchange ignored
    assert f.loc["AAPL", "congress_net_buyers_30d"] == 0          # no trades -> zero, not missing
    assert f.loc["NVDA", "congress_net_buy_usd_30d"] == pytest.approx(8000.5 + 32500.5 - 8000.5)
    assert f.loc["NVDA", "congress_leader_net_buyers_30d"] == 1
    assert f.loc["XOM", "congress_leader_net_buyers_30d"] == -1
    assert compute_congress_factors(None, ["NVDA"]).isna().all().all()


class Resp:
    def __init__(self, rows, status=200):
        self._rows, self.status_code, self.headers, self.text = rows, status, {}, ""

    def json(self):
        return self._rows

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_sync_backfills_then_increments(tmp_path, monkeypatch):
    calls = []

    def fake_get(self, url, params=None, timeout=None):
        calls.append(params)
        if params["chamber"] == "Senate" or params["offset"] > 0:
            return Resp([])
        return Resp([{"id": 1, "politician_id": 9, "politician_name": "Ann Lee", "chamber": "House",
                      "ticker": "NVDA", "trade_type": "Buy", "amount_range": "$1,001 - $15,000",
                      "transaction_date": "2026-10-01", "disclosure_date": "2026-10-20"}])

    monkeypatch.setattr(congress.requests.Session, "get", fake_get)
    con = storage.connect(tmp_path / "t.db")
    assert congress.sync(con, "k", today=date(2026, 10, 25)) == 1
    assert calls[0]["date_from"] == "2026-09-25" and calls[0]["asset_type"] == "Stock"   # 30-day backfill
    calls.clear()
    congress.sync(con, "k", today=date(2026, 10, 26))
    assert calls[0]["date_from"] == "2026-10-15"                  # last disclosure - 5 day overlap
    assert con.execute("SELECT COUNT(*) FROM congress_trades").fetchone()[0] == 1   # deduped by id
    got = congress.load(con, "2026-10-25")
    assert list(got.ticker) == ["NVDA"] and got.amount_high.iloc[0] == 15000
    assert congress.load(con, "2026-12-30").empty                 # outside 30-day window


def test_out_of_credits_raises(monkeypatch):
    monkeypatch.setattr(congress.requests.Session, "get", lambda *a, **k: Resp([], 402))
    with pytest.raises(RuntimeError, match="credits"):
        congress.fetch("2026-10-01", "2026-10-25", "k")
