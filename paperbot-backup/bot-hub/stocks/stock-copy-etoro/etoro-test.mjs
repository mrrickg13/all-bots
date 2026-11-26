// Standalone eToro key test. Run from the stock-copy folder:  node etoro-test.mjs
// Reads keys from ./.env (no dotenv needed). Forces IPv4 so the IP whitelist matches.
import { readFileSync } from "node:fs";
import dns from "node:dns";
import net from "node:net";
import crypto from "node:crypto";

dns.setDefaultResultOrder("ipv4first");
net.setDefaultAutoSelectFamily?.(false);

// --- load .env (strips \r, quotes, and inline "# comments") ---
for (const raw of readFileSync(new URL("./.env", import.meta.url), "utf8").split("\n")) {
  const line = raw.replace(/\r$/, "").trim();
  if (!line || line.startsWith("#") || !line.includes("=")) continue;
  const i = line.indexOf("=");
  const k = line.slice(0, i).trim();
  const v = line.slice(i + 1).split(/\s+#/)[0].trim().replace(/^["']|["']$/g, "");
  process.env[k] = v; // .env wins over stale shell exports
}

const apiKey = process.env.ETORO_API_KEY ?? "";
const userKey = process.env.ETORO_USER_KEY ?? "";
console.log(`api key: ${apiKey.length} chars (${apiKey.slice(0, 4)}…)`);
console.log(`user key: ${userKey.length} chars (${userKey.slice(0, 4)}…)`);
if (!apiKey || !userKey) throw new Error("Missing ETORO_API_KEY or ETORO_USER_KEY in .env");
if (apiKey === userKey) console.log("WARNING: both keys are identical - user key should be the eyJ… Private key");
if (!userKey.startsWith("eyJ")) console.log("WARNING: user key should start with eyJ");

const BASE = "https://public-api.etoro.com";
const tests = [
  ["watchlist (needs user key)", "/api/v1/watchlists/default-watchlists/items"],
  ["rankings (bot uses this)", "/api/v2/portfolios/rankings?period=CurrMonth&pageSize=1"],
  ["market data", "/api/v2/market-data/instruments?symbols=AAPL&pageSize=1"],
];

const ip = await fetch("https://api.ipify.org").then(r => r.text()).catch(() => "unknown");
console.log(`outbound IPv4: ${ip}  <- must match your eToro IP whitelist (if you set one)\n`);

for (const [name, path] of tests) {
  const headers = {
    "x-api-key": apiKey,
    "x-user-key": userKey,
    "x-request-id": crypto.randomUUID(),
    Accept: "application/json",
  };
  try {
    const res = await fetch(BASE + path, { headers });
    const body = await res.text();
    console.log(`${res.ok ? "OK  " : "FAIL"} ${res.status} ${name}`);
    console.log("     " + body.slice(0, 300).replace(/\s+/g, " ") + "\n");
  } catch (e) {
    console.log(`ERR  ${name}: ${e.cause?.code ?? e.message}\n`);
  }
}
