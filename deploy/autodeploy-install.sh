#!/usr/bin/env bash
# Turns on auto-deploy (deploy/autodeploy.sh): a timer that checks GitHub every 2 minutes and updates the server
# when main has new code. update.sh runs this every time, so the timer stays set up and up to date.
set -euo pipefail
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ME="$(id -un)"
sudo tee /etc/systemd/system/yousnr-autodeploy.service >/dev/null <<EOF
[Unit]
Description=YouSNR: deploy new code from GitHub (deploy/autodeploy.sh)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$ME
WorkingDirectory=$APP
ExecStart=/bin/bash $APP/deploy/autodeploy.sh
TimeoutStartSec=30min
EOF
sudo tee /etc/systemd/system/yousnr-autodeploy.timer >/dev/null <<EOF
[Unit]
Description=YouSNR: check GitHub for new code every 2 minutes

[Timer]
OnActiveSec=1min
OnBootSec=3min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now yousnr-autodeploy.timer >/dev/null 2>&1
echo "   auto-deploy: on (checks GitHub every 2 minutes; pause it with: touch $APP/.hold)"
