# Replay: keep 1 contract until the trader really exits

Past copies closed as "trader nearly closed", replayed with the new rule (keep 1 contract while they hold at least 20% of their peak). Exit prices are the trader's fills on Hyperliquid; positions they still hold are marked at the current price. Read-only.

| Wallet | Contract | Closed | Old P&L | Kept 1 until | Extra on that contract | New P&L |
|---|---|---|---|---|---|---|
| loco | HYPE PERP long | 10-12 05:06 | +$19.49 | they were down to 17% of peak: same exit | - | +$19.49 |
| 9a99 | ETH PERP short | 10-12 14:54 | -$0.21 | they were down to 8% of peak: same exit | - | -$0.21 |
| loco | SOL PERP long | 10-13 02:01 | +$1.42 | 10-14 13:32 @ 105.557 | +$1.93 | +$3.35 |
| loco | ZCASH PERP long | 10-13 02:57 | -$13.12 | 10-13 04:48 @ 1212.94 | +$11.65 | -$1.47 |
| stuxfred | BTC PERP short | 10-13 21:02 | -$2.80 | they were down to 1% of peak: same exit | - | -$2.80 |
| 0x98e0…d7e0 | AAVE PERP long | 10-15 02:53 | -$95.94 | 10-15 02:55 @ 151.280 | +$3.30 | -$92.64 |
| loco | AVAX PERP long | 10-15 04:57 | -$0.61 | 10-15 13:20 @ 9.49703 | -$1.93 | -$2.54 |
| loco | HYPE PERP long | 10-15 14:59 | -$63.01 | 10-15 16:05 @ 81.4000 | +$5.70 | -$57.31 |
| 9a99 | ZCASH PERP long | 10-16 02:01 | -$34.29 | 10-21 14:20 @ 1303.28 | +$84.28 | +$49.98 |
| loco | HYPE PERP long | 10-16 21:09 | -$12.32 | 10-18 22:14 @ 77.9491 | -$19.91 | -$32.23 |
| 0x63d4…0522 | ETH PERP long | 10-21 15:10 | +$64.62 | they were down to 3% of peak: same exit | - | +$64.62 |
| loco | HYPE PERP long | 10-23 08:16 | -$16.62 | 10-26 06:04 @ 76.8598 | -$15.70 | -$32.32 |
| loco | ZCASH PERP long | 10-24 18:27 | +$19.47 | 10-24 23:38 @ 1209.57 | +$38.76 | +$58.23 |
| loco | ETH PERP long | 10-28 00:13 | -$8.43 | 10-28 09:55 @ 2369.50 | +$2.78 | -$5.65 |
| loco | HYPE PERP long | 10-29 19:17 | -$11.86 | 10-29 21:05 @ 91.9090 | -$22.71 | -$34.57 |
| loco | SOL PERP long | 10-29 21:21 | -$19.63 | 11-04 15:35 @ 96.6648 | -$3.83 | -$23.45 |
| loco | HYPE PERP long | 10-30 01:08 | -$21.06 | 10-30 02:46 @ 91.2170 | +$4.47 | -$16.59 |
| 668c | ENA PERP long | 10-30 05:55 | +$75.30 | they were down to 12% of peak: same exit | - | +$75.30 |
| 9a99 | HYPE PERP long | 10-30 20:16 | +$10.35 | still open, now 84.3725 | -$56.97 | -$46.62 |
| loco | HYPE PERP long | 11-04 04:16 | -$19.70 | 11-04 05:13 @ 84.0261 | +$9.76 | -$9.94 |

**20 copies replayed, 15 would have kept a contract (1 still open today). Net difference: +$41.58.**

The trader may also have added back while you held the 1 contract; the bot would have followed those adds, which this replay leaves out, so real results could differ in either direction.
