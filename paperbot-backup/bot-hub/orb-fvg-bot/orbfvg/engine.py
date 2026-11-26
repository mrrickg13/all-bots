"""15-minute ORB + 1-minute FVG engine.

Feed it closed 1-minute bars (timestamp = bar OPEN time, America/New_York) one
at a time via `on_bar`. The same code path runs backtests, replays and live
paper trading, so what you backtest is what the bot trades.

Setup (per the playbook):
  1. Opening range = first `or_minutes` of NY RTH (default 09:30-09:45).
  2. Breakout = a candle (breakout_tf_min) CLOSES outside the range. Wicks don't count.
  3. Trigger = a 1m displacement candle leaves a fair value gap in the breakout
     direction within `fvg_window_bars` of the breakout.
  4. Stop = beyond the FVG's FIRST candle. Never widened.
  5. Target = fixed 1R, or 2R when the stop is under `extended_if_risk_under` pts.

Fill model is deliberately conservative: if a bar touches both stop and target
the stop is assumed hit first; stops/market fills pay slippage; targets fill at
the limit price with no improvement.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, date
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .config import Config

NY = ZoneInfo("America/New_York")
RTH_END = (16, 0)


@dataclass
class Bar:
    ts: datetime          # bar open, tz-aware NY
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0

    @property
    def body(self) -> float:
        return abs(self.c - self.o)


@dataclass
class Position:
    side: int             # +1 long, -1 short
    entry: float
    stop: float
    target: float
    r_target: float
    risk_pts: float
    contracts: int
    entry_time: datetime
    meta: dict = field(default_factory=dict)


@dataclass
class PendingOrder:
    side: int
    limit: float
    stop: float
    target: float
    r_target: float
    risk_pts: float
    contracts: int
    expires_idx: int
    meta: dict = field(default_factory=dict)


@dataclass
class Trade:
    date: str
    side: str
    entry_time: str
    exit_time: str
    entry: float
    exit: float
    stop: float
    target: float
    r_target: float
    risk_pts: float
    contracts: int
    reason: str
    pts: float
    r_multiple: float
    pnl_usd: float
    hold_sec: int
    or_high: float
    or_low: float
    fvg_low: float
    fvg_high: float

    def to_dict(self) -> dict:
        return asdict(self)


class Engine:
    def __init__(self, cfg: Config, on_event: Optional[Callable[[str, dict], None]] = None):
        self.cfg = cfg
        self.on_event = on_event or (lambda kind, data: None)
        self.trades: list[Trade] = []
        self.position: Optional[Position] = None
        self.pending: Optional[PendingOrder] = None
        self.prior_close: Optional[float] = None
        self._last_rth_close: Optional[float] = None
        self.day: Optional[date] = None
        self._reset_day(None)

    # ------------------------------------------------------------------ day state
    def _reset_day(self, d: Optional[date]) -> None:
        self.day = d
        self.bars: list[Bar] = []          # RTH 1m bars for the day
        self.or_high = -math.inf
        self.or_low = math.inf
        self.or_done = False
        self.bo_dir = 0                    # active breakout direction
        self.bo_idx = -1
        self.armed = True                  # needs a close back inside OR to re-arm
        self.trades_today = 0
        self.won_today = False
        self.day_r = 0.0
        self._vwap_pv = 0.0
        self._vwap_v = 0.0
        self._used_fvgs: set[int] = set()

    # ------------------------------------------------------------------ helpers
    def _emit(self, kind: str, **data) -> None:
        self.on_event(kind, data)

    def _in_rth(self, ts: datetime) -> bool:
        t = ts.timetz().replace(tzinfo=None)
        return self.cfg.t_or_start <= t < datetime(2000, 1, 1, *RTH_END).time()

    def _or_end(self, d: date) -> datetime:
        return datetime.combine(d, self.cfg.t_or_start, NY) + timedelta(minutes=self.cfg.or_minutes)

    def _vwap(self) -> Optional[float]:
        return self._vwap_pv / self._vwap_v if self._vwap_v > 0 else None

    def _bias_ok(self, side: int, price: float) -> bool:
        mode = self.cfg.htf_bias
        if mode == "off":
            return True
        ref = self.prior_close if mode == "prior_close" else self._vwap()
        if ref is None:
            return True
        return price > ref if side > 0 else price < ref

    def _can_trade(self, ts: datetime) -> bool:
        c = self.cfg
        if ts.timetz().replace(tzinfo=None) >= c.t_entry_cutoff:
            return False
        if self.trades_today >= c.max_trades_per_day:
            return False
        if c.stop_after_win and self.won_today:
            return False
        if self.day_r <= -abs(c.max_daily_loss_r):
            return False
        return self.position is None and self.pending is None

    def _size(self, risk_pts: float) -> int:
        c = self.cfg
        if c.risk_usd > 0:
            n = int(c.risk_usd // (risk_pts * c.point_value))
            return min(n, c.max_contracts)
        return c.contracts

    def status_dict(self) -> dict:
        p = self.position
        return {
            "or_high": self.or_high if self.or_done else None,
            "or_low": self.or_low if self.or_done else None,
            "breakout": self.bo_dir,
            "position": None if p is None else {"side": p.side, "entry": p.entry, "stop": p.stop,
                                                 "target": p.target, "contracts": p.contracts},
            "trades_today": self.trades_today, "day_r": round(self.day_r, 2),
        }

    # ------------------------------------------------------------------ main entry
    def on_bar(self, bar: Bar) -> None:
        ts = bar.ts.astimezone(NY)
        bar.ts = ts
        if self.day != ts.date():
            if self.position is not None and self.bars:  # safety: never carry overnight
                self._exit(self.bars[-1].c, self.bars[-1].ts + timedelta(minutes=1), "eod")
            if self._last_rth_close is not None:
                self.prior_close = self._last_rth_close
            self.pending = None
            self._reset_day(ts.date())

        if not self._in_rth(ts):
            return

        self.bars.append(bar)
        idx = len(self.bars) - 1
        self._vwap_pv += (bar.h + bar.l + bar.c) / 3 * max(bar.v, 1)
        self._vwap_v += max(bar.v, 1)
        self._last_rth_close = bar.c

        # 1) manage open position / pending order against this bar
        self._manage(bar, idx)

        # 2) build opening range
        if ts < self._or_end(ts.date()):
            self.or_high = max(self.or_high, bar.h)
            self.or_low = min(self.or_low, bar.l)
            return
        if not self.or_done:
            self.or_done = True
            self._emit("or_set", date=str(ts.date()), high=self.or_high, low=self.or_low,
                       width=round(self.or_high - self.or_low, 2))

        # 3) breakout + FVG logic
        self._update_breakout(bar, idx)
        if self.bo_dir != 0 and self._can_trade(ts):
            self._look_for_fvg(idx)

    # ------------------------------------------------------------------ breakout
    def _update_breakout(self, bar: Bar, idx: int) -> None:
        c = self.cfg
        inside = self.or_low <= bar.c <= self.or_high
        if inside:
            if self.bo_dir != 0 and c.reset_on_reentry and self.position is None:
                self._emit("breakout_failed", side=self.bo_dir, ts=str(bar.ts))
                self.bo_dir = 0
            self.armed = True

        # breakout window expired without a trigger -> disarm until price re-enters
        if self.bo_dir != 0 and idx - self.bo_idx > c.fvg_window_bars:
            self._emit("breakout_expired", side=self.bo_dir, ts=str(bar.ts))
            self.bo_dir = 0
            self.armed = False

        if self.bo_dir != 0 or not self.armed:
            return

        # evaluate only on completed breakout-TF candles (aligned to OR end)
        tf = max(1, c.breakout_tf_min)
        mins_since_or = int((bar.ts - self._or_end(bar.ts.date())).total_seconds() // 60)
        if (mins_since_or + 1) % tf != 0:
            return
        chunk = self.bars[-tf:]
        close = chunk[-1].c
        if close > self.or_high + c.breakout_buffer_pts:
            self.bo_dir, self.bo_idx = 1, idx
        elif close < self.or_low - c.breakout_buffer_pts:
            self.bo_dir, self.bo_idx = -1, idx
        if self.bo_dir:
            self.armed = False
            self._emit("breakout", side=self.bo_dir, ts=str(bar.ts), close=close)

    # ------------------------------------------------------------------ FVG trigger
    def _look_for_fvg(self, idx: int) -> None:
        c = self.cfg
        if idx < 2:
            return
        i1 = idx - 2
        if i1 in self._used_fvgs or i1 < self.bo_idx - 2:
            return
        b1, b2, b3 = self.bars[i1], self.bars[i1 + 1], self.bars[idx]
        side = self.bo_dir

        if side > 0:
            gap_lo, gap_hi = b1.h, b3.l
            directional = b2.c > b2.o and b3.c > self.or_high
        else:
            gap_lo, gap_hi = b3.h, b1.l
            directional = b2.c < b2.o and b3.c < self.or_low
        if gap_hi - gap_lo < c.min_gap_pts or not directional:
            return

        hist = self.bars[max(0, i1 - c.displacement_lookback):i1] or [b1]
        avg_body = sum(b.body for b in hist) / len(hist)
        if b2.body < c.displacement_mult * max(avg_body, c.tick):
            return
        if not self._bias_ok(side, b3.c):
            self._emit("skip", why="htf_bias", ts=str(b3.ts))
            self._used_fvgs.add(i1)
            return

        self._used_fvgs.add(i1)
        buf = c.stop_buffer_ticks * c.tick
        stop = b1.l - buf if side > 0 else b1.h + buf
        meta = dict(fvg_low=gap_lo, fvg_high=gap_hi, fvg_ts=str(b2.ts))

        if c.entry_mode == "retrace":
            limit = gap_hi if side > 0 else gap_lo
            risk = abs(limit - stop)
        else:
            limit = b3.c + side * c.slippage_ticks * c.tick
            risk = abs(limit - stop)

        if risk <= 0 or risk > c.max_risk_pts:
            self._emit("skip", why=f"risk {risk:.2f} pts", ts=str(b3.ts))
            return
        r_t = c.extended_r if risk < c.extended_if_risk_under else c.base_r
        target = limit + side * r_t * risk
        n = self._size(risk)
        if n <= 0:
            self._emit("skip", why="size=0 at risk_usd", ts=str(b3.ts))
            return

        if c.entry_mode == "retrace":
            self.pending = PendingOrder(side, limit, stop, target, r_t, risk, n,
                                        idx + c.retrace_expiry_bars, meta)
            self._emit("order", side=side, limit=limit, stop=stop, target=target, ts=str(b3.ts))
        else:
            self._open(side, limit, stop, target, r_t, risk, n, b3.ts + timedelta(minutes=1), meta)

    # ------------------------------------------------------------------ fills
    def _open(self, side, entry, stop, target, r_t, risk, n, ts, meta) -> None:
        self.position = Position(side, entry, stop, target, r_t, risk, n, ts, meta)
        self.trades_today += 1
        self._emit("entry", side=side, entry=entry, stop=stop, target=target,
                   r=r_t, risk_pts=round(risk, 2), contracts=n, ts=str(ts))

    def _manage(self, bar: Bar, idx: int) -> None:
        c = self.cfg
        t = bar.ts.timetz().replace(tzinfo=None)

        if self.pending is not None:
            p = self.pending
            thru = c.fill_through_ticks * c.tick
            touched = bar.l <= p.limit - thru if p.side > 0 else bar.h >= p.limit + thru
            if touched:
                self.pending = None
                fill = min(p.limit, bar.o) if p.side > 0 else max(p.limit, bar.o)
                self._open(p.side, fill, p.stop, p.target, p.r_target, p.risk_pts,
                           p.contracts, bar.ts + timedelta(seconds=30), p.meta)
                # same-bar stop check only (conservative: no same-bar target)
                pos = self.position
                hit_stop = bar.l <= pos.stop if pos.side > 0 else bar.h >= pos.stop
                if hit_stop:
                    self._exit(pos.stop - pos.side * c.slippage_ticks * c.tick,
                               bar.ts + timedelta(seconds=45), "stop")
                return
            if idx >= p.expires_idx or t >= c.t_entry_cutoff:
                self._emit("order_expired", ts=str(bar.ts))
                self.pending = None

        pos = self.position
        if pos is None:
            return
        slip = c.slippage_ticks * c.tick

        if t >= c.t_flatten:
            self._exit(bar.o - pos.side * slip, bar.ts, "flatten")
            return
        if c.max_hold_min and bar.ts >= pos.entry_time + timedelta(minutes=c.max_hold_min):
            self._exit(bar.o - pos.side * slip, bar.ts, "time")
            return

        if pos.side > 0:
            hit_stop, hit_tgt = bar.l <= pos.stop, bar.h >= pos.target
            gap_stop = bar.o <= pos.stop
        else:
            hit_stop, hit_tgt = bar.h >= pos.stop, bar.l <= pos.target
            gap_stop = bar.o >= pos.stop
        mid = bar.ts + timedelta(seconds=30)
        if hit_stop:
            px = bar.o if gap_stop else pos.stop
            self._exit(px - pos.side * slip, mid, "stop")
        elif hit_tgt:
            self._exit(pos.target, mid, "target")

    def _exit(self, px: float, ts: datetime, reason: str) -> None:
        c = self.cfg
        pos = self.position
        self.position = None
        pts = (px - pos.entry) * pos.side
        r = pts / pos.risk_pts if pos.risk_pts else 0.0
        pnl = pts * c.point_value * pos.contracts - 2 * c.commission_per_side * pos.contracts
        self.day_r += r
        if pnl > 0:
            self.won_today = True
        tr = Trade(
            date=str(pos.entry_time.date()), side="long" if pos.side > 0 else "short",
            entry_time=pos.entry_time.isoformat(), exit_time=ts.isoformat(),
            entry=round(pos.entry, 2), exit=round(px, 2), stop=round(pos.stop, 2),
            target=round(pos.target, 2), r_target=pos.r_target, risk_pts=round(pos.risk_pts, 2),
            contracts=pos.contracts, reason=reason, pts=round(pts, 2), r_multiple=round(r, 3),
            pnl_usd=round(pnl, 2), hold_sec=int((ts - pos.entry_time).total_seconds()),
            or_high=self.or_high, or_low=self.or_low,
            fvg_low=pos.meta.get("fvg_low", 0.0), fvg_high=pos.meta.get("fvg_high", 0.0),
        )
        self.trades.append(tr)
        self._emit("exit", **tr.to_dict())
