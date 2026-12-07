#!/usr/bin/env bash
# Run the bridge automatically at boot, as a systemd service.
#
# The service starts the relay, which waits for the Razer dongle (turn the
# controller on), runs the controller + A50 headset bridge, and exits when the
# controller turns off. systemd then restarts it, ready for next time.
#
# Usage:
#   sudo ./setup/install-service.sh            # install, enable and start
#   sudo ./setup/install-service.sh --remove   # stop, disable and delete
#
# Afterwards:
#   systemctl status a50-bridge                # is it running?
#   journalctl -u a50-bridge -f                # live log
#   cat logs/last-summary.txt                  # summary of the last session

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0 $*" >&2
    exit 1
fi

unit=/etc/systemd/system/a50-bridge.service
repo=$(cd "$(dirname "$0")/.." && pwd)

if [[ ${1:-} == "--remove" ]]; then
    systemctl disable --now a50-bridge.service 2>/dev/null || true
    rm -f "$unit"
    systemctl daemon-reload
    echo "Removed the a50-bridge service."
    exit 0
fi

cat > "$unit" <<EOF
[Unit]
Description=A50 Xbox bridge (controller relay + headset audio)
After=sound.target systemd-modules-load.service

[Service]
Type=simple
WorkingDirectory=$repo
ExecStart=/usr/bin/python3 -u -m bridge.relay
ExecStopPost=/usr/bin/python3 -m bridge.relay --down
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now a50-bridge.service
echo "Installed and started a50-bridge (running from $repo)."
echo "Live log:  journalctl -u a50-bridge -f"
echo "Stop it before running the relay by hand:  sudo systemctl stop a50-bridge"
