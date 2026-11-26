"""PD array -> liquidity sweep (+ optional SMT) -> displacement -> FVG / IFVG engine.

One engine for two playbooks (see configs/):
  * ict.yaml        HTF FVG as PD array, sweep of an LTF swing low/high inside it,
                    displacement, FVG in the 50-79% discount of the leg, limit at
                    the FVG, stop beyond the sweep, target most recent opposing swing.
  * sweep_ifvg.yaml 03:00-04:00 NY range as liquidity, 15m PD array, inversion of
                    the FVG left by the sweep (IFVG), stop at IFVG low/high,
                    target opposing liquidity capped at 3R.

Feed it closed 1-minute bars (ts = bar open, America/New_York). HTF/LTF candles
are built internally; fills and exits are simulated on the 1m bars with the same
conservative rules as the ORB engine (stop wins a tie, slippage on stops/markets).
Optional `other` bar = the SMT companion (e.g. ES when trading NQ).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable, Optional

import yaml

from .config import POINT_VALUE, TICK
from .engine import Bar, Trade, NY


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class SweepConfig:
    engine: str = "sweep"
    symbol: str = "MNQ"
    contracts: int = 1
    risk_usd: float = 0.0
    max_contracts: int = 10

    # timeframes (minutes; built from 1m bars)
    htf_min: int = 60                 # PD arrays live here
    ltf_min: int = 5                  # sweep / displacement / FVG live here
    ltf_sec: int = 0                  # >0 overrides ltf_min (e.g. 30 for 30s IFVGs; needs sub-minute data)

    # PD arrays (HTF fair value gaps)
    pd_required: bool = True
    pd_min_gap_pts: float = 5.0
    pd_max_age_htf: int = 48          # forget zones older than N HTF bars
    pd_tolerance_pts: float = 0.0     # sweep low may sit this far outside the zone

    # liquidity
    liq_use_swings: bool = True
    swing_n: int = 2                  # fractal: N bars each side
    liq_lookback_ltf: int = 120
    liq_range: str = ""               # e.g. "03:00-04:00": its high/low become liquidity
    sweep_reclaim_bars: int = 2       # LTF bars allowed to close back over the level

    # SMT (needs companion bars)
    smt: str = "off"                  # off | require

    # trigger
    trigger: str = "fvg"              # fvg | ifvg
    setup_window_ltf: int = 12        # bars after the sweep to find the trigger
    require_displacement: bool = True
    displacement_mult: float = 1.5
    displacement_lookback: int = 20
    fvg_min_gap_pts: float = 2.0
    discount_min: float = 0.50        # FVG must overlap 50-79% retrace of the leg
    discount_max: float = 0.79        # (set 0 / 1 to disable)
    fvg_entry: str = "edge"           # edge | ce (50% of the gap)
    ifvg_entry: str = "close"         # close (market) | retest (limit at the gap)
    ifvg_lookback_ltf: int = 10
    order_expiry_ltf: int = 6
    fill_through_ticks: int = 1

    # risk / targets
    stop_mode: str = "swing"          # swing (beyond sweep extreme) | trigger (beyond FVG/IFVG)
    stop_buffer_ticks: int = 2
    max_risk_pts: float = 80.0
    target_mode: str = "swing"        # swing (most recent opposing swing/range level) | fixed
    fixed_r: float = 2.0
    min_r: float = 1.0                # skip if the swing target pays less
    max_r: float = 3.0                # cap the swing target

    # session / limits
    entry_windows: list = field(default_factory=lambda: ["09:30-11:30"])
    flatten_time: str = "15:55"
    max_trades_per_day: int = 2
    stop_after_win: bool = True
    max_daily_loss_r: float = 2.0

    # fills
    slippage_ticks: int = 1
    commission_per_side: float = 0.62

    # runtime
    feed: str = "yfinance"
    yf_ticker: str = "NQ=F"
    poll_seconds: int = 20
    data_dir: str = "data-ict"

    @property
    def point_value(self) -> float:
        return POINT_VALUE[self.symbol]

    @property
    def tick(self) -> float:
        return TICK[self.symbol]

    @property
    def ltf_seconds(self) -> int:
        return self.ltf_sec or self.ltf_min * 60

    @classmethod
    def from_dict(cls, raw: dict) -> "SweepConfig":
        bad = set(raw) - set(cls.__dataclass_fields__)
        if bad:
            raise ValueError(f"Unknown config keys: {sorted(bad)}")
        return cls(**raw)

    @classmethod
    def load(cls, path) -> "SweepConfig":
        return cls.from_dict(yaml.safe_load(Path(path).read_text()) or {})


# ---------------------------------------------------------------- helpers
class Agg:
    """Builds clock-aligned candles of `tf` seconds from smaller bars (1s or 1m)."""

    def __init__(self, tf_sec: int):
        self.tf = tf_sec
        self.cur: Optional[Bar] = None
        self._base: Optional[int] = None   # input bar size in seconds (detected)
        self._prev: Optional[datetime] = None

    def push(self, b: Bar) -> list[Bar]:
        out = []
        if self._prev is not None:
            d = int((b.ts - self._prev).total_seconds())
            if d > 0:
                self._base = d if self._base is None else min(self._base, d)
        self._prev = b.ts
        base = self._base or 60 if self.tf >= 60 else (self._base or 1)
        secs = b.ts.hour * 3600 + b.ts.minute * 60 + b.ts.second
        start = b.ts.replace(microsecond=0) - timedelta(seconds=secs % self.tf)
        if self.cur is not None and self.cur.ts != start:
            out.append(self.cur)          # gap in data: close the partial candle
            self.cur = None
        if self.cur is None:
            self.cur = Bar(start, b.o, b.h, b.l, b.c, b.v)
        else:
            c = self.cur
            c.h, c.l, c.c, c.v = max(c.h, b.h), min(c.l, b.l), b.c, c.v + b.v
        if (secs % self.tf) + base >= self.tf:   # last input bar of this candle
            out.append(self.cur)
            self.cur = None
        return out


@dataclass
class Zone:                     # HTF PD array
    side: int                   # +1 demand (bullish FVG), -1 supply
    lo: float
    hi: float
    idx: int


@dataclass
class Level:                    # liquidity
    side: int                   # -1 = sell-side (lows), +1 = buy-side (highs)
    price: float
    idx: int                    # LTF index where it formed
    kind: str = "swing"


@dataclass
class Gap:                      # LTF FVG
    side: int
    lo: float
    hi: float
    idx: int                    # index of candle 1
    c1_lo: float
    c1_hi: float
    inverted: bool = False


@dataclass
class Setup:
    side: int
    level: Level
    extreme: float              # sweep low (long) / high (short)
    idx: int
    zone: Optional[Zone]
    leg_ext: float              # running leg high (long) / low (short)
    cands: list = field(default_factory=list)   # FVGs waiting to reach discount


@dataclass
class Order:
    side: int
    limit: float
    stop: float
    target: float
    r_target: float
    risk: float
    n: int
    expires: datetime
    meta: dict


@dataclass
class Pos:
    side: int
    entry: float
    stop: float
    target: float
    r_target: float
    risk: float
    n: int
    t_in: datetime
    meta: dict


def _in_window(t: time, win: str) -> bool:
    a, b = (_t(x) for x in win.split("-"))
    return a <= t < b if a <= b else (t >= a or t < b)


# ---------------------------------------------------------------- engine
class SweepEngine:
    def __init__(self, cfg: SweepConfig, on_event: Optional[Callable[[str, dict], None]] = None):
        self.cfg = cfg
        self.on_event = on_event or (lambda k, d: None)
        self.htf_agg, self.ltf_agg, self.oth_agg = Agg(cfg.htf_min * 60), Agg(cfg.ltf_seconds), Agg(cfg.ltf_seconds)
        self.htf: list[Bar] = []
        self.ltf: list[Bar] = []
        self.oth: dict[datetime, Bar] = {}
        self.zones: list[Zone] = []
        self.levels: list[Level] = []
        self.gaps: list[Gap] = []
        self.pending_sweeps: list[tuple[Level, float, int]] = []
        self.setup: Optional[Setup] = None
        self.order: Optional[Order] = None
        self.position: Optional[Pos] = None
        self.trades: list[Trade] = []
        self.tday = None
        self._range: Optional[list] = None   # [hi, lo, published]
        self._last_1m: Optional[Bar] = None
        self._new_day(None)

    # ---- bookkeeping -------------------------------------------------------
    def _emit(self, kind, **d):
        self.on_event(kind, d)

    def _new_day(self, d):
        self.tday = d
        self.trades_today = 0
        self.won_today = False
        self.day_r = 0.0
        self._range = None
        self.levels = [l for l in self.levels if l.kind != "range"]

    def _can_enter(self, ts: datetime) -> bool:
        c = self.cfg
        t = ts.timetz().replace(tzinfo=None)
        return (any(_in_window(t, w) for w in c.entry_windows)
                and self.trades_today < c.max_trades_per_day
                and not (c.stop_after_win and self.won_today)
                and self.day_r > -abs(c.max_daily_loss_r)
                and self.position is None and self.order is None)

    def status_dict(self) -> dict:
        p = self.position
        return {
            "or_high": None, "or_low": None,
            "breakout": self.setup.side if self.setup else 0,
            "setup": None if not self.setup else {"side": self.setup.side, "level": self.setup.level.price,
                                                  "extreme": self.setup.extreme},
            "pd_zones": len(self.zones), "liquidity_levels": len(self.levels),
            "position": None if p is None else {"side": p.side, "entry": p.entry, "stop": p.stop,
                                                 "target": p.target, "contracts": p.n},
            "order": None if not self.order else {"side": self.order.side, "limit": self.order.limit},
            "trades_today": self.trades_today, "day_r": round(self.day_r, 2),
        }

    def _avg_body(self, end: int) -> float:
        h = self.ltf[max(0, end - self.cfg.displacement_lookback):end]
        return sum(b.body for b in h) / len(h) if h else 0.0

    def _is_disp(self, i: int, side: int) -> bool:
        b = self.ltf[i]
        if (b.c - b.o) * side <= 0:
            return False
        if not self.cfg.require_displacement:
            return True
        return b.body >= self.cfg.displacement_mult * max(self._avg_body(i), self.cfg.tick)

    # ---- main --------------------------------------------------------------
    def on_bar(self, bar: Bar, other: Optional[Bar] = None) -> None:
        bar.ts = bar.ts.astimezone(NY)
        d = (bar.ts + timedelta(hours=6)).date()          # 18:00 ET rollover
        if d != self.tday:
            if self.position and self._last_1m:
                self._exit(self._last_1m.c, self._last_1m.ts + timedelta(minutes=1), "eod")
            self.order = None
            self._new_day(d)
        self._last_1m = bar

        self._manage(bar)

        if other is not None:
            other.ts = other.ts.astimezone(NY)
            for ob in self.oth_agg.push(other):
                self.oth[ob.ts] = ob
        for hb in self.htf_agg.push(Bar(bar.ts, bar.o, bar.h, bar.l, bar.c, bar.v)):
            self._on_htf(hb)
        for lb in self.ltf_agg.push(Bar(bar.ts, bar.o, bar.h, bar.l, bar.c, bar.v)):
            self._on_ltf(lb)

    # ---- HTF: PD arrays ----------------------------------------------------
    def _on_htf(self, b: Bar) -> None:
        c = self.cfg
        self.htf.append(b)
        i = len(self.htf) - 1
        self.zones = [z for z in self.zones
                      if i - z.idx <= c.pd_max_age_htf
                      and not (z.side > 0 and b.c < z.lo) and not (z.side < 0 and b.c > z.hi)]
        if i >= 2:
            b1, b3 = self.htf[i - 2], b
            if b3.l - b1.h >= c.pd_min_gap_pts:
                self.zones.append(Zone(1, b1.h, b3.l, i))
                self._emit("pd_array", side=1, lo=b1.h, hi=b3.l, ts=str(b.ts))
            elif b1.l - b3.h >= c.pd_min_gap_pts:
                self.zones.append(Zone(-1, b3.h, b1.l, i))
                self._emit("pd_array", side=-1, lo=b3.h, hi=b1.l, ts=str(b.ts))

    def _zone_for(self, side: int, extreme: float) -> Optional[Zone]:
        tol = self.cfg.pd_tolerance_pts
        for z in reversed(self.zones):
            if z.side == side and z.lo - tol <= extreme <= z.hi + tol:
                return z
        return None

    # ---- LTF: liquidity, sweeps, triggers -----------------------------------
    def _on_ltf(self, b: Bar) -> None:
        c = self.cfg
        self.ltf.append(b)
        i = len(self.ltf) - 1
        t = b.ts.timetz().replace(tzinfo=None)

        # session range liquidity (e.g. 03:00-04:00)
        if c.liq_range:
            in_rng = _in_window(t, c.liq_range)
            if in_rng:
                if self._range is None:
                    self._range = [b.h, b.l, False]
                else:
                    self._range[0], self._range[1] = max(self._range[0], b.h), min(self._range[1], b.l)
            elif self._range and not self._range[2]:
                self._range[2] = True
                self.levels += [Level(1, self._range[0], i - 1, "range"), Level(-1, self._range[1], i - 1, "range")]
                self._emit("range_set", high=self._range[0], low=self._range[1], ts=str(b.ts))

        # swing liquidity (fractal confirmed n bars later)
        n = c.swing_n
        if c.liq_use_swings and i >= 2 * n:
            k = i - n
            w = self.ltf[k - n:i + 1]
            if all(self.ltf[k].h > x.h for j, x in enumerate(w) if j != n):
                self.levels.append(Level(1, self.ltf[k].h, k))
            if all(self.ltf[k].l < x.l for j, x in enumerate(w) if j != n):
                self.levels.append(Level(-1, self.ltf[k].l, k))
        self.levels = [l for l in self.levels if l.kind == "range" or i - l.idx <= c.liq_lookback_ltf]

        # LTF FVGs (for IFVG + bookkeeping)
        if i >= 2:
            b1, b3 = self.ltf[i - 2], b
            if b3.l - b1.h >= c.fvg_min_gap_pts:
                self.gaps.append(Gap(1, b1.h, b3.l, i - 2, b1.l, b1.h))
            elif b1.l - b3.h >= c.fvg_min_gap_pts:
                self.gaps.append(Gap(-1, b3.h, b1.l, i - 2, b1.l, b1.h))
            self.gaps = [g for g in self.gaps if i - g.idx <= 4 * c.ifvg_lookback_ltf]

        self._detect_sweeps(b, i)
        if self.setup:
            self._progress(b, i)

    def _detect_sweeps(self, b: Bar, i: int) -> None:
        c = self.cfg
        # new wicks through untaken levels
        for lv in list(self.levels):
            if lv.idx >= i - (c.swing_n if lv.kind == "swing" else 0):
                continue
            through = b.l < lv.price if lv.side < 0 else b.h > lv.price
            if through:
                self.levels.remove(lv)
                ext = b.l if lv.side < 0 else b.h
                self.pending_sweeps.append((lv, ext, i))
        # reclaims
        keep = []
        best = None
        for lv, ext, i0 in self.pending_sweeps:
            ext = min(ext, b.l) if lv.side < 0 else max(ext, b.h)
            reclaimed = b.c > lv.price if lv.side < 0 else b.c < lv.price
            if reclaimed:
                cand = (lv, ext, i0)
                if best is None or (ext < best[1] if lv.side < 0 else ext > best[1]):
                    best = cand
            elif i - i0 < c.sweep_reclaim_bars:
                keep.append((lv, ext, i0))
        self.pending_sweeps = keep
        if best is None or self.setup is not None or not self._can_enter(b.ts):
            return
        lv, ext, _ = best
        side = 1 if lv.side < 0 else -1          # swept lows -> long
        zone = self._zone_for(side, ext)
        if c.pd_required and zone is None:
            self._emit("skip", why="sweep outside PD array", ts=str(b.ts), level=lv.price)
            return
        if c.smt == "require" and not self._smt(lv, side, i):
            self._emit("skip", why="no SMT", ts=str(b.ts), level=lv.price)
            return
        self.setup = Setup(side, lv, ext, i, zone, b.h if side > 0 else b.l)
        self._emit("sweep", side=side, level=lv.price, liq=lv.kind, extreme=ext, ts=str(b.ts),
                   pd=None if not zone else [zone.lo, zone.hi])

    def _smt(self, lv: Level, side: int, i: int) -> bool:
        """Primary took the level; companion did NOT take its own equivalent extreme."""
        o = [self.oth.get(x.ts) for x in self.ltf]
        ref = o[lv.idx]
        after = [x for x in o[lv.idx + 1:i + 1] if x is not None]
        if ref is None or not after:
            return False
        return min(x.l for x in after) > ref.l if side > 0 else max(x.h for x in after) < ref.h

    def _progress(self, b: Bar, i: int) -> None:
        c, s = self.cfg, self.setup
        if s.side > 0:
            s.extreme = min(s.extreme, b.l)
            s.leg_ext = max(s.leg_ext, b.h)
            dead = b.c < s.extreme
        else:
            s.extreme = max(s.extreme, b.h)
            s.leg_ext = min(s.leg_ext, b.l)
            dead = b.c > s.extreme
        if dead or i - s.idx > c.setup_window_ltf or not self._can_enter(b.ts):
            self._emit("setup_expired", side=s.side, ts=str(b.ts))
            self.setup = None
            return
        if c.trigger == "ifvg":
            self._try_ifvg(b, i)
        else:
            self._try_fvg(b, i)

    def _try_fvg(self, b: Bar, i: int) -> None:
        """Collect displacement FVGs after the sweep; enter one once it sits in the
        discount (long) / premium (short) of the leg as the leg keeps extending."""
        c, s = self.cfg, self.setup
        if i >= 2 and i - 2 >= s.idx - 1:
            b1, b3 = self.ltf[i - 2], b
            lo, hi = (b1.h, b3.l) if s.side > 0 else (b3.h, b1.l)
            if hi - lo >= c.fvg_min_gap_pts and self._is_disp(i - 1, s.side):
                s.cands.append(dict(lo=lo, hi=hi, stop=b1.l if s.side > 0 else b1.h, idx=i - 2))
        # drop gaps price has already closed through
        s.cands = [g for g in s.cands if (b.c >= g["lo"] if s.side > 0 else b.c <= g["hi"])]
        rng = abs(s.leg_ext - s.extreme)
        if rng <= 0:
            return
        if s.side > 0:
            z_lo, z_hi = s.leg_ext - c.discount_max * rng, s.leg_ext - c.discount_min * rng
        else:
            z_lo, z_hi = s.leg_ext + c.discount_min * rng, s.leg_ext + c.discount_max * rng
        for g in reversed(s.cands):                      # newest first
            if g["hi"] < z_lo or g["lo"] > z_hi:
                continue
            limit = (g["lo"] + g["hi"]) / 2 if c.fvg_entry == "ce" else (g["hi"] if s.side > 0 else g["lo"])
            if (b.c - limit) * s.side <= 0:              # already trading inside/through it
                continue
            self._place(limit, g["stop"], b, market=False, meta=dict(gap_lo=g["lo"], gap_hi=g["hi"]))
            return

    def _try_ifvg(self, b: Bar, i: int) -> None:
        c, s = self.cfg, self.setup
        opp = -s.side
        for g in self.gaps:
            if g.side != opp or g.inverted or g.idx < s.idx - c.ifvg_lookback_ltf or g.idx + 2 >= i:
                continue
            inverted = b.c > g.hi if s.side > 0 else b.c < g.lo
            if not inverted:
                continue
            g.inverted = True
            if not self._is_disp(i, s.side):
                self._emit("skip", why="IFVG without displacement", ts=str(b.ts))
                continue
            trig_stop = g.lo if s.side > 0 else g.hi
            meta = dict(gap_lo=g.lo, gap_hi=g.hi)
            if c.ifvg_entry == "retest":
                self._place(g.hi if s.side > 0 else g.lo, trig_stop, b, market=False, meta=meta)
            else:
                self._place(b.c + s.side * c.slippage_ticks * c.tick, trig_stop, b, market=True, meta=meta)
            return

    # ---- orders ------------------------------------------------------------
    def _target(self, side: int, entry: float, risk: float, i: int) -> Optional[float]:
        c = self.cfg
        if c.target_mode == "fixed":
            return entry + side * c.fixed_r * risk
        want = 1 if side > 0 else -1
        cands = [l for l in self.levels if l.side == want and (l.price - entry) * side > 0 and l.idx < i]
        if not cands:
            return None
        return max(cands, key=lambda l: l.idx).price      # most recent opposing liquidity

    def _place(self, entry: float, trig_stop: float, b: Bar, market: bool, meta: dict) -> None:
        c, s = self.cfg, self.setup
        self.setup = None                                   # one shot per setup
        buf = c.stop_buffer_ticks * c.tick
        base = s.extreme if c.stop_mode == "swing" else trig_stop
        stop = base - buf if s.side > 0 else base + buf
        risk = (entry - stop) * s.side
        if risk <= 0 or risk > c.max_risk_pts:
            self._emit("skip", why=f"risk {risk:.2f} pts", ts=str(b.ts))
            return
        tgt = self._target(s.side, entry, risk, len(self.ltf) - 1)
        if tgt is None:
            self._emit("skip", why="no opposing liquidity", ts=str(b.ts))
            return
        r = (tgt - entry) * s.side / risk
        if r < c.min_r - 1e-9:
            self._emit("skip", why=f"target only {r:.2f}R", ts=str(b.ts))
            return
        if r > c.max_r:
            r, tgt = c.max_r, entry + s.side * c.max_r * risk
        n = min(int(c.risk_usd // (risk * c.point_value)), c.max_contracts) if c.risk_usd > 0 else c.contracts
        if n <= 0:
            self._emit("skip", why="size=0", ts=str(b.ts))
            return
        meta.update(zone=None if not s.zone else (s.zone.lo, s.zone.hi), level=s.level.price, sweep=s.extreme)
        t_close = b.ts + timedelta(seconds=c.ltf_seconds)
        if market:
            self._open(s.side, entry, stop, tgt, r, risk, n, t_close, meta)
        else:
            self.order = Order(s.side, entry, stop, tgt, r, risk, n,
                               t_close + timedelta(seconds=c.order_expiry_ltf * c.ltf_seconds), meta)
            self._emit("order", side=s.side, limit=entry, stop=stop, target=tgt, r=round(r, 2), ts=str(b.ts))

    def _open(self, side, entry, stop, tgt, r, risk, n, ts, meta):
        self.position = Pos(side, entry, stop, tgt, r, risk, n, ts, meta)
        self.trades_today += 1
        self._emit("entry", side=side, entry=entry, stop=stop, target=tgt, r=round(r, 2),
                   risk_pts=round(risk, 2), contracts=n, ts=str(ts))

    def _manage(self, bar: Bar) -> None:
        c = self.cfg
        slip = c.slippage_ticks * c.tick
        t = bar.ts.timetz().replace(tzinfo=None)

        o = self.order
        if o is not None:
            thru = c.fill_through_ticks * c.tick
            filled = bar.l <= o.limit - thru if o.side > 0 else bar.h >= o.limit + thru
            if filled:
                self.order = None
                px = min(o.limit, bar.o) if o.side > 0 else max(o.limit, bar.o)
                self._open(o.side, px, o.stop, o.target, o.r_target, o.risk, o.n,
                           bar.ts + timedelta(seconds=30), o.meta)
                hit = bar.l <= o.stop if o.side > 0 else bar.h >= o.stop
                if hit:
                    self._exit(o.stop - o.side * slip, bar.ts + timedelta(seconds=45), "stop")
                return
            ran = bar.h >= o.target if o.side > 0 else bar.l <= o.target
            if ran or bar.ts >= o.expires or not any(_in_window(t, w) for w in c.entry_windows):
                self._emit("order_cancelled", why="ran to target" if ran else "expired", ts=str(bar.ts))
                self.order = None

        p = self.position
        if p is None:
            return
        if _t(c.flatten_time) <= t < time(18, 0):
            self._exit(bar.o - p.side * slip, bar.ts, "flatten")
            return
        if p.side > 0:
            hs, ht, gap = bar.l <= p.stop, bar.h >= p.target, bar.o <= p.stop
        else:
            hs, ht, gap = bar.h >= p.stop, bar.l <= p.target, bar.o >= p.stop
        mid = bar.ts + timedelta(seconds=30)
        if hs:
            self._exit((bar.o if gap else p.stop) - p.side * slip, mid, "stop")
        elif ht:
            self._exit(p.target, mid, "target")

    def _exit(self, px: float, ts: datetime, why: str) -> None:
        c, p = self.cfg, self.position
        self.position = None
        pts = (px - p.entry) * p.side
        r = pts / p.risk
        pnl = pts * c.point_value * p.n - 2 * c.commission_per_side * p.n
        self.day_r += r
        self.won_today |= pnl > 0
        z = p.meta.get("zone") or (0.0, 0.0)
        tr = Trade(
            date=str(p.t_in.date()), side="long" if p.side > 0 else "short",
            entry_time=p.t_in.isoformat(), exit_time=ts.isoformat(),
            entry=round(p.entry, 2), exit=round(px, 2), stop=round(p.stop, 2), target=round(p.target, 2),
            r_target=round(p.r_target, 2), risk_pts=round(p.risk, 2), contracts=p.n, reason=why,
            pts=round(pts, 2), r_multiple=round(r, 3), pnl_usd=round(pnl, 2),
            hold_sec=int((ts - p.t_in).total_seconds()),
            or_high=z[1], or_low=z[0],                       # = PD array zone for this engine
            fvg_low=p.meta.get("gap_lo", 0.0), fvg_high=p.meta.get("gap_hi", 0.0),
        )
        self.trades.append(tr)
        self._emit("exit", **tr.to_dict())
