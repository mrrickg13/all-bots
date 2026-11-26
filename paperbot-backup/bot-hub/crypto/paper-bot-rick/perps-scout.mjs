#!/usr/bin/env node
// perps-scout.mjs: find Hyperliquid traders worth copying with the Coinbase perps bot.
//  1. Leaderboard funnel: accounts of $500k and up (no upper limit unless --max-av), profitable this month and all-time, actively trading, not market makers.
//  2. The biggest earners left (by this month's P&L) are copy-tested like copy-test.mjs: their Coinbase-listed trades
//     over the window, rebuilt open to close and scored after Coinbase costs. Your watchlist is scored alongside.
//  3. Their month's P&L curve is checked for deep drawdowns and one-off spikes.
//  4. Report: worth watching, maybe, and why the rest don't qualify.
//
//   nohup node perps-scout.mjs > scout-perps.md 2> scout.log &     about 25 minutes; progress in scout.log
//   node perps-scout.mjs --reuse > scout-perps.md                    seconds: re-judge the last run (new thresholds,
//                                                                    current watchlist) without re-downloading fills
// Options (--name value or --name=value):
//   --min-av 500000  --max-av none       account size range (leaderboard account value, USD); e.g. --max-av 10000000 to cap
//   --max-positions 30                   more open positions than this = market maker / hedged book, not copyable
//   --min-roi 5                          minimum return this month, %
//   --candidates 120                     how many to copy-test (or "all", ~40 min)
//   --days 30  --min-trades 8  --max-turnover 300 (month volume ÷ account; above = market maker)  --pace 900 (request weight/min)
//   --max-dd 35  --max-jump 55            curve checks: month drawdown %, one window's share of the month's gain %
// Addresses in dropped.txt (this folder; one per line, # comments) are never scored or suggested.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { fetchProducts } from './perps-sim.mjs';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const A = {}, argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) { const m = argv[i].match(/^--([a-z-]+)(?:=(.*))?$/); if (!m) continue;
  A[m[1]] = m[2] ?? (argv[i + 1] != null && !argv[i + 1].startsWith('--') ? argv[++i] : 'true'); }
const num = (k, d) => A[k] == null ? d : A[k] === 'all' ? Infinity : +A[k];
const O = { minAv: num('min-av', 5e5), maxAv: A['max-av'] == null || A['max-av'] === 'none' ? Infinity : +A['max-av'], maxPos: num('max-positions', 30), minRoi: num('min-roi', 5) / 100, candidates: num('candidates', 120),
            days: num('days', 30), minTrades: num('min-trades', 8), maxTurnover: num('max-turnover', 300), pace: num('pace', 900),
            maxDd: num('max-dd', 35) / 100, maxJump: num('max-jump', 55) / 100, reuse: A.reuse === 'true' };
const LAST = path.join(DIR, 'scout-last.json');
let cfg = {}; try { cfg = JSON.parse(fs.readFileSync(path.join(DIR, 'config.json'), 'utf8')); } catch (e) {}
const FEE = cfg.feePerContract ?? 0.20, SLIP = (cfg.slippageBps ?? 5) / 1e4;
const isAddr = a => /^0x[0-9a-f]{40}$/.test(a);
const watch = new Map((cfg.wallets || []).map(w => [String(w.addr).trim().toLowerCase(), w.label || '']).filter(([a]) => isAddr(a)));
const dropped = new Set();
try { for (const l of fs.readFileSync(path.join(DIR, 'dropped.txt'), 'utf8').split('\n')) { const a = l.replace(/#.*/, '').trim().toLowerCase(); if (isAddr(a)) dropped.add(a); } } catch (e) {}
const say = m => process.stderr.write(m + '\n');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const short = a => a.slice(0, 6) + '…' + a.slice(-4);

// Hyperliquid, paced by request weight (limit 1200/min per IP; the bots use ~15/min)
let budgetAt = Date.now();
const charge = w => { budgetAt = Math.max(Date.now(), budgetAt) + w * 60000 / O.pace; };
async function hl(body, weight = 20) {
  const wait = budgetAt - Date.now(); if (wait > 0) await sleep(wait);
  charge(weight);
  for (let i = 0; ; i++) {
    let r;
    try { r = await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(30000) }); }
    catch (e) { if (i < 3) { await sleep(5000 * (i + 1)); continue; } throw e; }
    if (r.ok) return r.json();
    if ((r.status === 429 || r.status >= 500) && i < 4) { await sleep(15000 * (i + 1)); continue; }
    const why = (await r.text().catch(() => '')).replace(/\s+/g, ' ').slice(0, 160);
    throw new Error(`Hyperliquid HTTP ${r.status}${why ? ': ' + why : ''}`);
  }
}

// ---------- Coinbase contracts (live; else the bot's saved specs; else the Oct 2026 table) ----------
const FALLBACK = { BTC: 0.01, ETH: 0.1, SOL: 5, XRP: 500, NEAR: 500, ZCASH: 1, SUI: 500, ADA: 1000, HYPE: 10, XLM: 5000, ONDO: 1000, ENA: 5000,
  LINK: 50, AAVE: 5, HBAR: 5000, LTC: 5, '1000PEPE': 100000, DOGE: 5000, AVAX: 10, DOT: 100, BCH: 1, BNB: 1, '1000SHIB': 10000, PAXG: 1 };
let specs = {}, cbPrices = {}, specSource = 'Coinbase (live)';
try { ({ specs, prices: cbPrices } = await fetchProducts(cfg.productsUrl || undefined)); if (!Object.keys(specs).length) throw new Error('empty'); }
catch (e) {
  try { specs = JSON.parse(fs.readFileSync(path.join(DIR, 'state.json'), 'utf8')).specs || {}; if (!Object.keys(specs).length) throw new Error('none'); specSource = 'the bot’s saved Coinbase specs'; }
  catch (e2) { specs = Object.fromEntries(Object.entries(FALLBACK).map(([b, cs]) => [b + ' PERP', { contract_size: cs }])); specSource = 'built-in Oct 2026 contract table'; }
}
const cbName = c => { if (!c || c.startsWith('@') || c.includes(':')) return null; let b = c.replace(/^k(?=[A-Z])/, '1000'); b = { ZEC: 'ZCASH' }[b] || b; return specs[b + ' PERP'] ? b + ' PERP' : null; };
const mids = await hl({ type: 'allMids' }, 2);
const costSide = c => { const n = cbName(c); return SLIP + FEE / (specs[n].contract_size * (cbPrices[n] || +mids[c])); };
const cat = c => c.startsWith('@') ? 'spot' : c.includes(':') ? 'stocks' : cbName(c) ? 'cb' : 'other';

// ---------- copy-test helpers ----------
async function fills(addr) {
  const seen = new Set(), out = []; let from = Date.now() - O.days * 864e5, capped = false;
  for (let page = 0; page < 3; page++) {
    const got = await hl({ type: 'userFillsByTime', user: addr, startTime: from, aggregateByTime: true }, 20);
    charge(got.length / 20);
    let n = 0; for (const f of got) { const id = f.tid + '|' + f.time; if (!seen.has(id)) { seen.add(id); out.push(f); n++; } }
    if (got.length < 2000 || !n) break;
    if (page === 2) capped = true;
    from = Math.max(...got.map(f => f.time));
  }
  return { fl: out.sort((a, b) => a.time - b.time), capped };
}
function trades(fl) { // open-to-flat episodes per coin; a flip closes one and opens the other
  const cur = {}, done = [];
  for (const x of fl) {
    if (x.coin.startsWith('@') || x.coin.includes(':')) continue;
    const sp = +x.startPosition, q = (x.side === 'B' ? 1 : -1) * +x.sz, end = sp + q, px = +x.px;
    let e = cur[x.coin];
    if (!e) { if (Math.abs(sp) > 1e-9) continue; e = cur[x.coin] = { coin: x.coin, side: Math.sign(q), fills: [], start: x.time }; }
    if (Math.abs(sp) > 1e-9 && Math.abs(end) > 1e-9 && Math.sign(end) !== Math.sign(sp)) {
      e.fills.push({ t: x.time, q: -sp, px }); e.end = x.time; done.push(e);
      cur[x.coin] = { coin: x.coin, side: Math.sign(end), fills: [{ t: x.time, q: end, px }], start: x.time }; continue;
    }
    e.fills.push({ t: x.time, q, px });
    if (Math.abs(end) < 1e-9) { e.end = x.time; done.push(e); delete cur[x.coin]; }
  }
  return done;
}
function net(e) { // return on deployed notional at their prices, after Coinbase costs
  let pnl = 0, openN = 0, gross = 0, pos = 0;
  for (const f of e.fills) { pnl -= f.q * f.px; if (Math.abs(pos + f.q) > Math.abs(pos)) openN += Math.abs(f.q) * f.px; gross += Math.abs(f.q) * f.px; pos += f.q; }
  return openN ? pnl / openN - gross / openN * costSide(e.coin) : 0;
}
const med = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
const mean = a => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;

// Month P&L curve: worst peak-to-trough drop of their whole account (start value + P&L so far; the perps account
// alone is the wrong base for traders who keep most of their money in spot) and the biggest single step's share of the gain.
async function curve(addr, start) {
  const p = await hl({ type: 'portfolio', user: addr }, 20);
  const w = (p.find(x => x[0] === 'perpMonth') || p.find(x => x[0] === 'month') || [])[1];
  if (!w || !w.pnlHistory || w.pnlHistory.length < 3) return null;
  const pnl = w.pnlHistory.map(x => +x[1]), av = (w.accountValueHistory || []).map(x => +x[1]);
  const base = Math.max(start || 0, ...av, 1);
  let peak = base, dd = 0, jump = 0;
  for (let i = 0; i < pnl.length; i++) {
    const eq = base + pnl[i] - pnl[0];
    if (eq > peak) peak = eq;
    dd = Math.max(dd, (peak - eq) / peak);
    if (i) jump = Math.max(jump, pnl[i] - pnl[i - 1]);
  }
  const gain = pnl.at(-1) - pnl[0];
  return { dd, jumpShare: gain > 0 ? jump / gain : null };
}

let funnel, scored = [], failed = [], runAt = Date.now();
if (O.reuse) {
  const last = JSON.parse(fs.readFileSync(LAST, 'utf8'));
  ({ funnel, scored, failed, runAt } = last); O.days = last.days;
  for (const s of scored) { s.watched = watch.has(s.addr); s.label = watch.get(s.addr) || ''; }
  say(`Re-judging ${scored.length} wallets scored ${new Date(runAt).toISOString().slice(0, 16).replace('T', ' ')} UTC`);
} else {
// ---------- 1. leaderboard funnel, 2. copy test (skipped with --reuse) ----------
say('Leaderboard (about 40 MB)…');
const lb = await (await fetch('https://stats-data.hyperliquid.xyz/Mainnet/leaderboard', { signal: AbortSignal.timeout(300000) })).json();
const rows = (lb.leaderboardRows || []).map(x => ({ addr: String(x.ethAddress).toLowerCase(), av: +x.accountValue, name: x.displayName || '',
  ...Object.fromEntries((x.windowPerformances || []).map(([k, v]) => [k, { pnl: +v.pnl, roi: +v.roi, vlm: +v.vlm }])) })).filter(r => r.month && r.allTime && r.week);
const byAddr = new Map(rows.map(r => [r.addr, r]));
funnel = [['On the leaderboard', rows.length]];
let pool = rows;
const step = (label, f) => { pool = pool.filter(f); funnel.push([label, pool.length]); };
step(isFinite(O.maxAv) ? `Account $${(O.minAv / 1e3).toFixed(0)}k–$${(O.maxAv / 1e6).toFixed(1).replace(/\.0$/, '')}M` : `Account $${(O.minAv / 1e3).toFixed(0)}k and up`, r => r.av >= O.minAv && r.av <= O.maxAv);
step('Profitable this month and all-time', r => r.month.pnl > 0 && r.allTime.pnl > 0);
step(`Up at least ${(O.minRoi * 100).toFixed(0)}% this month`, r => r.month.roi >= O.minRoi);
step('Made money before this month too', r => r.allTime.pnl >= r.month.pnl);
step('Actively trading (month volume ≥ account)', r => r.month.vlm >= r.av);
step(`Not a market maker (volume ≤ ${O.maxTurnover}× account)`, r => r.month.vlm <= O.maxTurnover * r.av);
step('Week not down more than 15%', r => r.week.pnl > -0.15 * r.av);
if (dropped.size) step('Not in dropped.txt', r => !dropped.has(r.addr));
const picked = [...pool].sort((a, b) => b.month.pnl - a.month.pnl).slice(0, O.candidates);
funnel.push([isFinite(O.candidates) ? `Copy-tested: the top ${picked.length} by this month’s P&L` : `Copy-tested: all ${picked.length}`, picked.length]);
const toScore = [...picked.map(r => r.addr)];
for (const a of watch.keys()) if (!toScore.includes(a)) toScore.push(a);


const t0 = Date.now();
for (let i = 0; i < toScore.length; i++) {
  const addr = toScore[i];
  if (i && i % 10 === 0) { const per = (Date.now() - t0) / i; say(`${i}/${toScore.length} scored, about ${Math.ceil(per * (toScore.length - i) / 6e4)} min left`); }
  try {
    const { fl, capped } = await fills(addr), chs = await hl({ type: 'clearinghouseState', user: addr }, 2);
    const pav = +(chs.marginSummary || {}).accountValue || 0, notional = (chs.assetPositions || []).reduce((s, a) => s + Math.abs(+a.position.positionValue), 0);
    const R = { cb: 0, other: 0, stocks: 0, spot: 0 };
    for (const f of fl) R[cat(f.coin)] += (+f.closedPnl || 0) - (+f.fee || 0);
    const eps = trades(fl).filter(e => cbName(e.coin)).map(e => ({ e, net: net(e), hold: (e.end - e.start) / 36e5 }));
    const n = eps.map(x => x.net), lo = eps.filter(x => x.e.side > 0).map(x => x.net), sh = eps.filter(x => x.e.side < 0).map(x => x.net);
    const pos = n.filter(x => x > 0).sort((a, b) => b - a), sumPos = pos.reduce((a, b) => a + b, 0);
    const realized = R.cb + R.other + R.stocks, days = fl.length ? Math.max(1, (Date.now() - fl[0].time) / 864e5) : O.days;
    scored.push({ addr, lb: byAddr.get(addr), watched: watch.has(addr), label: watch.get(addr) || '', pav, exposure: pav > 0 ? notional / pav : null,
      n: n.length, perWeek: n.length / days * 7, mean: mean(n), median: med(n), wins: n.filter(x => x > 0).length, sum: n.reduce((a, b) => a + b, 0),
      lo, sh, npos: (chs.assetPositions || []).length, hold: med(eps.map(x => x.hold)), cbShare: realized > 0 ? R.cb / realized : null, R, capped,
      top2: pos.length >= 3 ? (pos[0] + pos[1]) / sumPos : null });
  } catch (e) { failed.push({ addr, why: e.message }); say(`${short(addr)} skipped: ${e.message}`); }
}
fs.writeFileSync(LAST, JSON.stringify({ runAt, days: O.days, funnel, scored, failed }));
}

// ---------- 3. verdicts ----------
const pc = x => x == null || !isFinite(x) ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(1) + '%';
function judge(s) {
  if (s.npos != null && s.npos > O.maxPos) return { v: 'no', key: 'market maker / hedged book (too many open positions)', why: `${s.npos} open positions at once: a hedged book, not copyable trades` };
  if (s.n < 4) return { v: 'no', key: 'fewer than 4 Coinbase-listed trades', why: s.n ? `only ${s.n} Coinbase-listed trades` : 'no Coinbase-listed trades' };
  if (s.median <= 0) return { v: 'no', key: 'median copy loses after costs', why: 'median copy loses after costs' };
  if (s.sum <= 0) return { v: 'no', key: 'copies lost money overall', why: 'copies lost money overall' };
  if (s.hold < 1) return { v: 'no', key: 'trades too short to copy', why: 'trades too short to copy (median hold under 1h)' };
  const q = [], info = [];
  if (s.n < O.minTrades) q.push(`few trades (${s.n})`);
  if (s.mean < 0.005) q.push('small edge per trade');
  if (s.top2 != null && s.top2 >= 2 / 3) (s.n >= O.minTrades ? q : info).push('depends on 1–2 big wins'); // with few trades it's implied
  if (s.curve && s.curve.dd > O.maxDd) q.push(`month drawdown ${(s.curve.dd * 100).toFixed(0)}%`);
  if (s.curve && s.curve.jumpShare != null && s.curve.jumpShare > O.maxJump) q.push(`one jump = ${(s.curve.jumpShare * 100).toFixed(0)}% of month`);
  if (s.cbShare != null && s.cbShare < 0.5) info.push('most of their profit is on coins Coinbase doesn’t list');
  if (s.sh.length >= 3 && mean(s.sh) < 0 && mean(s.lo) > 0) info.push('shorts lose');
  if (s.lo.length >= 3 && mean(s.lo) < 0 && mean(s.sh) > 0) info.push('longs lose');
  if (s.exposure > 6) info.push(`runs ${s.exposure.toFixed(0)}× exposure (copies get cut to fit)`);
  if (s.pav < 1000) info.push('perps account under $1k: the bot can’t size copies of this wallet');
  else if (s.lb && s.pav < 0.25 * s.lb.av) info.push(`perps account is ${(s.pav / s.lb.av * 100).toFixed(0)}% of their money, so copies tend to max out at the wallet's share`);
  if (s.capped) info.push('very active: only its first 6,000 fills in the window were read');
  return { v: q.length === 0 ? 'watch' : q.length <= 2 ? 'maybe' : 'no', key: 'three or more warning signs', why: q.length > 2 ? q.join('; ') : '', flags: [...q, ...info] };
}
for (const s of scored) Object.assign(s, judge(s));
say('Checking P&L curves of the shortlist…');
const short_ = scored.filter(s => s.v !== 'no' || s.watched); let ci = 0;
say(`${short_.length} wallets to check`);
for (const s of short_) {
  if (++ci % 10 === 0) say(`curves ${ci}/${short_.length}`);
  try { s.curve = await curve(s.addr, s.lb ? s.lb.av - s.lb.month.pnl : 0); } catch (e) { s.curve = null; }
  if (s.v !== 'no' || s.watched) Object.assign(s, judge(s));
}

// ---------- 4. report ----------
const plainV = v => v === 'watch' ? '★ worth watching' : v === 'maybe' ? 'maybe' : 'doesn’t qualify';
const k$ = x => x == null || !isFinite(x) ? '-' : (x < 0 ? '-' : '') + '$' + (Math.abs(x) >= 1e6 ? (Math.abs(x) / 1e6).toFixed(1) + 'M' : (Math.abs(x) / 1e3).toFixed(0) + 'k');
const L = [];
L.push(`# Perps scout: Hyperliquid traders worth copying on Coinbase perps`, '',
  `Run ${new Date(runAt).toISOString().slice(0, 16).replace('T', ' ')} UTC over the last ${O.days} days${O.reuse ? ' (re-judged from that run)' : ''}. Each trader's Coinbase-listed trades are rebuilt from their fills (open to close) and scored as copies: return on position value after $${FEE.toFixed(2)} per contract per side and ${(SLIP * 1e4).toFixed(0)} bps slippage. Contracts from ${specSource}.`, '',
  '**Funnel:** ' + funnel.map(([l, n]) => `${l} **${n.toLocaleString()}**`).join(' → ') + (watch.size ? ` (plus your ${watch.size} watchlist wallets)` : '') + '.', '');
const head = ['| Wallet | Account (all / perps) | This month | Coinbase trades (/wk) | Per copy: mean / median | Winners | Sum of copies | Longs / shorts | Hold | Notes |', '|---|---|---|---|---|---|---|---|---|---|'];
const row = s => `| ${s.watched ? `**${s.label || 'watching'}** ` : ''}\`${s.addr}\`${s.lb && s.lb.name ? ` (${s.lb.name})` : ''} | ${k$(s.lb && s.lb.av)} / ${k$(s.pav)} | ${s.lb ? `${pc(s.lb.month.roi)} (${k$(s.lb.month.pnl)})` : '-'} | ${s.n} (${s.perWeek.toFixed(1)}) | ${pc(s.mean)} / ${pc(s.median)} | ${s.wins}/${s.n} | ${pc(s.sum)} | ${pc(mean(s.lo))} (${s.lo.length}) / ${pc(mean(s.sh))} (${s.sh.length}) | ${s.hold != null ? s.hold.toFixed(0) + 'h' : '-'} | ${[s.v === 'no' && s.why ? (s.key === 'three or more warning signs' ? 'too many warning signs: ' : 'not copyable: ') + s.why : '', ...(s.flags || []).filter(f => !(s.v === 'no' && s.why && s.why.includes(f)))].filter(Boolean).join('; ') || '-'} |`;
const bySum = (a, b) => b.sum - a.sum;
const W = scored.filter(s => s.v === 'watch' && !s.watched).sort(bySum), M = scored.filter(s => s.v === 'maybe' && !s.watched).sort(bySum);
L.push(`## ★ Worth watching (${W.length})`, `At least ${O.minTrades} Coinbase-listed trades, median and total copy return positive, at least 0.5% per copy on average, holds over an hour, not reliant on one or two trades, and a month where the account never fell more than ${(O.maxDd * 100).toFixed(0)}% from a peak and no single stretch made more than ${(O.maxJump * 100).toFixed(0)}% of the gain.`, '');
L.push(...(W.length ? [...head, ...W.map(row)] : ['None this time.']), '');
L.push(`## Maybe (${M.length})`, 'Copies made money, but one or two things to check first (see Notes).', '');
L.push(...(M.length ? [...head, ...M.map(row)] : ['None.']), '');
const Y = scored.filter(s => s.watched);
if (Y.length) L.push('## Your watchlist, scored the same way', 'Verdict: ' + Y.map(s => `${s.label || short(s.addr)} = ${plainV(s.v)}`).join(', '), '', ...head, ...Y.map(row), '');
const N = scored.filter(s => s.v === 'no' && !s.watched);
const reasons = {}; for (const s of N) reasons[s.key] = (reasons[s.key] || 0) + 1;
L.push(`## Didn't qualify (${N.length})`, Object.entries(reasons).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}: ${v}`).join(' · ') || '-', '',
  'Biggest earners this month that didn’t qualify:', '', ...head,
  ...N.filter(s => s.lb).sort((a, b) => b.lb.month.pnl - a.lb.month.pnl).slice(0, 10).map(row), '');
if (failed.length) L.push('## Couldn’t score', ...failed.map(f => `- \`${f.addr}\`: ${f.why}`), '');
L.push('## Next steps',
  '- Vet a pick before adding it: `node copy-test.mjs 0x…=name > vet.md` (adds the copied-late and joined-halfway checks).',
  '- Add one: in `config.json` → `wallets`, add `{"addr": "0x…", "label": "name"}`; it reloads within a minute. Its current positions count as joins, so they only use the join budget.',
  '- Never see one again: add its address to `dropped.txt` in this folder.',
  '- Read the numbers with care: one month is a small sample, a rising market flatters longs, and "Sum of copies" adds per-trade returns, so it\'s a way to rank traders, not a P&L forecast.');
console.log(L.join('\n'));
