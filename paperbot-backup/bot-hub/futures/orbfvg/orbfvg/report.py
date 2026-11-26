"""Render the lab results as Markdown (short enough to paste into chat)."""
from __future__ import annotations

from .config import Params


def f(x, nd=2, signed=True, pct=False):
    if x is None:
        return "n/a"
    if x == float("inf"):
        return "inf"
    if pct:
        return f"{x * 100:.1f}%"
    return f"{x:+.{nd}f}" if signed else f"{x:.{nd}f}"


def stat_row(name, s):
    return (f"| {name} | {s['trades']} | {f(s['win_rate'], pct=True)} | {f(s['avg_gross_r'])} | "
            f"{f(s['avg_cost_r'], signed=False)} | **{f(s['expectancy_r'])}** | "
            f"{f(s['profit_factor'], signed=False)} | {f(s['max_dd_r'], 1, False)} | "
            f"{s['longest_losing_streak']} | {f(s['monthly_tstat'])} | {f(s['trades_per_month'], 1, False)} |")


HDR = ("| period | trades | win | gross R | cost R | net exp R | PF | max DD R | lose streak | "
       "t (monthly) | trades/mo |\n|---|---|---|---|---|---|---|---|---|---|---|")


def render(res: dict, session_report=None, cross=None, cross_symbol=None) -> str:
    L = []
    sym = res["symbol"]
    L.append(f"# ORB + FVG lab: {sym}")
    L.append("")
    L.append(f"Clean days: {res['days']} · train {res['train']['first']} → {res['train']['last']} "
             f"({res['train']['days']} days) · held-out {res['heldout']['first']} → "
             f"{res['heldout']['last']} ({res['heldout']['days']} days)")
    if session_report:
        dropped = ", ".join(f"{k}: {v}" for k, v in session_report.dropped.items()) or "none"
        L.append(f"Dropped days: {dropped}")
    inst = res["instrument"]
    L.append(f"Costs per side: {inst['slip_ticks']} ticks + ${inst['slip_fixed']} + "
             f"{inst['slip_bps']} bp slippage, ${inst['commission']} commission "
             f"(also run at 2× slippage)")
    L.append(f"Variants tried on train: **{res['variants_tried']}** · selected for held-out: "
             f"{len(res['selected'])} (need ≥{res['min_train_trades']} train trades)")
    L.append("")

    # Verdict
    L.append("## Verdict")
    if not res["selected"]:
        L.append("**FAIL** — no variant had enough train trades to select.")
    for r in res["selected"]:
        g = r["gate"]
        word = "PASS (QQQ part)" if g["pass"] else "FAIL"
        bad = [k for k, ok in g["checks"].items() if not ok]
        L.append(f"- **{word}** — `{r['label']}`" + (f" · failed: {', '.join(bad)}" if bad else ""))
    L.append("")
    L.append("Gate (held-out): expectancy ≥ +0.10R and > 0 at 2× slippage, PF ≥ 1.3, 100+ trades, "
             "positive in train and held-out, monthly t-stat ≥ 2, and holds on NQ.")
    L.append("")

    # Selected detail
    for r in res["selected"]:
        L.append(f"## `{r['label']}`")
        L.append("")
        L.append(HDR)
        L.append(stat_row("train", r["train"]["x1"]))
        L.append(stat_row("train 2× slip", r["train"]["x2"]))
        L.append(stat_row("held-out", r["heldout"]["x1"]))
        L.append(stat_row("held-out 2× slip", r["heldout"]["x2"]))
        L.append(f"| Reddit (self-reported, no costs) | {res['reddit']['trades']} | 53.5% | | | "
                 f"+0.46 | 1.81 | | | | |")
        L.append("")
        ho = r["heldout"]["x1"]
        L.append("Held-out exits: " + ", ".join(f"{k} {v}" for k, v in sorted(ho["exit_reasons"].items())))
        L.append("Held-out days: " + ", ".join(f"{k} {v}" for k, v in sorted(r["heldout"]["outcomes"].items())))
        m = ho["monthly_r"]
        pos = sum(1 for v in m.values() if v > 0)
        L.append(f"Held-out months positive: {pos}/{len(m)}")
        L.append("")

    # Cross-check
    if cross:
        L.append(f"## Cross-check on {cross_symbol} (same variants, same date split, no re-selection)")
        L.append("")
        L.append(HDR)
        for c in cross:
            for name in ("train", "heldout"):
                if c[name]:
                    L.append(stat_row(f"{c['label'][:40]} · {name}", c[name]["x1"]))
        L.append("")

    # Everything tried
    L.append("## Every variant tried (train only)")
    L.append("")
    L.append("| # | stage | change from default | trades | win | net exp R | 2× slip exp R | PF |")
    L.append("|---|---|---|---|---|---|---|---|")
    for i, t in enumerate(res["tried"], 1):
        a, b = t["train"]["x1"], t["train"]["x2"]
        L.append(f"| {i} | {t['stage']} | {t['label']} | {a['trades']} | {f(a['win_rate'], pct=True)} | "
                 f"{f(a['expectancy_r'])} | {f(b['expectancy_r'])} | {f(a['profit_factor'], signed=False)} |")
    L.append("")
    L.append("Defaults: " + ", ".join(f"{k}={v}" for k, v in Params().to_dict().items()))
    L.append("")
    L.append("Notes: one trade a day max, first breakout only; a limit fills only on a trade-through; "
             "target not credited on the limit's fill bar; stop wins same-bar ties; market entries fill "
             "at the next bar's open; QQQ stops/targets use % of price so they map to NQ.")
    return "\n".join(L)
