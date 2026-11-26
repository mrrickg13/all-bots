"""Walk-forward lab: choose ≤3 variants on the first 60% of days, test them once on the rest."""
from __future__ import annotations

from .backtest import Runner
from .config import Instrument, Params
from .sessions import Day
from .stats import summarize

GRID = {
    "or_minutes": [5, 15, 30],
    "breakout_tf": [1, 5],
    "fvg_window": [5, 10, 20],
    "disp_atr": [0.5, 1.0, 1.5],
    "entry_mode": ["limit", "market"],
    "entry_timeout": [5, 10],
    "stop_buffer_ticks": [0, 1, 2],
    "target": ["1R", "1.5R", "2R", "his"],
    "small_stop_pct": [0.08, 0.12, 0.16],
    "session": [(630, 660), (660, 690), (720, 750)],   # (last_entry, flat_by)
    "chop_band": [None, (20, 80), (30, 90)],
    "bias": ["off", "prior_close", "sma20"],
}

GATE = {"min_expectancy": 0.10, "min_pf": 1.3, "min_trades": 100, "min_tstat": 2.0}
REDDIT = {"win_rate": 0.535, "profit_factor": 1.81, "avg_r": 0.46, "trades": 131}


def _apply(p: Params, key, val) -> Params:
    if key == "session":
        return p.with_(last_entry=val[0], flat_by=val[1])
    return p.with_(**{key: val})


def oat_variants(base: Params = Params()) -> list[tuple[str, str, Params]]:
    """Default plus each grid parameter moved one at a time: (param, level, Params)."""
    out = [("default", "default", base)]
    for key, levels in GRID.items():
        for v in levels:
            q = _apply(base, key, v)
            if q != base:
                out.append((key, str(v), q))
    return out


def split_days(days: list[Day], train_frac: float = 0.6):
    cut = int(len(days) * train_frac)
    return list(range(cut)), list(range(cut, len(days)))


def _period(days, idx):
    return days[idx[0]].date, days[idx[-1]].date


def run_lab(days: list[Day], inst: Instrument, min_train_trades: int = 100,
            max_selected: int = 3, log=print) -> dict:
    if len(days) < 50:
        raise ValueError(f"Only {len(days)} clean days; need far more for a walk-forward test")
    runner = Runner(days, inst)
    train, held = split_days(days)
    tr_first, tr_last = _period(days, train)
    ho_first, ho_last = _period(days, held)

    def train_stats(p):
        trades, outcomes = runner.run(p, train)
        return {"x1": summarize(trades[1.0], tr_first, tr_last),
                "x2": summarize(trades[2.0], tr_first, tr_last),
                "outcomes": dict(outcomes)}

    # Stage 1: one-at-a-time sweep on train.
    tried = []
    for key, level, p in oat_variants():
        st = train_stats(p)
        tried.append({"stage": "one-at-a-time", "param": key, "level": level,
                      "label": p.label(), "params": p.to_dict(), "train": st})
        log(f"train {p.label():<45} trades={st['x1']['trades']:<5} "
            f"exp={_f(st['x1']['expectancy_r'])}R")

    # Stage 2: combine each parameter's best train level (only if ≥2 parameters move).
    base = Params()
    best = {}
    for key in GRID:
        rows = [t for t in tried if t["param"] in (key, "default")
                and t["train"]["x1"]["trades"] >= min_train_trades]
        if rows:
            top = max(rows, key=lambda t: t["train"]["x1"]["expectancy_r"] or -9)
            if top["param"] == key:
                best[key] = Params.from_dict(top["params"])
    if len(best) >= 2:
        combo = base
        for key, p in best.items():
            if key == "session":
                combo = combo.with_(last_entry=p.last_entry, flat_by=p.flat_by)
            else:
                combo = combo.with_(**{key: getattr(p, key)})
        if all(t["params"] != combo.to_dict() for t in tried):
            st = train_stats(combo)
            tried.append({"stage": "combined best", "param": "+".join(best), "level": "best",
                          "label": combo.label(), "params": combo.to_dict(), "train": st})
            log(f"train {combo.label():<45} trades={st['x1']['trades']:<5} "
                f"exp={_f(st['x1']['expectancy_r'])}R  (combined)")

    eligible = [t for t in tried if t["train"]["x1"]["trades"] >= min_train_trades]
    eligible.sort(key=lambda t: t["train"]["x1"]["expectancy_r"], reverse=True)
    selected = eligible[:max_selected]

    # Held-out: selected variants only, run once.
    results = []
    for t in selected:
        p = Params.from_dict(t["params"])
        trades, outcomes = runner.run(p, held)
        ho = {"x1": summarize(trades[1.0], ho_first, ho_last),
              "x2": summarize(trades[2.0], ho_first, ho_last),
              "outcomes": dict(outcomes)}
        results.append({**t, "heldout": ho, "gate": gate(t["train"], ho),
                        "heldout_trades": [x.to_dict() for x in trades[1.0]]})

    return {
        "symbol": inst.symbol,
        "instrument": {"tick": inst.tick, "point_value": inst.point_value,
                       "slip_ticks": inst.slip_ticks, "slip_fixed": inst.slip_fixed,
                       "slip_bps": inst.slip_bps, "commission": inst.commission},
        "days": len(days),
        "train": {"days": len(train), "first": tr_first, "last": tr_last},
        "heldout": {"days": len(held), "first": ho_first, "last": ho_last},
        "variants_tried": len(tried),
        "min_train_trades": min_train_trades,
        "tried": tried,
        "selected": results,
        "gate_rules": GATE,
        "reddit": REDDIT,
    }


def gate(train: dict, ho: dict) -> dict:
    a, b, tr = ho["x1"], ho["x2"], train["x1"]
    checks = {
        "expectancy >= +0.10R": (a["expectancy_r"] or -9) >= GATE["min_expectancy"],
        "positive at 2x slippage": (b["expectancy_r"] or -9) > 0,
        "profit factor >= 1.3": (a["profit_factor"] or 0) >= GATE["min_pf"],
        "100+ trades": a["trades"] >= GATE["min_trades"],
        "positive in train and held-out": (tr["expectancy_r"] or -9) > 0 and (a["expectancy_r"] or -9) > 0,
        "monthly t-stat >= 2": (a["monthly_tstat"] or -9) >= GATE["min_tstat"],
    }
    return {"checks": checks, "pass": all(checks.values()),
            "note": "Also must hold on NQ (Databento) before Phase 2."}


def cross_check(days: list[Day], inst: Instrument, selected: list[dict], split_date: str) -> list[dict]:
    """Run already-chosen variants on another symbol (e.g. SPY), same date split. No selection."""
    runner = Runner(days, inst)
    train = [i for i, d in enumerate(days) if d.date < split_date]
    held = [i for i, d in enumerate(days) if d.date >= split_date]
    out = []
    for t in selected:
        p = Params.from_dict(t["params"])
        row = {"label": t["label"]}
        for name, idx in (("train", train), ("heldout", held)):
            if not idx:
                row[name] = None
                continue
            trades, _ = runner.run(p, idx)
            first, last = days[idx[0]].date, days[idx[-1]].date
            row[name] = {"x1": summarize(trades[1.0], first, last),
                         "x2": summarize(trades[2.0], first, last)}
        out.append(row)
    return out


def _f(x, nd=3):
    return "n/a" if x is None else f"{x:+.{nd}f}"
