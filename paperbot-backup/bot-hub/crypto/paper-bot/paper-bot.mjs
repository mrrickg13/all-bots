#!/usr/bin/env node
// paper-bot.mjs v2: hands-off paper copy trader.
// Mirrors each watched Hyperliquid trader's LONG exposure as simulated spot positions on Coinbase or Robinhood:
// joins positions they hold, follows their adds and trims, sells when they close. Fills at real
// Coinbase bid/ask with fees. Places NO real orders and needs NO API keys.
// Perps mode ("exchange": "coinbase-perps"): paper leveraged longs AND shorts on BTC/ETH/SOL/XRP, priced from
// Hyperliquid, with low perp fees, hourly funding and simulated liquidation. Run it as a separate instance.
// Usage: node paper-bot.mjs [path/to/config.json]     Dashboard: http://localhost:<port> (default 8002)
import { makeHoldClock, confirmHoursOf } from './hold-confirm.mjs';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import crypto from 'node:crypto';
import { makeExchange, exSym } from './exchange.mjs';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const CFG_PATH = path.resolve(process.argv[2] || path.join(DIR, 'config.json'));
const STATE_PATH = path.join(DIR, 'state.json');
const LOG_PATH = path.join(DIR, 'trades.csv');
const HL = 'https://api.hyperliquid.xyz/info';
const DEFAULTS = { bankroll: 500, maxPerTrade: 75, minPerTrade: 10, maxOpen: 5, feePct: 0.6, intervalSec: 30,
                   skipProtected: true, protected: [], wallets: [], port: 8002,
                   ntfyTopic: '', ntfyServer: 'https://ntfy.sh', notifySkips: false,
                   rebalanceUsd: 15, skipAvgDown: true, joinExisting: true, maxChasePct: 3,
                   exchange: 'coinbase', rhSpreadPct: 0.95, maxPerCoin: 2, sizeScale: 1,
                   maxDipPct: 3, maxJoinPct: 40, maxPerTraderPct: 20,
                   // perps mode only
                   perpCoins: ['BTC', 'ETH', 'SOL', 'XRP'], perpLeverage: 'mirror', perpMaxLeverage: 5,
                   perpFeePct: 0.02, perpMinFee: 0.15, perpSlipBps: 5, perpMaintPct: 5,
                   perpMaintPcts: {}, perpMaxExposure: 3, perpChaseRefLev: 5 };

let MIDS = {}; // latest Hyperliquid prices, refreshed every loop
// ---------- config & state ----------
function loadCfg() {
  const c = JSON.parse(fs.readFileSync(CFG_PATH, 'utf8'));
  return { ...DEFAULTS, ...c,
    protected: (c.protected || []).map(x => String(typeof x === 'string' ? x : x.coin).toUpperCase()),
    wallets: (c.wallets || []).map(w => ({ addr: String(w.addr).toLowerCase(), label: w.label || '' })) };
}
let cfg;
try { cfg = loadCfg(); } catch (e) { console.error(`Can't read ${CFG_PATH}: ${e.message}`); process.exit(1); }
// Coinbase US perps (-CDE) run on their own engine and bot: hand over and never return
if (String(cfg.exchange || '').toLowerCase() === 'coinbase-cde') { await import('./paper-perps.mjs'); await new Promise(() => {}); }

let st = fs.existsSync(STATE_PATH) ? JSON.parse(fs.readFileSync(STATE_PATH, 'utf8')) : null;
if (!st) st = { startedAt: Date.now(), bankroll: cfg.bankroll, cash: cfg.bankroll, open: [], closed: [], skips: {}, cbCoins: [], cbAt: 0, lastLoop: 0, errors: [] };
st.seen ||= {}; st.existing ||= {}; st.skipSeen ||= {}; st.ignored ||= {}; st.skips ||= {}; st.errors ||= []; st.eqHist ||= [];
const HOLD = makeHoldClock(hl, st, m => log(m));
delete st.cursor; // v1 leftover
// positions and records created by v1 lack fields v2 uses; fill them in (also repairs any NaN already saved)
for (const p of st.open) {
  if (!Number.isFinite(p.realized)) p.realized = 0;
  if (!Number.isFinite(p.invested)) p.invested = p.cost;
  p.adds ||= 0; p.trims ||= 0;
}
for (const p of st.closed) {
  if (!Number.isFinite(p.invested)) p.invested = p.cost;
  if (!Number.isFinite(p.pnl)) p.pnl = (p.proceeds ?? 0) - p.invested;
  if (!Number.isFinite(p.ret)) p.ret = p.invested ? p.pnl / p.invested : 0;
}
function save() { fs.writeFileSync(STATE_PATH + '.tmp', JSON.stringify(st)); fs.renameSync(STATE_PATH + '.tmp', STATE_PATH); }

// ---------- helpers ----------
const sleep = ms => new Promise(r => setTimeout(r, ms));
const iso = (t = Date.now()) => new Date(t).toISOString();
const sgn = x => Math.abs(x) < 1e-12 ? 0 : Math.sign(x);
const short = a => a.slice(0, 6) + '…' + a.slice(-4);
const nameOf = addr => (cfg.wallets.find(w => w.addr === addr) || {}).label || short(addr);
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
// dollars still allowed for one trader, and for joined (pre-existing) positions overall; Infinity when the rule is off
const traderRoom = addr => cfg.maxPerTraderPct > 0 ? cfg.maxPerTraderPct / 100 * cfg.bankroll - st.open.filter(p => p.addr === addr).reduce((s, p) => s + p.cost, 0) : Infinity;
const joinRoom = () => cfg.maxJoinPct != null && cfg.maxJoinPct < 100 ? cfg.maxJoinPct / 100 * cfg.bankroll - st.open.filter(p => p.joined).reduce((s, p) => s + p.cost, 0) : Infinity;
const PERPS = () => ex.key === 'coinbase-perps';
// spot: fee on dollars traded; perps: fee on notional, with the exchange's per-order minimum
const fee = usd => PERPS() ? Math.max(usd * ex.feePct / 100, cfg.perpMinFee ?? 0.15) : usd * ex.feePct / 100;
const $ = (n, sign) => (n < 0 ? '-' : sign && n > 0 ? '+' : '') + '$' + Math.abs(n).toFixed(2);
function log(...a) { console.log(iso(), ...a); }
function noteErr(msg) { log('ERROR', msg); st.errors.unshift(iso() + ' ' + msg); st.errors.length = Math.min(st.errors.length, 20); }
function csv(row) {
  if (!fs.existsSync(LOG_PATH)) fs.writeFileSync(LOG_PATH, 'time,action,wallet,label,coin,qty,price,usd,fee,pnl,cash,note\n');
  fs.appendFileSync(LOG_PATH, row.map(v => { v = String(v ?? ''); return /[,"\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }).join(',') + '\n');
}

async function hl(body) {
  const r = await fetch(HL, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (r.status === 429) { const e = new Error('Hyperliquid rate limit (429)'); e.rateLimited = true; throw e; }
  if (!r.ok) throw new Error('Hyperliquid HTTP ' + r.status);
  return r.json();
}
const isPerpsCfg = c => String(c.exchange || '').toLowerCase() === 'coinbase-perps';
function perpExchange(c) { // paper perps venue: Hyperliquid mid +/- slippage stands in for Coinbase perp prices
  const slip = (c.perpSlipBps ?? 5) / 1e4, f = c.perpFeePct ?? 0.02;
  return { key: 'coinbase-perps', name: 'Coinbase perps', feePct: f,
    costNote: `paper perps: ${f}% of notional per side (min $${c.perpMinFee ?? 0.15}), ${(slip * 1e4).toFixed(0)} bps slippage, hourly funding, liquidation at ${c.perpMaintPct ?? 5}% maintenance${Object.keys(c.perpMaintPcts || {}).length ? ' (per-coin overrides set)' : ''}`,
    // accepts plain symbols or exchange names: "BTC", "BTC-PERP", "1000BONK-PERP" all match Hyperliquid's BTC / kBONK
    listing: async () => (c.perpCoins || ['BTC', 'ETH', 'SOL', 'XRP']).map(s => String(s).toUpperCase().trim().replace(/[ -]PERP$/, '').replace(/^1000(?=[A-Z])/, '')).map(s => ({ ZCASH: 'ZEC' })[s] || s),
    quote: async (coin, M) => { const m = +M[coin]; if (!m) throw new Error('no Hyperliquid price for ' + coin); return { bid: m * (1 - slip), ask: m * (1 + slip) }; } };
}
const mkEx = async c => isPerpsCfg(c) ? perpExchange(c) : makeExchange(c, DIR, m => log(m));
let ex = await mkEx(cfg);
async function ensureExchange() {
  if (ex.key !== String(cfg.exchange || 'coinbase').toLowerCase()) { ex = await mkEx(cfg); st.cbAt = 0; }
  if (st.exKey !== ex.key) { st.exKey = ex.key; st.cbAt = 0; }
  if (cfg.skipPerpCoins && Date.now() - (st.perpSetAt || 0) > 864e5) { // coins with a Coinbase perp: left to the perps bot
    try { const { fetchProducts } = await import('./perps-sim.mjs'); const { specs } = await fetchProducts();
      const b = Object.keys(specs).map(n => n.replace(/ PERP$/, '').replace(/^1000(?=[A-Z])/, '').replace(/^ZCASH$/, 'ZEC'));
      if (!b.length) throw new Error('no contracts'); st.perpSet = b; st.perpSetAt = Date.now(); }
    catch (e) { st.perpSetAt = Date.now() - 864e5 + 36e5; noteErr('Coinbase perps list unavailable (needs perps-sim.mjs in this folder), retry in 1h: ' + e.message); }
  }
  if (st.cbCoins.length && Date.now() - st.cbAt < 864e5) return;
  st.cbCoins = await ex.listing();
  st.cbAt = Date.now();
  log(`${ex.name} list: ${st.cbCoins.length} coins (${ex.costNote})`);
}
const quote = coin => ex.quote(coin, MIDS);

// ---------- phone alerts (ntfy) ----------
async function notify(title, body, tags = '') {
  if (!cfg.ntfyTopic) return;
  try {
    const r = await fetch(`${cfg.ntfyServer.replace(/\/$/, '')}/${encodeURIComponent(cfg.ntfyTopic)}`, {
      method: 'POST', body, headers: { 'Title': title.replace(/[^\x20-\x7E]/g, ''), 'Tags': tags } });
    if (!r.ok) throw new Error('HTTP ' + r.status);
  } catch (e) { noteErr('Phone alert failed: ' + e.message); }
}
// what a position returns to cash if closed at `mark` after the exit fee. Spot: coins × price. Perps: margin + P&L + funding.
function posValue(p, mark) {
  mark = mark || p.mark || p.entry;
  if (!p.side) return p.qty * mark * (1 - ex.feePct / 100);
  return Math.max(0, p.margin + p.side * p.qty * (mark - p.entry) + (p.funding || 0) - fee(p.qty * mark));
}
// remove q units at price px; spot sells coins, perps closes part of the contract and releases margin
function takeOut(p, q, px) {
  const frac = Math.min(1, q / p.qty), costOut = p.cost * frac;
  if (!p.side) { const gross = q * px, f = fee(gross); return { proceeds: gross - f, costOut, fee: f }; }
  const f = fee(q * px), marginOut = p.margin * frac, fundOut = (p.funding || 0) * frac;
  p.margin -= marginOut; p.funding = (p.funding || 0) - fundOut;
  return { proceeds: Math.max(0, marginOut + p.side * q * (px - p.entry) + fundOut - f), costOut, fee: f };
}
// per-coin caps (perpLevCaps: {"BTC": 10, "DOGE": 4, ...}) mirror the venue's own limits; perpMaxLeverage caps everything
const perpLev = (t, coin) => { const capCoin = (cfg.perpLevCaps || {})[exSym(coin || '')];
  const max = Math.min(+cfg.perpMaxLeverage || 5, capCoin != null ? +capCoin : 10, 10);
  const want = cfg.perpLeverage == null || cfg.perpLeverage === 'mirror' ? (t.lev || 1) : +cfg.perpLeverage;
  return Math.round(clamp(want || 1, 1, max) * 10) / 10; };
const openValue = () => st.open.reduce((s, p) => s + posValue(p), 0);
// maintenance margin % for a coin: perpMaintPcts {"BTC": 2.5} overrides the global perpMaintPct
const maintPct = coin => { const v = (cfg.perpMaintPcts || {})[exSym(coin || '')]; return v != null ? +v : (cfg.perpMaintPct ?? 5); };
// account-wide exposure: total perp notional may not exceed perpMaxExposure × account equity (0 or unset = off)
const perpNotional = () => st.open.filter(p => p.side).reduce((s, p) => s + p.qty * (p.mark || p.entry), 0);
const exposureRoom = () => !PERPS() || !(+cfg.perpMaxExposure > 0) ? Infinity : +cfg.perpMaxExposure * (st.cash + openValue()) - perpNotional();
// chase band shrinks with leverage above perpChaseRefLev: 3% at 5x or less, 1.5% at 10x
const chaseLimit = lev => { const ref = +cfg.perpChaseRefLev || 5; return PERPS() && lev > ref ? cfg.maxChasePct * ref / lev : cfg.maxChasePct; };
const pnlLine = () => { const eq = st.cash + openValue(), d = eq - st.bankroll; return `Paper account: $${eq.toFixed(2)} (${$(d, true)} total)`; };

// ---------- copy rules ----------
const isPerp = c => !!c && !c.startsWith('@') && !c.startsWith('#') && !c.includes(':');
const cbSym = exSym;
// Hyperliquid prices k-coins (kPEPE, kBONK, kSHIB…) per 1,000 tokens; divide by this to compare with exchange prices
// Only applies when the exchange quotes per token (Coinbase); estimated quotes taken from Hyperliquid stay per 1,000.
const hlUnit = (coin, p) => /^k[A-Z0-9]+$/.test(String(coin || '')) && (!p || !p.entry || !p.theirEntry || p.theirEntry / p.entry > 100) ? 1000 : 1;
function copyCheck(coin, dir) {
  if (!isPerp(coin)) return 'Not a crypto perp';
  if (dir < 0 && !PERPS()) return 'Short (spot can’t short)';
  if (!st.cbCoins.includes(cbSym(coin))) return `Not on ${ex.name}`;
  if (cfg.skipPerpCoins && (st.perpSet || []).includes(cbSym(coin))) return 'Left to the perps bot';
  if (cfg.protected.includes(cbSym(coin)) && cfg.skipProtected) return 'Do not touch';
  return null;
}
function countSkip(w, coin, why, detail) {
  st.skips[why] = (st.skips[why] || 0) + 1;
  csv([iso(), 'SKIP', w.addr, nameOf(w.addr), coin, '', MIDS[coin] || '', '', '', '', st.cash.toFixed(2), `${why}${detail && detail !== why ? ': ' + detail : ''}`]);
  log('skip', nameOf(w.addr), coin, '-', detail || why);
  if (cfg.notifySkips) notify(`Skipped ${cbSym(coin)}`, `${nameOf(w.addr)} holds ${coin}. Not copied: ${detail || why}.`, 'fast_forward');
}
function skipOnce(w, coin, why, detail) { // each reason is reported once per position, even if reasons alternate
  const k = w.addr + '|' + coin;
  const seen = String(st.skipSeen[k] || '').split('\n').filter(Boolean);
  if (seen.includes(why)) return;
  st.skipSeen[k] = [...seen, why].join('\n');
  countSkip(w, coin, why, detail);
}

// ---------- trading ----------
async function enter(w, coin, t, av, joining, confirmed = false) {
  const why = copyCheck(coin, sgn(t.szi));
  if (why) return skipOnce(w, coin, why);
  if (st.open.length >= cfg.maxOpen) return skipOnce(w, coin, 'Max open positions');
  if (cfg.maxPerCoin && st.open.filter(p => p.sym === cbSym(coin)).length >= cfg.maxPerCoin) return skipOnce(w, coin, 'Coin limit reached', `already ${cfg.maxPerCoin} ${cbSym(coin)} positions`);
  if (st.cash < cfg.minPerTrade) return skipOnce(w, coin, 'Not enough cash');
  const hlMark = t.value / Math.abs(t.szi);
  const side = sgn(t.szi), [fav, unfav] = side > 0 ? ['above', 'below'] : ['below', 'above'];
  const up = t.entry > 0 ? (hlMark / t.entry - 1) * side : 0; // + = price moved in their favor
  const lev = PERPS() ? perpLev(t, coin) : 1, chase = cfg.maxChasePct != null ? chaseLimit(lev) : null;
  if (!confirmed && chase != null && up * 100 > chase)
    return skipOnce(w, coin, 'Price already ran past their entry', `price already ${(up * 100).toFixed(1)}% ${fav} their entry (limit ${+chase.toFixed(2)}%${chase < cfg.maxChasePct ? ` at ${lev}×` : ''})`);
  if (!confirmed && cfg.maxDipPct != null && up * 100 < -cfg.maxDipPct)
    return skipOnce(w, coin, 'Price already below their entry', `price already ${(-up * 100).toFixed(1)}% ${unfav} their entry (their trade is losing)`);
  const tRoom = traderRoom(w.addr), jRoom = joining ? joinRoom() : Infinity;
  if (tRoom < cfg.minPerTrade) return skipOnce(w, coin, 'Trader limit reached', `already $${(cfg.maxPerTraderPct / 100 * cfg.bankroll - tRoom).toFixed(0)} copying this trader (max ${cfg.maxPerTraderPct}% of bankroll)`);
  if (jRoom < cfg.minPerTrade) return skipOnce(w, coin, 'Join budget used', `joined positions already use ${cfg.maxJoinPct}% of bankroll; cash kept for new entries`);
  const xRoom = exposureRoom() / lev; // margin that still fits under the exposure cap
  if (xRoom < cfg.minPerTrade) return skipOnce(w, coin, 'Exposure limit reached', `open notional already near ${cfg.perpMaxExposure}× account equity`);
  // share of the trader's CAPITAL in this position (margin, not leveraged notional); spot copies can't use leverage
  const committed = t.margin > 0 ? t.margin : t.value / (t.lev || 1);
  // whole-account sizing: their position value ÷ their whole account (a spot copy is unlevered, so this is their real bet)
  const pct = av > 0 ? Math.min(((w.sizeBy ?? cfg.sizeBy ?? 'total') === 'perps' ? committed : t.value) / av, 1) : null;
  const usd = Math.min(clamp(pct != null ? pct * cfg.bankroll * (cfg.sizeScale || 1) : cfg.maxPerTrade * (cfg.sizeScale || 1), cfg.minPerTrade, cfg.maxPerTrade), st.cash, tRoom, jRoom, xRoom);
  const sym = cbSym(coin);
  let tk; try { tk = await quote(coin); } catch (e) { return skipOnce(w, coin, `No ${ex.name} price`); }
  let qty, px, f, perp = null;
  if (PERPS()) { // usd = cash committed: margin plus the opening fee; notional = margin × leverage
    px = side > 0 ? tk.ask : tk.bid; f = fee(usd * lev);
    if (usd - f < cfg.minPerTrade / 2) return skipOnce(w, coin, 'Position too small for fees');
    qty = (usd - f) * lev / px; perp = { side, lev, margin: usd - f, funding: 0, fundAt: Date.now() };
  } else { px = tk.ask; f = fee(usd); qty = (usd - f) / px; }
  st.cash -= usd;
  st.open.push({ addr: w.addr, coin, sym, qty, cost: usd, invested: usd, realized: 0, entry: px, mark: perp && side < 0 ? tk.ask : tk.bid,
                 theirEntry: t.entry, firstPx: px, k: qty / Math.abs(t.szi), openTime: Date.now(), joined: !!joining, adds: 0, trims: 0, ...(perp || {}) });
  const what = perp ? `${side > 0 ? 'LONG' : 'SHORT'} ${perp.lev}×` : 'BUY';
  delete st.skipSeen[w.addr + '|' + coin];
  const note = (joining ? `joined existing position (their entry ${t.entry})` : `new position (their entry ${t.entry})`) + (perp ? `, ${perp.lev}× ${side > 0 ? 'long' : 'short'}, notional $${(qty * px).toFixed(2)}` : '');
  csv([iso(), perp && side < 0 ? 'SHORT' : 'BUY', w.addr, nameOf(w.addr), sym, qty.toPrecision(8), px, usd.toFixed(2), f.toFixed(2), '', st.cash.toFixed(2), note]);
  log(`${what} ${sym} $${usd.toFixed(2)} @ ${px} copying ${nameOf(w.addr)} (${note})`);
  notify(`Paper ${what} ${sym} $${usd.toFixed(2)}`,
    `Copying ${nameOf(w.addr)} (${joining ? 'joined their existing position' : 'new position'})\n${perp ? 'Opened' : 'Bought'} at ${px}, their entry ${t.entry}, ${pct != null ? Math.round(pct * 100) + '% of their capital' : 'size unknown'}\n${st.open.length}/${cfg.maxOpen} positions open, $${st.cash.toFixed(2)} cash`, 'green_circle');
}

async function rebalance(w, p, t) {
  const their = Math.abs(t.szi);
  if (p.k == null) p.k = p.qty / their;                 // positions from v1
  const tk = await quote(p.coin);
  const s = p.side || 1, openPx = s > 0 ? tk.ask : tk.bid, closePx = s > 0 ? tk.bid : tk.ask;
  p.mark = closePx;
  const diff = their * p.k - p.qty;                     // + means they added, - means they trimmed
  if (diff > 0) {
    const want = diff * openPx / (p.side ? p.lev : 1);   // cash needed (perps: margin)
    if (want < cfg.rebalanceUsd) return;
    const posRoom = cfg.maxPerTrade - p.cost, tRoom = traderRoom(w.addr), xRoom = p.side ? exposureRoom() / p.lev : Infinity;
    const room = Math.min(posRoom, tRoom, xRoom);
    let why = null;
    if (cfg.skipAvgDown && t.upnl < 0) why = 'Add skipped (averaging down)';
    else if (posRoom < cfg.minPerTrade) why = 'Add skipped (position at max size)';
    else if (tRoom < cfg.minPerTrade) why = 'Add skipped (trader limit)';
    else if (xRoom < cfg.minPerTrade) why = 'Add skipped (exposure limit)';
    else if (st.cash < cfg.minPerTrade) why = 'Add skipped (not enough cash)';
    if (why) { p.k = p.qty / their; return countSkip(w, p.coin, why); } // stay proportional from here on
    const usd = Math.min(want, room, st.cash);
    let q, f;
    if (p.side) { f = fee(usd * p.lev); q = (usd - f) * p.lev / openPx; p.margin += usd - f; }
    else { f = fee(usd); q = (usd - f) / openPx; }
    p.entry = (p.entry * p.qty + openPx * q) / (p.qty + q);
    p.qty += q; p.cost += usd; p.invested += usd; p.adds++; st.cash -= usd;
    p.k = p.qty / their;
    csv([iso(), 'ADD', w.addr, nameOf(w.addr), p.sym, q.toPrecision(8), openPx, usd.toFixed(2), f.toFixed(2), '', st.cash.toFixed(2), 'trader added']);
    log(`ADD  ${p.sym} $${usd.toFixed(2)} @ ${openPx} following ${nameOf(w.addr)}`);
    notify(`Paper ADD ${p.sym} +$${usd.toFixed(2)}`, `${nameOf(w.addr)} added to ${p.coin}\nAdded at ${openPx}, now $${p.cost.toFixed(2)} in\n$${st.cash.toFixed(2)} cash`, 'heavy_plus_sign');
  } else if (diff < 0) {
    const sellQty = Math.min(-diff, p.qty);
    const cashOut = p.side ? p.cost * sellQty / p.qty : sellQty * closePx;
    if (cashOut < cfg.rebalanceUsd) return;
    if (sellQty >= p.qty * 0.97) { // don't re-buy their leftover sliver as a fresh position; cleared once they fully close
      st.ignored[w.addr + '|' + p.coin] = true;
      return closeAll(p, 'trader nearly closed', closePx, t.value / their);
    }
    const r = takeOut(p, sellQty, closePx), proceeds = r.proceeds, costOut = r.costOut, pnl = proceeds - costOut;
    p.qty -= sellQty; p.cost -= costOut; p.realized += pnl; p.trims++; st.cash += proceeds;
    p.k = p.qty / their;
    csv([iso(), 'TRIM', w.addr, nameOf(w.addr), p.sym, sellQty.toPrecision(8), closePx, proceeds.toFixed(2), r.fee.toFixed(2), pnl.toFixed(2), st.cash.toFixed(2), 'trader trimmed']);
    log(`TRIM ${p.sym} took out $${proceeds.toFixed(2)} (${$(pnl, true)}) following ${nameOf(w.addr)}`);
    notify(`Paper TRIM ${p.sym} ${$(pnl, true)}`, `${nameOf(w.addr)} trimmed ${p.coin}\nTook out $${proceeds.toFixed(2)} at ${closePx}, $${p.cost.toFixed(2)} still in\n${pnlLine()}`, 'scissors');
  }
}

async function closeAll(p, note, bid, theirExit, liquidated = false) {
  if (bid == null) {
    try { const tk = await quote(p.coin); bid = (p.side || 1) > 0 ? tk.bid : tk.ask; }
    catch (e) { p.pendingClose = { note, theirExit }; noteErr(`Close of ${p.sym} waiting on a price: ${e.message}`); return; }
  }
  // a liquidation is simulated conservatively: the whole remaining margin is lost
  const r = liquidated ? { proceeds: 0, fee: 0 } : takeOut(p, p.qty, bid);
  if (liquidated) st.ignored[p.addr + '|' + p.coin] = true; // don't re-enter the same losing position
  const proceeds = r.proceeds, last = proceeds - p.cost, total = p.realized + last;
  st.cash += proceeds;
  st.open.splice(st.open.indexOf(p), 1);
  const rec = { ...p, exit: bid, closeTime: Date.now(), proceeds, pnl: total, ret: total / p.invested,
                theirRet: theirExit && p.theirEntry ? (theirExit / p.theirEntry - 1) * (p.side || 1) : null, note };
  delete rec.pendingClose;
  st.closed.push(rec);
  csv([iso(), liquidated ? 'LIQUIDATED' : 'SELL', p.addr, nameOf(p.addr), p.sym, p.qty.toPrecision(8), bid, proceeds.toFixed(2), r.fee.toFixed(2), total.toFixed(2), st.cash.toFixed(2), note]);
  log(`${liquidated ? 'LIQUIDATED' : 'SELL'} ${p.sym} ${$(total, true)} (${(rec.ret * 100).toFixed(2)}%) ${note}`);
  notify(`Paper ${liquidated ? 'LIQUIDATED' : 'SELL'} ${p.sym} ${$(total, true)}`,
    `${nameOf(p.addr)}: ${note}\nYou ${(rec.ret * 100).toFixed(2)}% after fees${rec.theirRet != null ? `, they about ${(rec.theirRet * 100).toFixed(2)}%` : ''}\n${pnlLine()}`,
    liquidated ? 'rotating_light' : total >= 0 ? 'chart_with_upwards_trend' : 'chart_with_downwards_trend');
}

function recordEquity() { // account P&L sample: every 5 min, or sooner when it moves $1+
  const pnl = +(st.cash + openValue() - st.bankroll).toFixed(2), last = st.eqHist[st.eqHist.length - 1];
  if (!last || Date.now() - last[0] >= 300000 || Math.abs(pnl - last[1]) >= 1) st.eqHist.push([Date.now(), pnl]);
  if (st.eqHist.length > 20000) st.eqHist.splice(0, st.eqHist.length - 20000);
}

async function manualTrim(p) {
  let tk; try { tk = await quote(p.coin); } catch (e) { noteErr(`Manual sell of ${p.sym} waiting on a price: ${e.message}`); return false; }
  const px = (p.side || 1) > 0 ? tk.bid : tk.ask, sellQty = p.qty / 2;
  const r = takeOut(p, sellQty, px), proceeds = r.proceeds, costOut = r.costOut, pnl = proceeds - costOut;
  p.qty -= sellQty; p.cost -= costOut; p.realized += pnl; p.trims++; p.k = (p.k || 0) / 2; p.mark = px; st.cash += proceeds;
  csv([iso(), 'TRIM', p.addr, nameOf(p.addr), p.sym, sellQty.toPrecision(8), px, proceeds.toFixed(2), r.fee.toFixed(2), pnl.toFixed(2), st.cash.toFixed(2), 'manual sell half']);
  log(`TRIM ${p.sym} sold half manually for $${proceeds.toFixed(2)} (${$(pnl, true)})`);
  notify(`Paper TRIM ${p.sym} ${$(pnl, true)} (manual)`, `You sold half of ${p.sym}\nTook out $${proceeds.toFixed(2)} at ${px}, $${p.cost.toFixed(2)} still in\n${pnlLine()}`, 'scissors');
  return true;
}
async function runManual() {
  for (const p of [...st.open]) {
    if (p.manual === 'half') { if (await manualTrim(p)) delete p.manual; }
    else if (p.manual === 'all') {
      delete p.manual;
      st.ignored[p.addr + '|' + p.coin] = true; // don't rebuy while the trader still holds it
      await closeAll(p, 'manual sell', null, +MIDS[p.coin] || null);
    }
  }
}

// Size copies against the trader's whole Hyperliquid account (perps + spot), refreshed hourly: a share of the perps
// account alone overstates traders who keep most of their money in spot. "sizeBy": "perps" (global or per wallet) = old way.
async function sizeBasis(w, perpsAv) {
  if ((w.sizeBy ?? cfg.sizeBy ?? 'total') === 'perps') return perpsAv;
  st.totalAv ||= {};
  const c = st.totalAv[w.addr];
  if (!c || Date.now() - c.at > 36e5) {
    try { const p = await hl({ type: 'portfolio', user: w.addr });
      const h = ((p || []).find(x => x[0] === 'day') || (p || []).find(x => x[0] === 'allTime') || [])[1];
      const v = +((h && h.accountValueHistory || []).at(-1) || [])[1];
      if (!(v > 0)) throw new Error('no account value');
      st.totalAv[w.addr] = { v, at: Date.now() };
    } catch (e) { if (!c) return perpsAv; c.at = Date.now() - 36e5 + 6e5; }
  }
  return Math.max(perpsAv, st.totalAv[w.addr].v);
}
async function syncWallet(w, mids) {
  const chs = await hl({ type: 'clearinghouseState', user: w.addr });
  const av = await sizeBasis(w, +(chs && chs.marginSummary && chs.marginSummary.accountValue) || 0);
  const theirs = new Map();
  for (const a of (chs.assetPositions || [])) {
    const q = a.position;
    theirs.set(q.coin, { szi: +q.szi, entry: +q.entryPx, value: Math.abs(+q.positionValue), upnl: +q.unrealizedPnl,
                         margin: +q.marginUsed || 0, lev: +((q.leverage || {}).value) || 1 });
  }
  const first = !st.seen[w.addr];
  if (first) log(`Watching ${nameOf(w.addr)}: ${theirs.size} open positions${cfg.joinExisting ? ', joining eligible ones' : ', treated as history'}`);

  for (const p of st.open.filter(p => p.addr === w.addr && !p.pendingClose && !p.manual)) {
    const t = theirs.get(p.coin);
    if (!t || sgn(t.szi) !== (p.side || 1)) await closeAll(p, t ? (sgn(t.szi) < 0 ? 'trader flipped short' : 'trader flipped long') : 'trader closed', null, +mids[p.coin] || null);
    else await rebalance(w, p, t);
  }
  if (first) for (const coin of theirs.keys()) st.existing[w.addr + '|' + coin] = true; // held before we started watching
  for (const [coin, t] of theirs) {
    const key = w.addr + '|' + coin;
    if (st.open.some(p => p.addr === w.addr && p.coin === coin)) continue;
    if (first && !cfg.joinExisting) st.ignored[key] = true;
    if (st.ignored[key]) continue;
    const cH = confirmHoursOf(cfg, w);
    let fresh = false; // a trade that just finished its wait: enter at today's price, as backtested
    if (cH > 0) {
      const h = await HOLD.held(w.addr, coin, sgn(t.szi));
      if (h < cH) { if (!st.waitLogged?.[key]) { (st.waitLogged ||= {})[key] = 1; log('waiting', nameOf(w.addr), coin, `held ${h.toFixed(1)}h of ${cH}h before copying`); } continue; }
      fresh = h < cH + 2; // positions held longer (e.g. already open when the bot started) keep the normal price band
    }
    await enter(w, coin, t, av, first || !!st.existing[key], fresh);
  }
  for (const k of [...Object.keys(st.skipSeen), ...Object.keys(st.ignored), ...Object.keys(st.existing)]) {
    const [a, c] = k.split('|');
    if (a === w.addr && !theirs.has(c)) { delete st.skipSeen[k]; delete st.ignored[k]; delete st.existing[k]; }
  }
  HOLD.forget(w.addr, theirs);
  for (const k of Object.keys(st.waitLogged || {})) { const [a, c] = k.split('|'); if (a === w.addr && !theirs.has(c)) delete st.waitLogged[k]; }
  st.seen[w.addr] = true;
}

// ---------- perps upkeep: hourly funding and liquidation ----------
async function perpUpkeep() {
  const ps = st.open.filter(p => p.side && !p.pendingClose);
  if (!ps.length) return;
  const rates = {};
  try { const [meta, ctxs] = await hl({ type: 'metaAndAssetCtxs' }); meta.universe.forEach((u, i) => { rates[u.name] = +(ctxs[i] || {}).funding; }); }
  catch (e) { noteErr('Funding rates: ' + e.message); }
  const now = Date.now();
  for (const p of ps) {
    const m = +MIDS[p.coin]; if (!m) continue;
    const r = rates[p.coin]; // Hyperliquid hourly rate stands in for Coinbase's: positive = longs pay shorts
    if (Number.isFinite(r)) p.funding = (p.funding || 0) - p.side * p.qty * m * r * (now - (p.fundAt || now)) / 36e5;
    p.fundAt = now;
    const equity = p.margin + p.side * p.qty * (m - p.entry) + (p.funding || 0);
    const mr = equity / (p.qty * m); // margin ratio: position equity as a share of notional; liquidation at maintPct
    if (!(p.minMR <= mr)) { p.minMR = mr; p.minMRAt = now; }
    if (mr <= maintPct(p.coin) / 100)
      await closeAll(p, `LIQUIDATED: ${p.lev}× ${p.side > 0 ? 'long' : 'short'} hit maintenance margin`, m, null, true);
  }
}

// ---------- main loop ----------
let running = true, wake = null;
async function loop() {
  while (running) {
    const started = Date.now();
    if (st.open.some(p => p.manual)) { try { await runManual(); } catch (e) { noteErr('Manual sell: ' + e.message); } }
    try { cfg = loadCfg(); } catch (e) { noteErr('config.json unreadable, keeping previous: ' + e.message); }
    try { await ensureExchange(); } catch (e) { noteErr(`${ex.name} list: ` + e.message); }
    if (st.cbCoins.length) {
      let mids = {};
      try { mids = await hl({ type: 'allMids' }); MIDS = mids; } catch (e) { noteErr('Hyperliquid prices: ' + e.message); }
      for (const w of cfg.wallets) {
        try { await syncWallet(w, mids); }
        catch (e) {
          noteErr(`${nameOf(w.addr)}: ${e.message}`);
          if (e.rateLimited) { log('Rate limited: pausing 60s'); await sleep(60000); break; }
        }
        await sleep(300);
      }
      if (PERPS()) { try { await perpUpkeep(); } catch (e) { noteErr('Perps upkeep: ' + e.message); } }
      const watched = new Set(cfg.wallets.map(w => w.addr));
      for (const p of [...st.open]) {
        if (p.pendingClose) await closeAll(p, p.pendingClose.note, null, p.pendingClose.theirExit);
        else if (!watched.has(p.addr)) await closeAll(p, 'wallet removed from watchlist', null, null);
      }
    }
    st.lastLoop = Date.now();
    recordEquity();
    save();
    const wait = cfg.intervalSec * 1000 - (Date.now() - started);
    if (wait > 0 && !st.open.some(p => p.manual)) await new Promise(r => { wake = r; setTimeout(r, wait); });
    wake = null;
  }
}

// ---------- dashboard ----------
function summary() {
  const equity = st.cash + openValue(), full = st.closed, wins = full.filter(p => p.pnl > 0).length;
  const byWallet = {};
  for (const p of full) { const b = byWallet[p.addr] ||= { label: nameOf(p.addr), n: 0, pnl: 0, wins: 0, open: 0 }; b.n++; b.pnl += p.pnl; if (p.pnl > 0) b.wins++; }
  for (const p of st.open) { const b = byWallet[p.addr] ||= { label: nameOf(p.addr), n: 0, pnl: 0, wins: 0, open: 0 }; b.open += p.realized + posValue(p) - p.cost; }
  return { equity, pnl: equity - st.bankroll, cash: st.cash, closedN: full.length, winRate: full.length ? wins / full.length : null, byWallet };
}
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const pctS = x => x == null ? '–' : (x * 100).toFixed(2) + '%';
// how long a position has been (or was) held: 45m, 7.5h, 3d 4h
const heldS = ms => { if (ms == null || !isFinite(ms) || ms < 0) return '–'; const m = Math.round(ms / 6e4);
  if (m < 60) return m + 'm'; const h = ms / 36e5; if (h < 24) return h.toFixed(1) + 'h';
  const d = Math.floor(h / 24); return d + 'd ' + Math.round(h - d * 24) + 'h'; };
function sellCell(p, v) {
  if (p.manual || p.pendingClose) return '<span class="m">Selling…</span>';
  const id = esc(p.addr + '|' + p.coin), f = (what, label, q) => `<form method="post" action="/sell" style="display:inline" onsubmit="return confirm('${q}')"><input type="hidden" name="id" value="${id}"><input type="hidden" name="what" value="${what}"><input type="hidden" name="t" value="${TOKEN}"><button class="b">${label}</button></form>`;
  return f('half', 'Half', `Sell half of ${esc(p.sym)} now? (P&L so far ${$(v, true)})`) + ' ' + f('all', 'All', `Sell all ${esc(p.sym)} now? (P&L ${$(v, true)}) The bot won’t rebuy it until the trader opens a new position.`);
}
const CHART_JS = `(function(){
var D=JSON.parse(document.getElementById('chartdata').textContent);
var P={'24h':864e5,'7d':6048e5,'30d':2592e6,'All':Infinity}, cur=decodeURIComponent(location.hash.slice(1))||'7d'; if(!P[cur]) cur='7d';
var box=document.getElementById('chart'), tabs=document.getElementById('ptabs'), sum=document.getElementById('psum');
function money(n,s){return (n<0?'−':s&&n>0?'+':'')+'$'+Math.abs(n).toFixed(2);}
function when(t,long){var d=new Date(t);return long?d.toLocaleString([], {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):d.toLocaleDateString([], {month:'short',day:'numeric'});}
function windowed(series,from,now,endVal){var before=null,out=[];for(var i=0;i<series.length;i++){if(series[i][0]<from)before=series[i];else out.push(series[i]);}
  if(before)out.unshift([from,before[1]]);else if(!out.length||out[0][0]>from)out.unshift([Math.max(from,D.start),out.length?out[0][1]:0]);out.push([now,endVal]);return out;}
function draw(){
  tabs.innerHTML=Object.keys(P).map(function(k){return '<button class="b'+(k===cur?' on':'')+'" data-p="'+k+'">'+k+'</button>';}).join(' ');
  var now=Date.now(), from=P[cur]===Infinity?D.start:Math.max(D.start,now-P[cur]);
  var eq=windowed(D.eq,from,now,D.now);
  var cum=0,rz=[[D.start,0]];D.closed.forEach(function(c){cum+=c[1];rz.push([c[0],cum]);});var rzw=windowed(rz,from,now,cum);
  var chg=eq[eq.length-1][1]-eq[0][1], rchg=rzw[rzw.length-1][1]-rzw[0][1];
  sum.innerHTML='Account P&amp;L over '+(cur==='All'?'all time':'the last '+cur)+': <b class="'+(chg>0?'pos':chg<0?'neg':'')+'">'+money(chg,1)+'</b> &nbsp;·&nbsp; realized: <b class="'+(rchg>0?'pos':rchg<0?'neg':'')+'">'+money(rchg,1)+'</b>'+(D.eq.length<3?' <span class="m">(account line started recording '+when(D.eq.length?D.eq[0][0]:now,1)+')</span>':'');
  var W=900,H=260,L=64,R=14,T=14,B=30, all=eq.concat(rzw), ys=all.map(function(p){return p[1];}).concat([0]);
  var lo=Math.min.apply(null,ys),hi=Math.max.apply(null,ys); if(hi-lo<1){hi+=0.5;lo-=0.5;} var pad=(hi-lo)*0.08; hi+=pad; lo-=pad;
  var t0=from,t1=now; if(t1-t0<6e4)t0=t1-6e4;
  function x(t){return L+(t-t0)/(t1-t0)*(W-L-R);} function y(v){return T+(hi-v)/(hi-lo)*(H-T-B);}
  function path(s,step){var d='';for(var i=0;i<s.length;i++){var X=x(s[i][0]).toFixed(1),Y=y(s[i][1]).toFixed(1);if(!i)d+='M'+X+' '+Y;else d+=(step?'H'+X+'V'+Y:'L'+X+' '+Y);}return d;}
  var g='';for(var k=0;k<=4;k++){var v=lo+(hi-lo)*k/4,Y=y(v).toFixed(1);g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+Y+'" y2="'+Y+'" stroke="var(--line)"/><text x="'+(L-8)+'" y="'+Y+'" dy="4" text-anchor="end" font-size="12" fill="var(--m)">'+money(v)+'</text>';}
  g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y(0).toFixed(1)+'" y2="'+y(0).toFixed(1)+'" stroke="var(--m)" stroke-dasharray="4 4"/>';
  g+='<text x="'+L+'" y="'+(H-8)+'" font-size="12" fill="var(--m)">'+when(t0,P[cur]<=864e5)+'</text><text x="'+(W-R)+'" y="'+(H-8)+'" text-anchor="end" font-size="12" fill="var(--m)">Now</text>';
  var col=chg>=0?'var(--p)':'var(--n)';
  box.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" width="100%" role="img" aria-label="Profit and loss chart">'+g+
    '<path d="'+path(rzw,1)+'" fill="none" stroke="var(--m)" stroke-width="1.5" stroke-dasharray="5 4"/>'+
    '<path d="'+path(eq,0)+'" fill="none" stroke="'+col+'" stroke-width="2.25" stroke-linejoin="round"/>'+
    '<line id="hx" y1="'+T+'" y2="'+(H-B)+'" stroke="var(--m)" visibility="hidden"/><circle id="hd" r="4" fill="'+col+'" visibility="hidden"/>'+
    '<rect id="hit" x="'+L+'" y="'+T+'" width="'+(W-L-R)+'" height="'+(H-T-B)+'" fill="transparent"/></svg>'+
    '<div class="legend"><span><i style="background:'+col+'"></i>Account P&amp;L (incl. open positions)</span><span><i class="dash"></i>Realized P&amp;L (closed trades)</span></div><div id="tip" class="m"> </div>';
  var svg=box.querySelector('svg'),hit=svg.getElementById('hit'),hx=svg.getElementById('hx'),hd=svg.getElementById('hd'),tip=document.getElementById('tip');
  hit.addEventListener('mousemove',function(e){var r=svg.getBoundingClientRect(),t=t0+((e.clientX-r.left)/r.width*W-L)/(W-L-R)*(t1-t0),best=eq[0];
    eq.forEach(function(p){if(Math.abs(p[0]-t)<Math.abs(best[0]-t))best=p;});var X=x(best[0]),Y=y(best[1]);
    hx.setAttribute('x1',X);hx.setAttribute('x2',X);hx.setAttribute('visibility','visible');hd.setAttribute('cx',X);hd.setAttribute('cy',Y);hd.setAttribute('visibility','visible');
    tip.innerHTML=when(best[0],1)+': account P&amp;L <b>'+money(best[1],1)+'</b>';});
  hit.addEventListener('mouseleave',function(){hx.setAttribute('visibility','hidden');hd.setAttribute('visibility','hidden');tip.innerHTML='&nbsp;';});
}
tabs.addEventListener('click',function(e){var b=e.target.closest('[data-p]');if(!b)return;cur=b.getAttribute('data-p');history.replaceState(null,'','/#'+cur);draw();});
draw();
setTimeout(function(){location.replace('/#'+cur);location.reload();},30000);
})();`;
function chartHtml() {
  const data = { start: st.startedAt, now: +(st.cash + openValue() - st.bankroll).toFixed(2), eq: st.eqHist,
                 closed: st.closed.filter(p => p.closeTime).map(p => [p.closeTime, +(+p.pnl || 0).toFixed(2)]).sort((a, b) => a[0] - b[0]) };
  return `<h2>Profit and loss</h2><div id="ptabs"></div><p id="psum" class="m" style="margin:8px 0 6px"></p><div id="chart" class="chartbox"></div>
<script type="application/json" id="chartdata">${JSON.stringify(data)}</script><script>${CHART_JS}</script>`;
}
const TOKEN = crypto.randomBytes(16).toString('hex'); // blocks other sites from posting sells
function page(msg) {
  const s = summary(), c = n => n > 0 ? 'pos' : n < 0 ? 'neg' : '';
  const rows = (arr, f, n) => arr.length ? arr.map(f).join('') : `<tr><td colspan="${n}" class="m">None yet</td></tr>`;
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Paper bot ${$(s.pnl, true)}</title><style>
:root{--bg:#eef2f6;--card:#fff;--line:#d5dde7;--t:#152131;--m:#5b6b7e;--p:#13866f;--n:#c23a52}
@media(prefers-color-scheme:dark){:root{--bg:#0e1622;--card:#16212f;--line:#26344a;--t:#dfe7f1;--m:#8497ad;--p:#35b39a;--n:#e35d74}}
body{margin:0;background:var(--bg);color:var(--t);font:15px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
.w{max-width:1040px;margin:0 auto;padding:20px 16px}h1{margin:0 0 4px;font-size:26px}h2{font-size:18px;margin:24px 0 8px}
.m{color:var(--m)}.pos{color:var(--p)}.neg{color:var(--n)}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:14px}
.f{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}.f b{display:block;font-size:24px}
.sc{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;background:var(--card)}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--m);font-weight:500}.r{text-align:right}
.b{font:inherit;font-size:13px;font-weight:600;padding:3px 10px;border-radius:6px;border:1px solid var(--line);background:transparent;color:var(--t);cursor:pointer}.b:hover{border-color:var(--n);color:var(--n)}
.b.on{background:var(--t);color:var(--bg);border-color:var(--t)}
.chartbox{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px 6px}
.legend{display:flex;gap:18px;flex-wrap:wrap;font-size:13px;color:var(--m);margin-top:4px}.legend i{display:inline-block;width:18px;height:3px;border-radius:2px;vertical-align:middle;margin-right:6px}.legend i.dash{background:repeating-linear-gradient(90deg,var(--m) 0 5px,transparent 5px 9px)}
#tip{font-size:13px;min-height:1.4em;margin-top:2px}
.msg{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--p);border-radius:6px;padding:8px 12px;margin:14px 0 0}
</style></head><body><div class="w"><h1>Paper bot</h1>
${PERPS() ? `<p class="msg"><b>Perps paper mode.</b> Copies longs and shorts on ${st.cbCoins.join(', ')} with ${cfg.perpLeverage === 'mirror' || cfg.perpLeverage == null ? `the trader’s leverage, capped per coin (max ${Math.min(+cfg.perpMaxLeverage || 5, 10)}×)` : `${perpLev({})}× leverage`}. “In” is margin committed. Chase limit shrinks above ${+cfg.perpChaseRefLev || 5}× leverage${+cfg.perpMaxExposure > 0 ? `; total notional capped at ${cfg.perpMaxExposure}× account equity (now ${((perpNotional() / Math.max(1, st.cash + openValue()))).toFixed(1)}×)` : ''}. A position whose equity falls to the ${cfg.perpMaintPct ?? 5}% maintenance margin is liquidated and its whole margin is lost.</p>` : ''}
<p class="m">Mirrors each trader’s ${PERPS() ? 'positions as paper perps' : `long positions as ${ex.name} spot`}: ${cfg.joinExisting ? 'joins positions they already hold' : 'copies new positions only'}${cfg.maxChasePct != null ? ` unless price ran more than ${cfg.maxChasePct}% past their entry` : ''}${cfg.maxDipPct != null ? ` or sits more than ${cfg.maxDipPct}% below it` : ''}${cfg.joinExisting && cfg.maxJoinPct < 100 ? ` (joins use at most ${cfg.maxJoinPct}% of the bankroll)` : ''}, follows adds and trims of $${cfg.rebalanceUsd}+${cfg.skipAvgDown ? ', skips adds while they’re losing' : ''}. Priced with ${ex.costNote}; entries at ${cfg.sizeScale || 1}× their share, max $${cfg.maxPerTrade} per position, ${cfg.maxOpen} open, ${cfg.maxPerCoin || 'no'} per coin${cfg.maxPerTraderPct > 0 ? `, at most ${cfg.maxPerTraderPct}% of the bankroll per trader` : ''}.
Started ${iso(st.startedAt).slice(0, 10)}, last check ${Math.round((Date.now() - st.lastLoop) / 1000)}s ago, ${cfg.wallets.length} wallets. No real orders are placed.</p>
<div class="figs"><div class="f"><b class="${c(s.pnl)}">${$(s.pnl, true)}</b><span class="m">Net P&amp;L on $${st.bankroll.toFixed(2)}</span></div>
<div class="f"><b>$${s.equity.toFixed(2)}</b><span class="m">Account value</span></div>
<div class="f"><b>$${s.cash.toFixed(2)}</b><span class="m">Cash</span></div>
<div class="f"><b>${s.winRate == null ? '–' : Math.round(s.winRate * 100) + '%'}</b><span class="m">Winners, ${s.closedN} closed</span></div></div>
${msg ? `<p class="msg">${esc(msg)}</p>` : ''}
${chartHtml()}
<h2>Open</h2><div class="sc"><table><tr><th>Coin</th><th>Copying</th><th class="r">In</th><th class="r">Held</th><th class="r">Your avg</th><th class="r">Their entry</th><th class="r">Now</th><th class="r">P&amp;L after fees</th><th class="r">Adds / trims</th><th class="r">Sell</th></tr>
${rows(st.open, p => { const v = p.realized + posValue(p) - p.cost; return `<tr><td><b>${esc(p.sym)}</b>${p.side ? ` <span class="${p.side > 0 ? 'pos' : 'neg'}">${p.side > 0 ? 'long' : 'short'} ${p.lev}×</span>` : ''}${p.joined ? ' <span class="m">joined</span>' : ''}</td><td>${esc(nameOf(p.addr))}</td><td class="r">$${p.cost.toFixed(2)}</td><td class="r" title="since ${p.openTime ? iso(p.openTime).slice(0, 16).replace('T', ' ') + ' UTC' : '?'}">${heldS(Date.now() - p.openTime)}</td><td class="r">${+p.entry.toPrecision(6)}</td><td class="r">${p.theirEntry != null ? +(p.theirEntry / hlUnit(p.coin, p)).toPrecision(6) : '–'}</td><td class="r">${p.mark ?? '–'}</td><td class="r ${c(v)}">${$(v, true)}</td><td class="r">${p.adds || 0} / ${p.trims || 0}</td><td class="r">${sellCell(p, v)}</td></tr>`; }, 10)}</table></div>
<h2>By wallet</h2><div class="sc"><table><tr><th>Wallet</th><th class="r">Closed</th><th class="r">Winners</th><th class="r">Closed P&amp;L</th><th class="r">Open P&amp;L</th></tr>
${rows(Object.values(s.byWallet).sort((a, b) => (b.pnl + b.open) - (a.pnl + a.open)), b => `<tr><td>${esc(b.label)}</td><td class="r">${b.n}</td><td class="r">${b.n ? Math.round(b.wins / b.n * 100) + '%' : '–'}</td><td class="r ${c(b.pnl)}">${$(b.pnl, true)}</td><td class="r ${c(b.open)}">${$(b.open, true)}</td></tr>`, 5)}</table></div>
<h2>Recent closed</h2><div class="sc"><table><tr><th>Closed</th><th>Coin</th><th>Copying</th><th class="r">Put in</th><th class="r">Held</th><th class="r">P&amp;L</th><th class="r">Yours</th><th class="r">Theirs (approx)</th></tr>
${rows(st.closed.slice(-25).reverse(), p => `<tr><td>${iso(p.closeTime).slice(5, 16).replace('T', ' ')}</td><td><b>${esc(p.sym)}</b></td><td>${esc(nameOf(p.addr))}</td><td class="r">$${(p.invested || p.cost).toFixed(2)}</td><td class="r">${heldS(p.closeTime - p.openTime)}</td><td class="r ${c(p.pnl)}">${$(p.pnl, true)}</td><td class="r ${c(p.ret)}">${pctS(p.ret)}</td><td class="r">${pctS(p.theirRet)}</td></tr>`, 8)}</table></div>
<h2>Skipped signals</h2><p class="m">${Object.entries(st.skips).map(([k, v]) => `${esc(k)}: ${v}`).join(' · ') || 'None yet'}</p>
${st.errors.length ? `<h2>Recent errors</h2><p class="m">${st.errors.slice(0, 5).map(esc).join('<br>')}</p>` : ''}
<p class="m">Full log: trades.csv · Raw data: <a href="/state.json" style="color:inherit">/state.json</a></p></div></body></html>`;
}
http.createServer((req, res) => {
  if (req.method === 'POST' && req.url === '/sell') {
    let body = '';
    req.on('data', d => { body += d; if (body.length > 4096) req.destroy(); });
    req.on('end', () => {
      const f = new URLSearchParams(body), p = st.open.find(x => x.addr + '|' + x.coin === f.get('id'));
      let msg;
      if (f.get('t') !== TOKEN) msg = 'That page was out of date. Reload and try again.';
      else if (!p) msg = 'That position is already closed.';
      else if (!['half', 'all'].includes(f.get('what'))) msg = 'Unknown action.';
      else { p.manual = f.get('what'); save(); if (wake) wake(); msg = `Selling ${p.manual === 'all' ? 'all' : 'half'} of ${p.sym}. Done within a few seconds; refresh to see it.`; log(`Manual sell queued: ${p.manual} ${p.sym}`); }
      res.writeHead(303, { Location: '/?msg=' + encodeURIComponent(msg) }); res.end();
    });
    return;
  }
  res.setHeader('Access-Control-Allow-Origin', '*');
  if (req.url.startsWith('/state.json')) { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ ...st, summary: summary() })); return; }
  res.setHeader('Content-Type', 'text/html; charset=utf-8'); res.end(page(new URL(req.url, 'http://x').searchParams.get('msg')));
}).listen(cfg.port, process.env.BIND || cfg.host || '0.0.0.0', () => log(`Paper bot v2 dashboard on http://localhost:${cfg.port} watching ${cfg.wallets.length} wallets`));

for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { running = false; save(); log('Saved state, exiting'); process.exit(0); });
if (!cfg.wallets.length) log('WARNING: config.json has no wallets. Export it from Wallet Watch > Rules.');
notify('Paper bot started', `Mirroring ${cfg.wallets.length} wallets. ${pnlLine()}`, 'robot');
loop();
