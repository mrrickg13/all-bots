from datetime import datetime, timezone

import pytest

from orbfvg.__main__ import load_env
from orbfvg.alpaca import Alpaca, fetch, rth_rows
from orbfvg.backtest import contexts
from orbfvg.config import Params, instrument
from orbfvg.sessions import build_days
from orbfvg.store import Store
from orbfvg.strategy import evaluate
from orbfvg.synth import random_walk_rows
from orbfvg.walkforward import oat_variants, run_lab, split_days

QQQ = instrument("QQQ")


@pytest.fixture(scope="module")
def synth_days():
    days, _ = build_days(random_walk_rows(120, seed=3), None)
    return days


# ---------- causality: live-style prefixes give the same answer as the full day
@pytest.mark.parametrize("p", [Params(), Params(breakout_tf=1, disp_atr=0.5),
                               Params(entry_mode="market", or_minutes=5)])
def test_causality(synth_days, p):
    ctxs = contexts(synth_days, p.or_minutes)
    checked = 0
    for day, ctx in zip(synth_days[:60], ctxs[:60]):
        full = evaluate(day, p, QQQ, ctx)
        if full.setup is None:
            continue
        j = full.setup.signal_idx
        for n in range(1, j + 1):                     # before the confirming bar closes
            assert evaluate(day.upto(n), p, QQQ, ctx).setup is None
        assert evaluate(day.upto(j + 1), p, QQQ, ctx).setup == full.setup
        checked += 1
    assert checked > 5


def test_contexts_use_only_prior_days(synth_days):
    ctxs = contexts(synth_days, 15)
    assert ctxs[0].prior_close is None and ctxs[0].sma20 is None
    assert ctxs[5].prior_close == synth_days[4].close
    assert ctxs[25].sma20 == pytest.approx(sum(d.close for d in synth_days[5:25]) / 20)
    assert len(ctxs[25].or_width_hist) == 20


# ---------- sessions
def _utc(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())


def _day_rows(date, open_utc_hour, n=390):
    base = _utc(f"{date}T{open_utc_hour:02d}:30:00")
    return [(base + 60 * i, 1, 1, 1, 1, 1) for i in range(n)]


def test_session_dst_conversion():
    rows = _day_rows("2024-01-16", 14) + _day_rows("2024-07-16", 13)   # EST, EDT
    days, rep = build_days(rows, {"2024-01-16": ("09:30", "16:00"), "2024-07-16": ("09:30", "16:00")})
    assert [d.date for d in days] == ["2024-01-16", "2024-07-16"]
    assert all(d.minute[0] == 570 and d.minute[-1] == 959 for d in days)


def test_session_drops_early_close_holiday_and_gaps():
    cal = {"2024-11-29": ("09:30", "13:00"), "2024-12-02": ("09:30", "16:00"),
           "2024-12-03": ("09:30", "16:00")}
    rows = (_day_rows("2024-11-29", 14) + _day_rows("2024-11-28", 14)      # Thanksgiving: not in cal
            + _day_rows("2024-12-02", 14)[1:]                              # missing 09:30
            + _day_rows("2024-12-03", 14))
    # pre/post-market bars are ignored
    rows += [(_utc("2024-12-03T13:00:00"), 1, 1, 1, 1, 1), (_utc("2024-12-03T21:30:00"), 1, 1, 1, 1, 1)]
    days, rep = build_days(sorted(rows), cal)
    assert [d.date for d in days] == ["2024-12-03"]
    assert len(days[0].minute) == 390
    assert rep.dropped == {"early close": 1, "not a trading day": 1, "missing 09:30 bar": 1}


def test_approx_calendar_fallback():
    days, rep = build_days(_day_rows("2024-11-29", 14) + _day_rows("2024-12-03", 14), None)
    assert [d.date for d in days] == ["2024-12-03"]


# ---------- Alpaca loader against a fake HTTP server
class FakeAlpaca:
    def __init__(self):
        self.calls = []
        self.fail_once = True

    def __call__(self, url, params, headers):
        self.calls.append((url, dict(params)))
        assert headers["APCA-API-KEY-ID"] == "k"
        if self.fail_once:
            self.fail_once = False
            return 429, {"message": "slow down"}
        start = params["start"]
        month = start[:7]
        # two pages per month: one RTH bar + one pre-market bar, then one more RTH bar
        if "page_token" not in params:
            return 200, {"bars": [{"t": f"{month}-02T14:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10},
                                  {"t": f"{month}-02T12:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}],
                         "next_page_token": "p2"}
        return 200, {"bars": [{"t": f"{month}-02T14:31:00Z", "o": 1.5, "h": 2, "l": 1, "c": 1.8, "v": 5}],
                     "next_page_token": None}


def test_fetch_paginates_filters_and_caches(tmp_path):
    fake = FakeAlpaca()
    client = Alpaca("k", "s", http_get=fake, min_interval=0, sleep=lambda s: None)
    store = Store(tmp_path / "b.sqlite")
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    now = datetime(2024, 3, 15, tzinfo=timezone.utc)
    added = fetch(store, client, "QQQ", start, now=now, log=lambda *_: None)
    assert added == 6                                  # 2 RTH bars x 3 months
    assert store.bar_count("QQQ") == 6
    assert fake.calls[0][1]["feed"] == "sip"
    first_run_calls = len(fake.calls)
    fetch(store, client, "QQQ", start, now=now, log=lambda *_: None)
    assert len(fake.calls) - first_run_calls == 2      # only the unfinished March is refetched
    assert store.bar_count("QQQ") == 6                 # no duplicates


def test_rth_rows_dst():
    rows = rth_rows([{"t": "2024-07-01T13:30:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1},
                     {"t": "2024-07-01T13:29:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1},
                     {"t": "2024-07-01T20:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}])
    assert len(rows) == 1


def test_missing_key_errors():
    with pytest.raises(Exception, match="ALPACA_API_KEY_ID"):
        Alpaca("", "")


def test_env_strips_crlf(tmp_path):
    p = tmp_path / ".env"
    p.write_bytes(b"ALPACA_API_KEY_ID=abc\r\nALPACA_API_SECRET_KEY='xyz'\r\n# c\r\n")
    assert load_env(p) == {"ALPACA_API_KEY_ID": "abc", "ALPACA_API_SECRET_KEY": "xyz"}


# ---------- walk-forward bookkeeping
def test_variant_grid_is_small():
    v = oat_variants()
    assert len(v) == 23 and v[0][0] == "default"
    assert len({p for _, _, p in v}) == 23


def test_split_60_40(synth_days):
    tr, ho = split_days(synth_days)
    assert len(tr) == int(len(synth_days) * 0.6) and tr[-1] + 1 == ho[0]


def test_lab_selects_at_most_three_and_reports_all(synth_days):
    res = run_lab(synth_days, QQQ, min_train_trades=5, log=lambda *_: None)
    assert res["variants_tried"] == len(res["tried"]) >= 23
    assert 1 <= len(res["selected"]) <= 3
    exps = [t["train"]["x1"]["expectancy_r"] for t in res["selected"]]
    assert exps == sorted(exps, reverse=True)
    for r in res["selected"]:
        assert set(r["gate"]["checks"]) and "heldout" in r
    assert "heldout" not in res["tried"][0]           # unselected variants never see held-out
