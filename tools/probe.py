#!/usr/bin/env python3
"""Milestone 1 probe: check the Pi 4, the Razer dongle and the A50 base station.

Run on the Pi 4 with the Razer dongle and the A50 base station plugged into
USB-A ports and the Pi powered by its normal supply (not connected to the Xbox):

    sudo python3 tools/probe.py

It writes a JSON report to reports/ and prints a summary. The report holds:
  * every USB device's identity and raw descriptors (we need the dongle's to
    copy them later when the Pi presents itself to the Xbox),
  * a live capture of the GIP packets the dongle sends, including while you
    press buttons, to confirm it speaks the standard Xbox controller protocol,
  * the base station's sound card details (sample rates, channels).

Options:
    --no-live            skip talking to the dongle (no root needed)
    --passive SECONDS    how long to listen before waking the controller (default 3)
    --buttons SECONDS    how long to listen while you press buttons (default 8)
"""

import argparse
import datetime
import errno
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bridge import gip, usbdesc  # noqa: E402

ASTRO_VID = "9886"
RAZER_VID = "1532"


def read_text(path):
    try:
        return Path(path).read_text().replace("\0", "").strip()
    except OSError:
        return None


def system_checks():
    udc_dir = Path("/sys/class/udc")
    udcs = sorted(p.name for p in udc_dir.iterdir()) if udc_dir.exists() else []
    return {
        "board": read_text("/proc/device-tree/model"),
        "kernel": os.uname().release,
        "usb_device_controllers": udcs,
        "libcomposite_loaded": Path("/sys/module/libcomposite").exists(),
        "configfs_gadget_dir": Path("/sys/kernel/config/usb_gadget").exists(),
        "xpad_loaded": Path("/sys/module/xpad").exists(),
    }


def alsa_cards():
    cards = []
    for card in sorted(Path("/proc/asound").glob("card[0-9]*")):
        cards.append({
            "card": card.name,
            "id": read_text(card / "id"),
            "usbid": read_text(card / "usbid"),
            "streams": {s.name: s.read_text() for s in sorted(card.glob("stream*"))},
        })
    return cards


def _log_entry(direction, data, phase, t0):
    entry = {
        "t": round(time.monotonic() - t0, 4),
        "phase": phase,
        "dir": direction,
        "hex": data.hex(),
    }
    decoded = gip.parse_packet(data)
    if decoded:
        entry["gip"] = decoded
    return entry


def live_gip_capture(dev, passive_s, buttons_s):
    """Claim the dongle's GIP interface, listen, wake it, and listen again."""
    try:
        import usb.core
        import usb.util
    except ImportError:
        return {"error": "pyusb is missing: run setup/setup-pi.sh (or: sudo apt install python3-usb)"}
    if os.geteuid() != 0:
        return {"error": "talking to the dongle needs root: re-run with sudo"}

    handle = usb.core.find(custom_match=lambda d: d.bus == dev["busnum"] and d.address == dev["devnum"])
    if handle is None:
        return {"error": "device disappeared before the live test"}

    cfg = handle.get_active_configuration()
    intf = next((i for i in cfg
                 if (i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol)
                 == (gip.USB_CLASS, gip.USB_SUBCLASS, gip.USB_PROTOCOL)
                 and i.bAlternateSetting == 0), None)
    if intf is None:
        return {"error": "no GIP interface in the active configuration"}

    def find_ep(direction):
        return usb.util.find_descriptor(intf, custom_match=lambda e:
            usb.util.endpoint_direction(e.bEndpointAddress) == direction
            and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_INTR)

    ep_in = find_ep(usb.util.ENDPOINT_IN)
    ep_out = find_ep(usb.util.ENDPOINT_OUT)
    if ep_in is None or ep_out is None:
        return {"error": "GIP interface has no interrupt IN/OUT endpoints"}

    num = intf.bInterfaceNumber
    detached = False
    log = []
    errors = []
    t0 = time.monotonic()

    def listen(seconds, phase):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                data = bytes(ep_in.read(ep_in.wMaxPacketSize, timeout=100))
            except usb.core.USBError as e:
                if e.errno == errno.ETIMEDOUT or "timed out" in str(e).lower():
                    continue
                errors.append(f"{phase}: read failed: {e}")
                return
            log.append(_log_entry("in", data, phase, t0))

    try:
        if handle.is_kernel_driver_active(num):
            handle.detach_kernel_driver(num)
            detached = True
        usb.util.claim_interface(handle, num)

        print(f"  Listening {passive_s}s for the dongle to introduce itself...")
        listen(passive_s, "passive")

        pkt = gip.power_on_packet(sequence=1)
        try:
            ep_out.write(pkt, timeout=500)
            log.append(_log_entry("out", pkt, "power_on", t0))
        except usb.core.USBError as e:
            errors.append(f"power_on: write failed: {e}")

        print(f"  >>> Now press buttons and move the sticks on the Wolverine for {buttons_s}s <<<")
        listen(buttons_s, "buttons")
    except usb.core.USBError as e:
        errors.append(f"setup failed: {e}")
    finally:
        try:
            usb.util.release_interface(handle, num)
        except usb.core.USBError:
            pass
        if detached:
            try:
                handle.attach_kernel_driver(num)
            except usb.core.USBError:
                pass
        usb.util.dispose_resources(handle)

    counts = {}
    for entry in log:
        if entry["dir"] == "in":
            name = entry.get("gip", {}).get("command_name", "unparsed")
            counts[name] = counts.get(name, 0) + 1
    announce = next((e["gip"]["announce"] for e in log if "announce" in e.get("gip", {})), None)
    return {
        "interface": num,
        "ep_in": f"0x{ep_in.bEndpointAddress:02x}",
        "ep_out": f"0x{ep_out.bEndpointAddress:02x}",
        "packets_by_command": counts,
        "announce": announce,
        "errors": errors,
        "log": log,
    }


def describe(dev):
    name = " ".join(filter(None, [dev.get("manufacturer"), dev.get("product")])) or "(no name)"
    return f"{dev['vid']}:{dev['pid']} {name} [bus {dev['busnum']} dev {dev['devnum']}, {dev.get('speed_mbps')} Mbps]"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-live", action="store_true", help="skip the live dongle capture")
    ap.add_argument("--passive", type=float, default=3.0)
    ap.add_argument("--buttons", type=float, default=8.0)
    ap.add_argument("--out", type=Path, default=ROOT / "reports")
    args = ap.parse_args()

    print("== System ==")
    system = system_checks()
    for key, value in system.items():
        print(f"  {key}: {value}")

    print("\n== USB devices ==")
    devices = usbdesc.list_devices()
    for dev in devices:
        if usbdesc.is_hub(dev):
            continue
        tags = []
        if usbdesc.is_gip_device(dev):
            tags.append("XBOX CONTROLLER PROTOCOL (GIP)")
        if usbdesc.is_audio_device(dev):
            tags.append("AUDIO")
        print(f"  {describe(dev)}" + (f"  <- {', '.join(tags)}" if tags else ""))

    gip_devices = [d for d in devices if usbdesc.is_gip_device(d)]
    audio_devices = [d for d in devices if usbdesc.is_audio_device(d)]
    cards = alsa_cards()

    live = {}
    if gip_devices and not args.no_live:
        for dev in gip_devices:
            print(f"\n== Live capture: {describe(dev)} ==")
            live[dev["sysfs_name"]] = result = live_gip_capture(dev, args.passive, args.buttons)
            if "error" in result:
                print(f"  ERROR: {result['error']}")
                continue
            print(f"  Packets received: {result['packets_by_command'] or 'none'}")
            if result["announce"]:
                print(f"  Announce: {result['announce']}")
            for err in result["errors"]:
                print(f"  ERROR: {err}")

    print("\n== Sound cards ==")
    for card in cards:
        print(f"  {card['card']}: {card['id']} usbid={card['usbid']}")

    # Verdict
    print("\n== Checklist ==")
    checks = []

    def check(ok, text, hint=""):
        checks.append({"ok": ok, "check": text, "hint": hint})
        print(f"  [{'OK' if ok else '!!'}] {text}" + ("" if ok or not hint else f"\n       -> {hint}"))

    check("Raspberry Pi 4" in (system["board"] or ""), "Board is a Raspberry Pi 4",
          "This project needs a Pi 4 (its USB-C port can be a device while USB-A stays host).")
    check(bool(system["usb_device_controllers"]), "USB-C gadget mode is available",
          "Run sudo ./setup/setup-pi.sh, then reboot.")
    check(system["libcomposite_loaded"], "Gadget framework (libcomposite) is loaded",
          "Run sudo ./setup/setup-pi.sh, then reboot.")
    check(not system["xpad_loaded"], "Linux's xpad driver is not loaded",
          "Run sudo ./setup/setup-pi.sh, then reboot. (The probe still works around it.)")
    check(bool(gip_devices), "A device speaking the Xbox controller protocol (GIP) was found",
          "Plug the Razer dongle into a USB-A port and turn the controller on. If it is plugged in "
          "and still not found, the dongle may not speak GIP over USB: send me the report anyway.")
    got_input = any(r.get("packets_by_command", {}).get("INPUT") for r in live.values())
    if gip_devices and not args.no_live:
        check(got_input, "Controller input arrived over GIP while you pressed buttons",
              "Make sure the controller is on and paired with the dongle, then run the probe again. "
              "If it still fails, send me the report: the dongle may need extra start-up messages.")
    astro = [d for d in audio_devices if d["vid"] == ASTRO_VID]
    check(bool(astro), "A50 base station found as a USB sound device",
          "Plug the base station into a USB-A port. If it has a PC/console mode switch, set it to PC.")
    if astro:
        usbids = {f"{d['vid']}:{d['pid']}" for d in astro}
        check(any(c["usbid"] in usbids for c in cards), "Linux created a sound card for the A50",
              "Send me the report: the base station may need a different mode.")

    report = {
        "generated": datetime.datetime.now().isoformat(timespec="seconds"),
        "tool": "probe.py milestone 1",
        "system": system,
        "devices": devices,
        "sound_cards": cards,
        "live_gip": live,
        "checklist": checks,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"probe-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, indent=2))
    sudo_uid = os.environ.get("SUDO_UID")
    if sudo_uid and os.geteuid() == 0:
        # Leave the report owned by the normal user, not root.
        gid = int(os.environ.get("SUDO_GID", sudo_uid))
        for p in (args.out, path):
            os.chown(p, int(sudo_uid), gid)
    print(f"\nReport saved to {path}")


if __name__ == "__main__":
    main()
