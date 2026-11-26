"""Generate fake NQ 1m bars (random walk with trend/chop days) for smoke tests only."""
import sys
import numpy as np, pandas as pd
rng = np.random.default_rng(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
rows, px = [], 20000.0
for d in pd.bdate_range("2026-01-05", periods=int(sys.argv[1]) if len(sys.argv) > 1 else 120):
    drift = rng.choice([0, 0.6, -0.6], p=[.5, .25, .25])
    for m in pd.date_range(d + pd.Timedelta("09:30:00"), d + pd.Timedelta("15:59:00"), freq="1min"):
        o = px; c = o + drift * (m.hour < 12) + rng.normal(0, 6)
        h = max(o, c) + abs(rng.normal(0, 3)); l = min(o, c) - abs(rng.normal(0, 3))
        rows.append((m, round(o*4)/4, round(h*4)/4, round(l*4)/4, round(c*4)/4, int(rng.integers(200, 2000)))); px = c
pd.DataFrame(rows, columns=["timestamp","open","high","low","close","volume"]).to_csv(sys.stdout, index=False)
