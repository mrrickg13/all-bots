"""Strategy + bot configuration. Every knob of the setup lives here so you can
backtest variations without touching the engine."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import time
from pathlib import Path

import yaml

POINT_VALUE = {"NQ": 20.0, "MNQ": 2.0, "ES": 50.0, "MES": 5.0}
TICK = {"NQ": 0.25, "MNQ": 0.25, "ES": 0.25, "MES": 0.25}


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class Config:
    # --- instrument ---
    symbol: str = "MNQ"               # point value / tick come from this
    contracts: int = 1                # fixed size (used when risk_usd is 0)
    risk_usd: float = 0.0             # >0 => size so stop-out ~= this many $
    max_contracts: int = 10

    # --- session (America/New_York) ---
    or_start: str = "09:30"
    or_minutes: int = 15              # 15-minute opening range
    entry_cutoff: str = "11:00"       # no new entries after this
    flatten_time: str = "15:55"       # hard flat
    max_hold_min: int = 0             # 0 = no time stop

    # --- breakout ---
    breakout_tf_min: int = 1          # TF of the candle that must CLOSE outside the OR
    breakout_buffer_pts: float = 0.0  # close must exceed OR level by this much
    reset_on_reentry: bool = True     # close back inside OR cancels the breakout

    # --- FVG trigger (1-minute) ---
    fvg_window_bars: int = 10         # FVG must print within N 1m bars of breakout
    min_gap_pts: float = 2.0          # smallest gap that counts
    displacement_mult: float = 1.2    # middle candle body >= mult * avg body
    displacement_lookback: int = 20
    entry_mode: str = "close"         # "close" = market at FVG candle close
                                      # "retrace" = limit at near edge of gap
    retrace_expiry_bars: int = 5
    fill_through_ticks: int = 1     # limit fills only if price trades THROUGH by N ticks

    # --- risk / targets ---
    stop_buffer_ticks: int = 2        # beyond FVG first candle's extreme
    max_risk_pts: float = 60.0        # skip setups with a wider stop
    base_r: float = 1.0               # default target
    extended_r: float = 2.0           # used when stop is tight
    extended_if_risk_under: float = 30.0   # "2R when stop < 30 NQ pts"

    # --- filters ---
    htf_bias: str = "off"             # off | prior_close | vwap
    max_trades_per_day: int = 2
    stop_after_win: bool = True
    max_daily_loss_r: float = 2.0     # stop trading for the day after -2R

    # --- fills ---
    slippage_ticks: int = 1           # per market/stop fill
    commission_per_side: float = 0.62 # per contract (MNQ-ish all-in)

    # --- bot runtime ---
    feed: str = "yfinance"            # yfinance | csv
    yf_ticker: str = "NQ=F"
    poll_seconds: int = 20
    data_dir: str = "data"

    # derived ----------------------------------------------------------
    @property
    def point_value(self) -> float:
        return POINT_VALUE[self.symbol]

    @property
    def tick(self) -> float:
        return TICK[self.symbol]

    @property
    def t_or_start(self) -> time:
        return _t(self.or_start)

    @property
    def t_entry_cutoff(self) -> time:
        return _t(self.entry_cutoff)

    @property
    def t_flatten(self) -> time:
        return _t(self.flatten_time)

    @classmethod
    def load(cls, path: str | Path | None) -> "Config":
        if not path or not Path(path).exists():
            return cls()
        raw = yaml.safe_load(Path(path).read_text()) or {}
        raw.pop("engine", None)
        known = {f for f in cls.__dataclass_fields__}
        bad = set(raw) - known
        if bad:
            raise ValueError(f"Unknown config keys: {sorted(bad)}")
        return cls(**raw)

    def dump(self) -> dict:
        return asdict(self)
