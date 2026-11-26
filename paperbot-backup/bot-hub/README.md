# bot-hub

Paper-trading bots on the Pi (`paperbot`) plus one dashboard for all of them.

| Folder | What | systemd unit |
|---|---|---|
| `hub/` | Bot Hub page, one tab per bot | `bot-hub` |
| `crypto/paper-bot/` | Spot copy bot (Wallet Watch) | `paper-bot` |
| `crypto/paper-bot-perps/` | Perps copy bot | `paper-bot-perps` |
| `crypto/paper-bot-perps-500/` | $500 perps test (keep stopped) | `paper-bot-perps-500` |
| `crypto/paper-bot-rick/` | RICKS Perps (decision layer) | `paper-bot-rick` |
| `stocks/stock-copy/` | Form 4 insider bot | `stock-copy` |
| `stocks/stock-copy-etoro/` | eToro copy bot | `stock-copy-etoro` |

Secrets (`.env`) and runtime data (`data/`, `*.db`, `state.json`) live in these folders on the Pi
but are git-ignored.
