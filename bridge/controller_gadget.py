#!/usr/bin/env python3
"""Milestone 2: make the Pi present itself to the Xbox as the Razer dongle.

This builds a USB gadget that clones the dongle's identity and its GIP data
interface, binds it to the Pi's USB device controller, and speaks the opening
of the GIP handshake (the ANNOUNCE a controller sends on connect).

At this milestone the Xbox should see a controller appear. It will NOT pass the
security check yet: answering that is milestone 3, where we forward the
challenge to the real dongle. Here we just confirm enumeration and log whatever
the host sends.

Run on the Pi as root:
    sudo python3 -m bridge.controller_gadget            # set up and run
    sudo python3 -m bridge.controller_gadget --selftest # set up, verify, tear down
    sudo python3 -m bridge.controller_gadget --down     # tear down only

Nothing here needs the Xbox. Without a host connected to the USB-C port the
gadget binds and waits; --selftest confirms that much. To see it actually
enumerate without the Xbox, plug the Pi's USB-C into a PC (which powers and
hosts it) and watch `lsusb` there.
"""

import argparse
import errno
import os
import select
import signal
import sys
import threading
import time
from pathlib import Path

if __package__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from bridge import ffs, gip
else:
    from . import ffs, gip

GADGET_NAME = "a50bridge"
CONFIGFS = Path("/sys/kernel/config/usb_gadget")
GADGET = CONFIGFS / GADGET_NAME
FFS_INSTANCE = "gip"                      # function name: ffs.gip
FFS_MOUNT = Path("/dev/ffs-a50gip")
LANG = "0x409"

# Cloned from reports/probe-20261206-000533.json (Razer Wolverine V3 Pro dongle)
ID_VENDOR = "0x1532"
ID_PRODUCT = "0x0a3f"
BCD_DEVICE = "0x0101"
BCD_USB = "0x0200"
DEV_CLASS = "0xff"
DEV_SUBCLASS = "0x47"
DEV_PROTOCOL = "0xd0"
EP0_MAX_PACKET = "0x08"
MANUFACTURER = "Razer"
PRODUCT = "Razer Wolverine V3 Pro 2.4"
SERIAL = "0000000000000001"

# The exact ANNOUNCE payload the dongle sent (28 bytes), replayed so the host
# sees the same controller identity (vid 1532, pid 0a3f, fw 1.1.320.7).
ANNOUNCE_PAYLOAD = bytes.fromhex(
    "490fe18b50e0000032153f0a01000100400107000100010001000100"
)


def write(path, value):
    Path(path).write_text(value)


# When True, the gadget also exposes the GIP audio interface (interface 1, iso
# endpoints) so the Xbox can stream headset audio. Relay sets this with --audio.
INCLUDE_AUDIO_INTERFACE = False

# Cap the gadget's USB speed (configfs max_speed), e.g. "full-speed". None keeps
# the UDC default (high-speed on the Pi 4). NOTE: tested 2026-12-06 -- the Xbox
# assigns an address to a full-speed gadget but never configures it (no ENABLE),
# so leave this None. Use HS_ISO_INTERVAL instead to get full-speed-like timing.
MAX_SPEED = None

# High-speed bInterval for the iso audio endpoints. At high-speed the period is
# 2**(bInterval-1) microframes: 1 -> every 125 us (8000 polls/s, which swamped
# dwc2 and corrupted the controller stream); 4 -> every 8 microframes = 1 ms,
# the same cadence as the real (full-speed) dongle's bInterval=1.
HS_ISO_INTERVAL = 4


def _hs_variant(descs):
    """Copy a descriptor list for high-speed, setting iso endpoints' bInterval to
    HS_ISO_INTERVAL. Endpoint descriptors are 7 bytes; byte 3 is bmAttributes
    (low 2 bits == 1 for iso) and byte 6 is bInterval."""
    out = []
    for d in descs:
        if len(d) == 7 and d[1] == ffs.DT_ENDPOINT and (d[3] & 0x03) == 0x01:
            d = d[:6] + bytes([HS_ISO_INTERVAL])
        out.append(d)
    return out


def _gip_interface_descriptors():
    """Interface 0: GIP data, two 64-byte interrupt endpoints.
    Optionally interface 1: GIP audio, iso endpoints (alt 0 = off, alt 1 = on).

    Endpoint order fixes the ep file names: ep1 = data IN, ep2 = data OUT,
    and with audio, ep3 = audio iso OUT (Xbox->us), ep4 = audio iso IN (us->Xbox).
    Addresses are nominal; FunctionFS assigns the real ones.
    """
    iface = ffs.interface(number=0, num_endpoints=2,
                          cls=0xff, subclass=0x47, protocol=0xd0)
    ep_in = ffs.endpoint(0x81, ffs.XFER_INTERRUPT, 64, 4)
    ep_out = ffs.endpoint(0x01, ffs.XFER_INTERRUPT, 64, 4)
    descs = [iface, ep_in, ep_out]
    if INCLUDE_AUDIO_INTERFACE:
        # Interface 1: alt 0 has no endpoints (audio off), alt 1 carries the iso
        # endpoints (audio on). Sizes mirror the dongle's GIP audio interface.
        alt0 = ffs.interface(number=1, num_endpoints=0,
                             cls=0xff, subclass=0x47, protocol=0xd0, alt=0)
        alt1 = ffs.interface(number=1, num_endpoints=2,
                             cls=0xff, subclass=0x47, protocol=0xd0, alt=1)
        # Addresses/sizes match the real dongle's interface 1 alt 1 (read from
        # its descriptors): iso OUT 0x06 @228 B (speaker), iso IN 0x87 @64 B (mic),
        # interval 1. FunctionFS reassigns the actual addresses; these are nominal.
        iso_out = ffs.endpoint(0x06, ffs.XFER_ISO, 228, 1)  # Xbox -> us (speaker)
        iso_in = ffs.endpoint(0x87, ffs.XFER_ISO, 64, 1)    # us -> Xbox (mic)
        descs += [alt0, alt1, iso_out, iso_in]
    return descs


def teardown():
    """Undo setup(), tolerating a partial state. Safe to run any time."""
    if GADGET.exists():
        udc = GADGET / "UDC"
        try:
            if udc.read_text().strip():
                udc.write_text("\n")
        except OSError:
            pass
        link = GADGET / "configs" / "c.1" / f"ffs.{FFS_INSTANCE}"
        if link.is_symlink():
            link.unlink()
    # Unmount FunctionFS before removing the function directory.
    if FFS_MOUNT.is_mount():
        os.system(f"umount {FFS_MOUNT} 2>/dev/null")
    for d in [
        GADGET / "configs" / "c.1" / "strings" / LANG,
        GADGET / "configs" / "c.1",
        GADGET / "functions" / f"ffs.{FFS_INSTANCE}",
        GADGET / "strings" / LANG,
        GADGET,
    ]:
        try:
            d.rmdir()
        except (OSError, FileNotFoundError):
            pass
    if FFS_MOUNT.exists() and not FFS_MOUNT.is_mount():
        try:
            FFS_MOUNT.rmdir()
        except OSError:
            pass


def available_udc():
    udcs = sorted(p.name for p in Path("/sys/class/udc").iterdir())
    if not udcs:
        raise RuntimeError("no USB device controller found (is gadget mode on?)")
    return udcs[0]


def setup():
    """Create the gadget, write the FFS descriptors, bind to the UDC.

    Returns an open ep0 file. The endpoint files ep1 (IN) and ep2 (OUT) exist
    once this returns.
    """
    os.system("modprobe libcomposite 2>/dev/null")
    teardown()  # clean slate

    GADGET.mkdir(parents=True)
    write(GADGET / "idVendor", ID_VENDOR)
    write(GADGET / "idProduct", ID_PRODUCT)
    write(GADGET / "bcdDevice", BCD_DEVICE)
    write(GADGET / "bcdUSB", BCD_USB)
    write(GADGET / "bDeviceClass", DEV_CLASS)
    write(GADGET / "bDeviceSubClass", DEV_SUBCLASS)
    write(GADGET / "bDeviceProtocol", DEV_PROTOCOL)
    try:
        write(GADGET / "bMaxPacketSize0", EP0_MAX_PACKET)
    except OSError:
        pass  # some controllers fix this; not worth failing over
    if MAX_SPEED:
        try:
            write(GADGET / "max_speed", MAX_SPEED)
            print(f"Gadget speed capped at {MAX_SPEED}.")
        except OSError as e:
            print(f"WARNING: could not set max_speed={MAX_SPEED} ({e}); "
                  "running at the UDC default speed.")

    strings = GADGET / "strings" / LANG
    strings.mkdir(parents=True)
    write(strings / "manufacturer", MANUFACTURER)
    write(strings / "product", PRODUCT)
    write(strings / "serialnumber", SERIAL)

    config = GADGET / "configs" / "c.1"
    (config / "strings" / LANG).mkdir(parents=True)
    write(config / "strings" / LANG / "configuration", "GIP")
    write(config / "MaxPower", "500")
    # 0xa0 = bus-powered + REMOTE WAKEUP, exactly like the real dongle. Without
    # the wakeup bit the Xbox won't let us wake it from standby.
    write(config / "bmAttributes", "0xa0")

    (GADGET / "functions" / f"ffs.{FFS_INSTANCE}").mkdir(parents=True)

    FFS_MOUNT.mkdir(parents=True, exist_ok=True)
    rc = os.system(f"mount -t functionfs {FFS_INSTANCE} {FFS_MOUNT}")
    if rc != 0:
        raise RuntimeError(f"mounting functionfs failed (rc={rc})")

    ep0 = open(FFS_MOUNT / "ep0", "r+b", buffering=0)
    fs_descs = _gip_interface_descriptors()
    ep0.write(ffs.build_descriptors(fs=fs_descs, hs=_hs_variant(fs_descs)))
    ep0.write(ffs.build_strings())  # no function-level strings

    # Link the function into the config, then bind to the controller.
    (config / f"ffs.{FFS_INSTANCE}").symlink_to(
        GADGET / "functions" / f"ffs.{FFS_INSTANCE}")
    udc = available_udc()
    write(GADGET / "UDC", udc)
    return ep0, udc


class Bridge:
    def __init__(self, ep0):
        self.ep0 = ep0
        self.ep_in = None
        self.ep_out = None
        self.enabled = threading.Event()
        self.host_responded = threading.Event()
        self.stop = threading.Event()

    def open_endpoints(self):
        self.ep_in = open(FFS_MOUNT / "ep1", "wb", buffering=0)
        self.ep_out = open(FFS_MOUNT / "ep2", "rb", buffering=0)

    def announce_loop(self):
        """Resend ANNOUNCE until the host responds, like the real dongle."""
        seq = 1
        while not self.stop.is_set() and not self.host_responded.is_set():
            if not self.enabled.wait(timeout=0.5):
                continue
            pkt = gip.build_packet(gip.CMD_ANNOUNCE, gip.OPT_INTERNAL,
                                   seq, ANNOUNCE_PAYLOAD)
            try:
                self.ep_in.write(pkt)
                print(f"  -> ANNOUNCE seq={seq}")
            except OSError as e:
                if e.errno not in (errno.ESHUTDOWN, errno.EAGAIN, errno.EINVAL):
                    print(f"  ANNOUNCE write error: {e}")
            seq = (seq + 1) & 0xff
            self.stop.wait(0.5)

    def reader_loop(self):
        """Log whatever the host sends to us on the OUT endpoint."""
        while not self.stop.is_set():
            if not self.enabled.wait(timeout=0.5):
                continue
            try:
                data = self.ep_out.read(64)
            except OSError as e:
                if e.errno in (errno.ESHUTDOWN, errno.EAGAIN):
                    time.sleep(0.05)
                    continue
                print(f"  OUT read error: {e}")
                time.sleep(0.1)
                continue
            if not data:
                continue
            self.host_responded.set()
            decoded = gip.parse_packet(bytes(data))
            name = decoded["command_name"] if decoded else "?"
            print(f"  <- host {name}: {bytes(data).hex()}")

    def run(self):
        threading.Thread(target=self.announce_loop, daemon=True).start()
        threading.Thread(target=self.reader_loop, daemon=True).start()
        print("Waiting for the host (Xbox or PC) to enable the configuration...")
        print("Press Ctrl-C to stop and tear down.\n")
        while not self.stop.is_set():
            r, _, _ = select.select([self.ep0], [], [], 0.5)
            if not r:
                continue
            try:
                buf = self.ep0.read(ffs.EVENT_SIZE * 8)
            except OSError as e:
                if e.errno == errno.EAGAIN:
                    continue
                raise
            for etype, name, setup in ffs.parse_events(buf):
                print(f"[event] {name}" + (f" {setup}" if setup else ""))
                if etype == ffs.EVENT_ENABLE:
                    self.enabled.set()
                elif etype == ffs.EVENT_DISABLE:
                    self.enabled.clear()
                elif etype == ffs.EVENT_SETUP and setup:
                    # ep0 needs the control transfer acknowledged; a zero-length
                    # status reply clears standard no-data requests.
                    try:
                        if setup["bmRequestType"] & 0x80:
                            self.ep0.write(b"")
                        else:
                            self.ep0.read(setup["wLength"] or 0)
                    except OSError:
                        pass


def selftest(ep0, udc):
    ok = True
    print("\n== Self-test (no host needed) ==")
    for name in ("ep1", "ep2"):
        exists = (FFS_MOUNT / name).exists()
        print(f"  [{'OK' if exists else '!!'}] endpoint file {name} created")
        ok = ok and exists
    bound = (GADGET / "UDC").read_text().strip()
    print(f"  [{'OK' if bound == udc else '!!'}] gadget bound to UDC: {bound or '(none)'}")
    ok = ok and bound == udc
    print("  (No ENABLE will arrive until a host is connected to the USB-C port.)")
    print(f"\n  Self-test {'PASSED' if ok else 'FAILED'}.")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true",
                    help="set up, verify descriptors/bind, then tear down")
    ap.add_argument("--down", action="store_true", help="tear down and exit")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print("This needs root: re-run with sudo", file=sys.stderr)
        sys.exit(1)

    if args.down:
        teardown()
        print("Torn down.")
        return

    ep0, udc = setup()
    print(f"Gadget '{GADGET_NAME}' created and bound to {udc}.")
    print(f"  Identity: {ID_VENDOR}:{ID_PRODUCT} '{PRODUCT}'")

    if args.selftest:
        try:
            ok = selftest(ep0, udc)
        finally:
            ep0.close()
            teardown()
            print("  Torn down.")
        sys.exit(0 if ok else 1)

    bridge = Bridge(ep0)
    bridge.open_endpoints()

    def handle_signal(signum, frame):
        bridge.stop.set()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        bridge.run()
    finally:
        bridge.stop.set()
        for f in (bridge.ep_in, bridge.ep_out, ep0):
            try:
                f and f.close()
            except OSError:
                pass
        teardown()
        print("\nTorn down.")


if __name__ == "__main__":
    main()
