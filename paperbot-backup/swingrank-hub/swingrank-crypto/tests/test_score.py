import pandas as pd
from swingrank_crypto.score import score

CFG = {"pillars": {"a": 1, "b": 1}, "factors": {"a": {"ret_7d": 1}, "b": {"volatility_30d": 1}}}


def test_direction_and_missing():
    raw = pd.DataFrame({"ret_7d": [0.1, 0.0, -0.1], "volatility_30d": [0.5, None, 1.0]}, index=["X", "Y", "Z"])
    s = score(raw, CFG)
    assert s.index[0] == "X"                       # best return and lowest volatility
    assert s.loc["Y", "b"] != s.loc["Y", "b"]      # missing pillar stays NaN, not zero
    assert s.loc["Y", "score"] == s.loc["Y", "a"]  # its weight is redistributed


def test_weights_zero_switch_off():
    cfg = {"pillars": {"a": 1, "b": 0}, "factors": CFG["factors"]}
    raw = pd.DataFrame({"ret_7d": [0.1, -0.1], "volatility_30d": [2.0, 0.1]}, index=["X", "Z"])
    assert score(raw, cfg).index[0] == "X"
