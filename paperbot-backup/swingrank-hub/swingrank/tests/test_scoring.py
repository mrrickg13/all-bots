import numpy as np
import pandas as pd
import pytest

from swingrank.config import ConfigError, validate
from swingrank.scoring import normalize, score

CFG = {
    "normalize": "universe_percentile",
    "universe": {"min_coverage": 0},
    "pillars": {"momentum": 2, "risk": 1},
    "factors": {"momentum": {"ret_1m": 1, "ret_3m": 1}, "risk": {"volatility_60d": 1}},
}


def frame():
    raw = pd.DataFrame({
        "ret_1m": [0.10, 0.05, 0.00, -0.05],
        "ret_3m": [0.20, np.nan, 0.00, -0.10],
        "volatility_60d": [0.50, 0.30, 0.20, np.nan],
    }, index=["A", "B", "C", "D"])
    meta = pd.DataFrame({"sector": ["X"] * 4, "price": 10.0, "adv20": 1e8}, index=raw.index)
    return raw, meta


def test_percentiles_symmetric_and_direction():
    raw, meta = frame()
    s = normalize(raw, meta.sector, CFG)
    assert s.loc["A", "ret_1m"] == pytest.approx(87.5)
    assert s.loc["D", "ret_1m"] == pytest.approx(12.5)
    # volatility: lower is better -> C (0.20) best
    assert s["volatility_60d"].idxmax() == "C"


def test_flip_reverses_direction():
    raw, meta = frame()
    s = normalize(raw, meta.sector, {**CFG, "flip": ["volatility_60d"]})
    assert s["volatility_60d"].idxmax() == "A"


def test_contributions_sum_to_total_and_missing_renormalizes():
    raw, meta = frame()
    table, contrib = score(raw, meta, CFG)
    sums = contrib.groupby("ticker").contribution.sum()
    for t in raw.index:
        assert table.loc[t, "total"] == pytest.approx(50 + sums[t])
    eff = contrib.groupby("ticker").eff_weight.sum()
    assert np.allclose(eff.values, 1.0)          # missing data redistributes, not zero
    # B is missing ret_3m: momentum pillar = ret_1m only
    b = contrib[(contrib.ticker == "B") & (contrib.factor == "ret_3m")]
    assert b.eff_weight.iloc[0] == 0
    assert table.loc["B", "coverage"] == pytest.approx(1 - (2 / 3) * 0.5)


def test_sector_fallback_for_small_sectors():
    raw, meta = frame()
    meta["sector"] = ["X", "X", "Y", "Y"]
    cfg = {**CFG, "normalize": "sector_percentile", "min_sector_size": 3}
    s_sec = normalize(raw, meta.sector, cfg)
    s_uni = normalize(raw, meta.sector, CFG)
    pd.testing.assert_frame_equal(s_sec, s_uni)  # both sectors too small -> universe


def test_validate_rejects_unknown_factor():
    with pytest.raises(ConfigError):
        validate({"pillars": {"a": 1}, "factors": {"a": {"not_a_factor": 1}}})
