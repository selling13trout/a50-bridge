#!/usr/bin/env bash
# One-time setup for the Raspberry Pi 4 bridge.
#
# What it does:
#   1. Installs the packages the bridge needs (pyusb, ALSA tools, lsusb).
#   2. Turns on USB gadget (device) mode on the Pi 4's USB-C port, so the Pi can
#      later pretend to be a controller to the Xbox. The USB-A ports stay hosts.
#   3. Loads the gadget framework (libcomposite) at boot.
#   4. Stops Linux's built-in Xbox controller driver (xpad) from grabbing the
#      Razer dongle, so our code can talk to it directly.
#
# Safe to run more than once. Needs a reboot afterwards.
# Usage: sudo ./setup/setup-pi.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0" >&2
    exit 1
fi

model=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo "unknown")
echo "Board: $model"
if [[ $model != *"Raspberry Pi 4"* ]]; then
    echo "WARNING: this project expects a Raspberry Pi 4 (only its USB-C port can be a" >&2
    echo "         USB device while the USB-A ports act as hosts)." >&2
    read -r -p "Continue anyway? [y/N] " answer
    [[ $answer == [yY]* ]] || exit 1
fi

echo
echo "== Installing packages =="
apt-get update
apt-get install -y python3 python3-usb alsa-utils usbutils

echo
echo "== Enabling USB gadget mode on the USB-C port =="
if [[ -f /boot/firmware/config.txt ]]; then
    config=/boot/firmware/config.txt     # Raspberry Pi OS Bookworm and newer
else
    config=/boot/config.txt              # older releases
fi
overlay="dtoverlay=dwc2,dr_mode=peripheral"
if grep -qxF "$overlay" "$config"; then
    echo "Already set in $config"
else
    backup="$config.a50-bridge.bak"
    [[ -f $backup ]] || cp "$config" "$backup"
    printf '\n# a50-bridge: USB-C port acts as a USB device (gadget mode)\n[all]\n%s\n' "$overlay" >> "$config"
    echo "Added '$overlay' to $config (backup: $backup)"
fi

echo
echo "== Loading gadget modules at boot =="
cat > /etc/modules-load.d/a50-bridge.conf <<'EOF'
# a50-bridge: USB gadget support
dwc2
libcomposite
EOF
echo "Wrote /etc/modules-load.d/a50-bridge.conf"

echo
echo "== Keeping the xpad driver off the Razer dongle =="
cat > /etc/modprobe.d/a50-bridge-blacklist-xpad.conf <<'EOF'
# a50-bridge: the bridge talks to the controller dongle directly.
# Delete this file to give the dongle back to Linux's normal controller driver.
blacklist xpad
EOF
echo "Wrote /etc/modprobe.d/a50-bridge-blacklist-xpad.conf"
if lsmod | grep -q '^xpad'; then
    modprobe -r xpad 2>/dev/null && echo "Unloaded xpad" || echo "xpad is in use; it will be gone after reboot"
fi

echo
echo "Done. Reboot now with:  sudo reboot"
echo "After the reboot, plug the Razer dongle and the A50 base station into the"
echo "Pi's USB-A ports, connect the Pi's USB-C port to the Xbox, and run:"
echo "  sudo python3 -m bridge.relay"
echo "To start it automatically at boot instead:  sudo ./setup/install-service.sh"
