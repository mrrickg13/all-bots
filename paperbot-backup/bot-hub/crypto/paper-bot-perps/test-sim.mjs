// test-sim.mjs: the same scenarios as test_sim.py; every number must match the Python to the cent.
// Run: node test-sim.mjs   (prints the results, exits non-zero on any mismatch)
import { PerpAccount } from './perps-sim.mjs';
const specs = {
  'BTC PERP': { contract_size: 0.01, intraday_long: 0.100079, intraday_short: 0.0999811, overnight_long: 0.21025, overnight_short: 0.256625, funding_rate: 0.00001 },
  '1000PEPE PERP': { contract_size: 10000, intraday_long: 0.249985, intraday_short: 0.2497131, overnight_long: 0.540625, overnight_short: 1.143375, funding_rate: 0 },
};
const t = (h, m = 0) => Date.UTC(2026, 9, 7, h + 4, m);   // Wed Oct 7, ET (EDT = UTC-4)
const r = x => +x.toFixed(2); // rounds like Python round(x, 2)
let bad = 0;
const check = (label, got, want) => { const ok = JSON.stringify(got) === JSON.stringify(want); if (!ok) bad++;
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}: ${JSON.stringify(got)}${ok ? '' : '  expected ' + JSON.stringify(want)}`); };

// 1) $500 account, 1 BTC contract at $100k
const a = new PerpAccount(500, specs);
a.open('BTC PERP', 'long', 1, 100000, t(10));
check('intraday margin, equity', [r(a.requiredMargin(t(10))), r(a.equity())], [100.08, 499.3]);
a.onPrice({ 'BTC PERP': 90000 }, t(11));
check('after -10% intraday', [r(a.equity()), Object.keys(a.positions)], [399.29, ['BTC PERP']]);
check('overnight need', r(a.requiredMargin(t(17))), 189.22);

// 2) $150 account: fine at 15:59, liquidated at 16:01 with no price move
const b = new PerpAccount(150, specs);
b.open('BTC PERP', 'long', 1, 100000, t(10));
b.onPrice({ 'BTC PERP': 98000 }, t(15, 59));
check('15:59 equity, need, open', [r(b.equity()), r(b.requiredMargin(t(15, 59))), Object.keys(b.positions)], [129.25, 98.08, ['BTC PERP']]);
b.onPrice({ 'BTC PERP': 98000 }, t(16, 1));
check('16:01', b.log.at(-1).slice(1), ['LIQUIDATED (overnight margin)', 'BTC PERP', 'long', 1, 97951, -21.19]);

// 3) refused: not enough margin
const c = new PerpAccount(80, specs);
check('open with $80', [c.open('BTC PERP', 'long', 1, 100000, t(10)), c.log.at(-1).slice(1)], [false, ['REJECTED', 'BTC PERP', 'long', 1, 100.13]]);

// 4) PEPE short overnight needs >100% margin
const d = new PerpAccount(1000, specs);
check('PEPE short overnight', [!!d.open('1000PEPE PERP', 'short', 1, 0.01, t(20)), r(1 * 10000 * 0.01 * 1.143375)], [true, 114.34]);

// 5) funding accrues hourly, settles at 00/12 UTC
const e = new PerpAccount(5000, specs);
e.open('BTC PERP', 'long', 1, 100000, t(6));
e.onPrice({ 'BTC PERP': 100000 }, t(9));
check('funding', [e.log.filter(x => x[1] === 'FUNDING').map(x => [new Date(x[0]).toISOString(), x[2]]), Math.round(e.balance * 1e4) / 1e4],
      [[['2026-10-07T12:00:00.000Z', -0.02]], 4999.78]);

// 6) additions: partial reduce, save/load round trip
const f = new PerpAccount(1000, specs);
f.open('BTC PERP', 'long', 3, 100000, t(10));
const red = f.reduce('BTC PERP', 2, 101000, t(11), 'TRIM');
check('reduce 2 of 3', [red.contracts, f.positions['BTC PERP'].contracts, r(red.net)], [2, 1, r(2 * 0.01 * (101000 * 0.9995 - 100050) - 0.4)]);
const g = new PerpAccount(0, specs, JSON.parse(JSON.stringify(f)));
check('save/load', [r(g.equity()), g.positions['BTC PERP'].contracts], [r(f.equity()), 1]);

console.log(bad ? `\n${bad} FAILED` : '\nall match test_sim.py');
process.exit(bad ? 1 : 0);
