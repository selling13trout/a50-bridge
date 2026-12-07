#!/usr/bin/env bash
# Cut the Pi's power draw for running off the Xbox's USB port.
#
# The bridge needs none of the desktop, Bluetooth, printing or disk-automount
# services, and it is light enough for a lower CPU clock. Turning those off
# lowers the Pi's own draw, and above all its current spikes, which are what
# trip the under-voltage alarm. It does not touch Wi-Fi or SSH.
#
# It helps, but it cannot make up for a supply that is simply too small: the
# Pi + Razer dongle + A50 base station together can still exceed what one Xbox
# USB port gives. Giving the Pi its own power is the real fix.
#
# Usage:
#   sudo ./setup/slim-pi.sh          # apply, then reboot
#   sudo ./setup/slim-pi.sh --undo   # put everything back, then reboot

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0 $*" >&2
    exit 1
fi

if [[ -f /boot/firmware/config.txt ]]; then
    config=/boot/firmware/config.txt
else
    config=/boot/config.txt
fi
state=/var/lib/a50-bridge-slim
backup="$config.a50-slim.bak"
marker="# a50-bridge slim (setup/slim-pi.sh)"

# Services the bridge never uses. Only ones that exist and are enabled get
# disabled, and the list of what was changed is saved for --undo.
services=(bluetooth cups cups-browsed packagekit udisks2 accounts-daemon
          rpcbind nfs-blkmap ModemManager colord)

if [[ ${1:-} == "--undo" ]]; then
    if [[ -f $state/default-target ]]; then
        systemctl set-default "$(cat "$state/default-target")"
    fi
    if [[ -f $state/disabled-services ]]; then
        while read -r svc; do
            [[ -n $svc ]] && systemctl enable "$svc" 2>/dev/null || true
        done < "$state/disabled-services"
    fi
    if [[ -f $backup ]]; then
        cp "$backup" "$config"
        echo "Restored $config from $backup"
    fi
    rm -rf "$state"
    echo "Undone. Reboot to finish:  sudo reboot"
    exit 0
fi

mkdir -p "$state"

echo "== Boot to the console instead of the desktop =="
if [[ ! -f $state/default-target ]]; then
    systemctl get-default > "$state/default-target"
fi
systemctl set-default multi-user.target

echo
echo "== Disabling services the bridge doesn't use =="
: > "$state/disabled-services.new"
[[ -f $state/disabled-services ]] && cat "$state/disabled-services" >> "$state/disabled-services.new"
for svc in "${services[@]}"; do
    if systemctl is-enabled "$svc" 2>/dev/null | grep -qx enabled; then
        systemctl disable --now "$svc" 2>/dev/null || true
        echo "$svc" >> "$state/disabled-services.new"
        echo "  disabled $svc"
    fi
done
sort -u "$state/disabled-services.new" > "$state/disabled-services"
rm -f "$state/disabled-services.new"

echo
echo "== Lower clock, Bluetooth and on-board audio off ($config) =="
if grep -qF "$marker" "$config"; then
    echo "Already set."
else
    [[ -f $backup ]] || cp "$config" "$backup"
    cat >> "$config" <<EOF

$marker
[all]
# Bluetooth radio off (the controller uses the Razer dongle, not Bluetooth).
dtoverlay=disable-bt
# On-board headphone jack off (audio goes to the A50 over USB).
dtparam=audio=off
# 1.2 GHz instead of 1.5 GHz: smaller current spikes. Plenty for the bridge.
arm_freq=1200
arm_boost=0
EOF
    echo "Added the settings (backup: $backup)"
fi

echo
echo "Done. Reboot to apply:  sudo reboot"
echo "Undo everything later:  sudo $0 --undo"
