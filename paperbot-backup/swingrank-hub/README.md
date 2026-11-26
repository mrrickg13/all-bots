# swingrank-hub

| Folder | What | systemd units |
|---|---|---|
| `swingrank/` | Stock ranker + dashboard (Stocks and Crypto tabs) | `swingrank-web`, `swingrank-nightly.timer` |
| `swingrank-crypto/` | Coinbase perp coin ranker, writes `out/rank.json` | `swingrank-crypto.timer` |

Secrets (`.env`) and runtime data (`data/`, `out/`, `*.db`) are git-ignored.
