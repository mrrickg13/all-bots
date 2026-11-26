#!/usr/bin/env python3
"""Bot Hub - one browser page for the crypto paper bots, one tab per bot.

Stdlib only. Binds to localhost; expose it with `tailscale serve`.
  GET /           -> tabbed page; each tab embeds that bot's own dashboard
  GET /api/bots   -> JSON health for every bot in bots.json

Each tab loads the bot's existing tailscale-serve address
(https://<same host as the hub>:<https_port>/), so the bots need no changes.
Tabs load the first time you open them and stay loaded, so switching is instant.
"""
import json
import os
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("HUB_CONFIG", os.path.join(HERE, "bots.json"))
HOST = os.environ.get("HUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HUB_PORT", "8100"))


def load_bots():
    with open(CONFIG) as f:
        return json.load(f)["bots"]


def unit_state(unit):
    if not unit:
        return "n/a"
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def check(bot):
    out = {k: bot.get(k) for k in ("id", "name", "group", "unit", "https_port", "note")}
    out["expected"] = bot.get("expected", "running")
    out["service"] = unit_state(bot.get("unit"))
    out["http"] = out["latency_ms"] = None
    local = bot.get("local_url")
    if local:
        t = time.monotonic()
        try:
            req = urllib.request.Request(local, headers={"User-Agent": "bot-hub"})
            with urllib.request.urlopen(req, timeout=2.5) as r:
                r.read(1024)
                out["http"] = r.status
        except urllib.error.HTTPError as e:
            out["http"] = e.code
        except Exception:
            out["http"] = 0
        out["latency_ms"] = int((time.monotonic() - t) * 1000)
    running = out["service"] == "active"
    if out["expected"] == "stopped":
        out["status"] = "alert" if running else "ok"
    elif not running:
        out["status"] = "down"
    elif local and out["http"] != 200:
        out["status"] = "warn"
    else:
        out["status"] = "ok"
    return out


PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bot Hub</title>
<style>
  :root { color-scheme: dark; --bg:#0d1117; --panel:#161b22; --line:#30363d; --fg:#e6edf3;
          --mute:#8b949e; --ok:#3fb950; --warn:#d29922; --bad:#f85149; --acc:#58a6ff; }
  * { box-sizing: border-box; }
  html, body { margin:0; height:100%; background:var(--bg); color:var(--fg);
               font:14px/1.4 system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
  body { display:flex; flex-direction:column; }
  nav { display:flex; align-items:center; gap:4px; padding:6px 8px 0; background:var(--panel);
        border-bottom:1px solid var(--line); overflow-x:auto; white-space:nowrap; }
  nav b { margin-right:10px; font-size:15px; }
  .tab { display:inline-flex; align-items:center; gap:7px; padding:8px 14px; cursor:pointer;
         border:1px solid transparent; border-bottom:none; border-radius:6px 6px 0 0;
         color:var(--mute); background:none; font:inherit; }
  .tab.on { color:var(--fg); background:var(--bg); border-color:var(--line); }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--mute); }
  .dot.ok { background:var(--ok); } .dot.warn { background:var(--warn); }
  .dot.down, .dot.alert { background:var(--bad); }
  .grp { color:var(--mute); font-size:11px; text-transform:uppercase; letter-spacing:.05em;
         padding:0 4px 0 10px; border-left:1px solid var(--line); margin-left:6px; }
  .grp:first-child { border-left:none; margin-left:0; padding-left:0; }
  .spacer { flex:1; }
  #alerts { color:var(--bad); font-size:12px; margin-right:8px; }
  #pop { color:var(--acc); font-size:12px; text-decoration:none; padding:0 6px; }
  main { flex:1; position:relative; }
  iframe { position:absolute; inset:0; width:100%; height:100%; border:0; display:none; background:var(--bg); }
  iframe.on { display:block; }
  .msg { padding:24px; color:var(--mute); }
</style></head>
<body>
<nav id="nav"><b>Bot Hub</b><span id="tabs"></span><span class="spacer"></span>
  <span id="alerts"></span><a id="pop" target="_blank" rel="noopener">open ↗</a></nav>
<main id="main"><div class="msg" id="msg">Loading…</div></main>
<script>
let bots = [], current = null;
const frames = {};
const urlFor = b => `https://${location.hostname}${b.https_port == 443 ? "" : ":" + b.https_port}/`;

function show(id) {
  const b = bots.find(x => x.id === id); if (!b) return;
  current = id;
  if (!frames[id]) {
    const f = document.createElement("iframe");
    f.src = urlFor(b); f.title = b.name;
    document.getElementById("main").appendChild(f); frames[id] = f;
  }
  for (const [k, f] of Object.entries(frames)) f.classList.toggle("on", k === id);
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t.dataset.id === id));
  document.getElementById("pop").href = urlFor(b);
  document.getElementById("msg").style.display = "none";
  history.replaceState(null, "", "#" + id);
  try { localStorage.setItem("hubTab", id); } catch (e) {}
}

async function refresh() {
  try {
    const r = await fetch("api/bots", {cache: "no-store"});
    const text = await r.text();
    let data;
    try { data = JSON.parse(text); } catch { throw new Error(`HTTP ${r.status}, not JSON`); }
    if (!Array.isArray(data)) throw new Error(data.error || `HTTP ${r.status}`);
    const first = !bots.length;
    bots = data;
    const tabs = document.getElementById("tabs");
    let lastGroup = null;
    for (const b of bots.filter(b => b.https_port)) {
      let t = tabs.querySelector(`[data-id="${b.id}"]`);
      if (!t && b.group && b.group !== lastGroup) {
        const g = document.createElement("span");
        g.className = "grp"; g.textContent = b.group;
        tabs.appendChild(g);
      }
      lastGroup = b.group;
      if (!t) {
        t = document.createElement("button");
        t.className = "tab"; t.dataset.id = b.id;
        t.innerHTML = `<span class="dot"></span><span></span>`;
        t.onclick = () => show(b.id);
        tabs.appendChild(t);
      }
      t.querySelector("span:last-child").textContent = b.name;
      t.querySelector(".dot").className = "dot " + b.status;
      t.title = `service: ${b.service}` + (b.http != null ? ` · http ${b.http || "no answer"}` : "");
    }
    const bad = bots.filter(b => b.status === "alert" || (!b.https_port && b.status !== "ok"));
    document.getElementById("alerts").textContent =
      bad.map(b => b.status === "alert" ? `${b.name} is running (should be stopped)` : `${b.name}: ${b.service}`).join(" · ");
    if (first) {
      let want = location.hash.slice(1);
      try { want = want || localStorage.getItem("hubTab"); } catch (e) {}
      const tabbed = bots.filter(b => b.https_port);
      show(tabbed.some(b => b.id === want) ? want : (tabbed[0] || {}).id);
    }
  } catch (e) {
    document.getElementById("alerts").textContent = "hub error: " + e.message;
  }
}
refresh(); setInterval(refresh, 30000);
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/api/bots":
            try:
                with ThreadPoolExecutor(max_workers=8) as ex:
                    result = list(ex.map(check, load_bots()))
                self._send(200, json.dumps(result), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}), "application/json")
        else:
            self._send(404, "not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"Bot Hub on http://{HOST}:{PORT} (config: {CONFIG})", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
