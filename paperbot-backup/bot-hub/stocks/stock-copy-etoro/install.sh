#!/usr/bin/env bash
# Install stock-copy as a systemd service. Run from inside the stock-copy folder.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="${SUDO_USER:-$USER}"

python3 -c 'import zoneinfo; zoneinfo.ZoneInfo("America/New_York")' \
  || { echo "Installing tzdata"; sudo apt-get install -y tzdata; }

if [ ! -f "$DIR/.env" ]; then
  cp "$DIR/.env.example" "$DIR/.env"
  echo "Created .env (MOCK=1). Add your eToro keys and set MOCK=0 when ready."
fi
sed -i 's/\r$//' "$DIR/.env"          # strip Windows line endings
chmod 600 "$DIR/.env"
mkdir -p "$DIR/data"

sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" "$DIR/deploy/stock-copy.service" \
  | sudo tee /etc/systemd/system/stock-copy.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now stock-copy
sleep 2
systemctl --no-pager --lines=5 status stock-copy || true
PORT=$(grep -E '^DASH_PORT=' "$DIR/.env" | cut -d= -f2 | tr -d ' ' || true)
echo "Dashboard: http://$(hostname -I | awk '{print $1}'):${PORT:-8090}"
