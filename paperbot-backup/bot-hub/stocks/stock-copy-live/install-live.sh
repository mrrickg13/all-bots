#!/usr/bin/env bash
# Install stock-copy-live next to the paper bot. Run from inside /home/ubuntu/stock-copy-live.
#   ./install-live.sh          # venv + SDK, .env, seed from paper, systemd unit (not started)
#   ./install-live.sh --start  # same, then enable + start the service
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="${SUDO_USER:-$USER}"
PAPER="${PAPER_DIR:-$(dirname "$DIR")/stock-copy}"

if [ "$DIR" = "$PAPER" ]; then echo "Run this from the stock-copy-live folder, not the paper bot."; exit 1; fi

python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("America/New_York")' \
  || { echo "Installing tzdata"; sudo apt-get install -y tzdata; }

# Webull SDK goes in a venv so the paper bot stays stdlib-only
if [ ! -x "$DIR/venv/bin/python" ]; then
  python3 -m venv "$DIR/venv" 2>/dev/null || { sudo apt-get install -y python3-venv; python3 -m venv "$DIR/venv"; }
fi
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q "webull-openapi-python-sdk==3.0.3"
"$DIR/venv/bin/python" -c "import webull.trade.trade_client" && echo "Webull SDK OK"

mkdir -p "$DIR/data"; chmod 700 "$DIR/data"
if [ ! -f "$DIR/.env" ]; then
  cp "$DIR/.env.live.example" "$DIR/.env"
  UA=$(grep -E '^SEC_USER_AGENT=' "$PAPER/.env" 2>/dev/null | head -1 || true)
  [ -n "$UA" ] && sed -i "s|^SEC_USER_AGENT=.*|$UA|" "$DIR/.env"
  echo "Created .env (sandbox, LIVE=0). Add WEBULL_APP_KEY / WEBULL_APP_SECRET."
fi
sed -i 's/\r$//' "$DIR/.env"; chmod 600 "$DIR/.env"

PORT=$(grep -E '^DASH_PORT=' "$DIR/.env" | cut -d= -f2 | tr -d ' ')
if ss -ltn | awk '{print $4}' | grep -qE "[:.]${PORT}\$"; then
  if ! systemctl is-active --quiet stock-copy-live; then
    echo "Port $PORT is already in use - pick another DASH_PORT in .env"; exit 1
  fi
fi

if [ ! -f "$DIR/data/stockcopy.db" ] && [ -f "$PAPER/data/stockcopy.db" ]; then
  "$DIR/venv/bin/python" "$DIR/main.py" seed "$PAPER/data/stockcopy.db"
fi

sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" "$DIR/deploy/stock-copy-live.service" \
  | sudo tee /etc/systemd/system/stock-copy-live.service >/dev/null
sudo systemctl daemon-reload
if [ "${1:-}" = "--start" ]; then
  sudo systemctl enable --now stock-copy-live
  sleep 3; systemctl --no-pager --lines=8 status stock-copy-live || true
else
  echo "Installed, not started. Next: venv/bin/python main.py webull-check, then ./install-live.sh --start"
fi
echo "Dashboard: http://127.0.0.1:${PORT} (phone: sudo tailscale serve --bg --https=<free port> http://127.0.0.1:${PORT})"
