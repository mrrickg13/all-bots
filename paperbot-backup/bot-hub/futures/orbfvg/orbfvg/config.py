"""Strategy parameters and instrument cost models."""
from __future__ import annotations

from dataclasses import dataclass, asdict, replace

# Minutes since midnight, New York time.
RTH_OPEN = 9 * 60 + 30   # 09:30
RTH_CLOSE = 16 * 60      # 16:00


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def parse_hhmm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


@dataclass(frozen=True)
class Params:
    or_minutes: int = 15
    breakout_tf: int = 5            # minutes: 1 or 5
    fvg_window: int = 10            # 1-min bars after the breakout bar
    disp_atr: float = 1.0           # c2 body >= disp_atr * ATR14(1-min)
    entry_mode: str = "limit"       # "limit" at gap edge, or "market"
    entry_timeout: int = 10         # bars a limit stays working
    stop_buffer_ticks: int = 1
    target: str = "his"             # "1R", "1.5R", "2R", "his" (1R, 2R if small stop)
    small_stop_pct: float = 0.12    # percent of price; ~30 NQ points
    last_entry: int = 11 * 60       # no new entries at/after this minute
    flat_by: int = 11 * 60 + 30     # flatten at the close of the bar ending here
    chop_band: tuple[float, float] | None = None   # OR-width percentile band, e.g. (20, 80)
    bias: str = "off"               # "off", "prior_close", "sma20"

    def label(self) -> str:
        d = asdict(Params())
        parts = []
        for k, v in asdict(self).items():
            if v != d[k]:
                if k in ("last_entry", "flat_by"):
                    v = hhmm(v)
                parts.append(f"{k}={v}")
        return ", ".join(parts) if parts else "default"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["last_entry"] = hhmm(self.last_entry)
        d["flat_by"] = hhmm(self.flat_by)
        d["chop_band"] = list(self.chop_band) if self.chop_band else None
        return d

    @staticmethod
    def from_dict(d: dict) -> "Params":
        d = dict(d)
        for k in ("last_entry", "flat_by"):
            if isinstance(d.get(k), str):
                d[k] = parse_hhmm(d[k])
        if d.get("chop_band") is not None:
            d["chop_band"] = tuple(d["chop_band"])
        return Params(**d)

    def with_(self, **kw) -> "Params":
        return replace(self, **kw)


@dataclass(frozen=True)
class Instrument:
    symbol: str
    tick: float                  # minimum price increment
    point_value: float           # dollars per 1.0 price move per unit (share or contract)
    slip_ticks: float = 0.0      # futures: slippage per side in ticks
    slip_fixed: float = 0.0      # stocks: slippage per side in price units (e.g. $0.01)
    slip_bps: float = 0.0        # stocks: extra slippage per side in basis points of price
    commission: float = 0.0      # dollars per unit per side

    def cost_per_side(self, price: float, slip_mult: float = 1.0) -> float:
        """Cost of one fill, in price units per unit traded."""
        slip = self.slip_ticks * self.tick + self.slip_fixed + self.slip_bps * 1e-4 * price
        return slip * slip_mult + self.commission / self.point_value


# Commission for NQ/MNQ is a placeholder until the broker is chosen; set it with
# --commission. QQQ/SPY follow the handoff cost table (1 cent/share + 1 bp per side).
INSTRUMENTS = {
    "QQQ": Instrument("QQQ", tick=0.01, point_value=1.0, slip_fixed=0.01, slip_bps=1.0),
    "SPY": Instrument("SPY", tick=0.01, point_value=1.0, slip_fixed=0.01, slip_bps=1.0),
    "NQ": Instrument("NQ", tick=0.25, point_value=20.0, slip_ticks=1.0, commission=2.50),
    "MNQ": Instrument("MNQ", tick=0.25, point_value=2.0, slip_ticks=1.0, commission=0.85),
}


def instrument(symbol: str, commission: float | None = None) -> Instrument:
    inst = INSTRUMENTS[symbol.upper()]
    if commission is not None:
        inst = replace(inst, commission=commission)
    return inst
