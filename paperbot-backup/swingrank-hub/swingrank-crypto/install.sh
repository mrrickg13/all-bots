#!/usr/bin/env bash
# Install SwingRank Crypto on the Pi: venv, first data download, hourly systemd timer.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"; USER_NAME="$(id -un)"

python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q pandas numpy pyyaml pytest
.venv/bin/python -m pytest -q tests

echo "First run downloads ~2 years of daily candles and funding for ~23 coins (10-15 min)..."
.venv/bin/python -m swingrank_crypto rank

sudo tee /etc/systemd/system/swingrank-crypto.service >/dev/null <<EOF
[Unit]
Description=SwingRank Crypto ranking
After=network-online.target

[Service]
Type=oneshot
User=${USER_NAME}
WorkingDirectory=${DIR}
ExecStart=${DIR}/.venv/bin/python -m swingrank_crypto rank
EOF

sudo tee /etc/systemd/system/swingrank-crypto.timer >/dev/null <<EOF
[Unit]
Description=Run SwingRank Crypto hourly

[Timer]
OnCalendar=*-*-* *:07:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now swingrank-crypto.timer
systemctl list-timers swingrank-crypto.timer --no-pager
echo "Done. Ranking: ${DIR}/out/rank.json"
