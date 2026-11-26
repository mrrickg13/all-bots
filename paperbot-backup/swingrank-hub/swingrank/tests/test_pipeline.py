import numpy as np
import pandas as pd

from swingrank import storage
from swingrank.pipeline import carry_forward


def test_carry_forward_fills_failed_fundamentals(tmp_path):
    con = storage.connect(tmp_path / "t.db")
    f_old = pd.DataFrame({"roe": [0.2, 0.1], "ret_1m": [0.05, 0.01]}, index=["XOM", "CVX"])
    m_old = pd.DataFrame({"name": ["Exxon", "Chevron"], "sector": ["Energy", "Energy"],
                          "price": 100.0, "adv20": 1e9, "market_cap": 1e11}, index=f_old.index)
    storage.save_run(con, "2026-10-20", f_old, m_old, "x", False)

    f_new = pd.DataFrame({"roe": [np.nan, 0.12], "ret_1m": [0.07, 0.02]}, index=["XOM", "CVX"])
    m_new = pd.DataFrame({"name": [None, "Chevron"], "sector": [None, "Energy"],
                          "price": 101.0, "adv20": 1e9, "market_cap": 1e11}, index=f_new.index)
    assert carry_forward(con, "2026-10-23", f_new, m_new) == 1
    assert f_new.loc["XOM", "roe"] == 0.2 and m_new.loc["XOM", "sector"] == "Energy"
    assert f_new.loc["XOM", "ret_1m"] == 0.07        # price factors never carried
    assert f_new.loc["CVX", "roe"] == 0.12           # fresh data untouched
    # too old -> not used
    f_late = f_new.copy(); f_late.loc["XOM", "roe"] = np.nan
    assert carry_forward(con, "2026-11-30", f_late, m_new.copy()) == 0
