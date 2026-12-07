"""Read USB devices and their raw descriptors from sysfs.

Needs no root access and no extra packages. The raw descriptor bytes are kept
so the bridge can later copy the controller's identity when it presents itself
to the Xbox.
"""

from pathlib import Path

from . import gip

SYSFS_USB = Path("/sys/bus/usb/devices")

DT_DEVICE = 0x01
DT_CONFIG = 0x02
DT_INTERFACE = 0x04
DT_ENDPOINT = 0x05

CLASS_NAMES = {
    0x00: "per-interface",
    0x01: "audio",
    0x02: "comms",
    0x03: "HID",
    0x08: "mass-storage",
    0x09: "hub",
    0x0E: "video",
    0xE0: "wireless",
    0xEF: "misc",
    0xFE: "app-specific",
    0xFF: "vendor-specific",
}

ENDPOINT_TYPES = ("control", "isochronous", "bulk", "interrupt")


def _read(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _interface_drivers(dev_dir):
    drivers = {}
    for intf in sorted(dev_dir.parent.glob(dev_dir.name + ":*")):
        link = intf / "driver"
        drivers[intf.name] = link.resolve().name if link.exists() else None
    return drivers


def parse_descriptors(raw):
    """Walk a device descriptor followed by its configuration descriptors."""
    device = None
    configs = []
    cfg = None
    intf = None
    pos = 0
    while pos + 2 <= len(raw):
        length, dtype = raw[pos], raw[pos + 1]
        if length < 2 or pos + length > len(raw):
            break
        d = raw[pos:pos + length]
        if dtype == DT_DEVICE and length >= 18:
            device = {
                "bcdUSB": f"{d[3]:02x}.{d[2]:02x}",
                "class": d[4],
                "subclass": d[5],
                "protocol": d[6],
                "max_packet_ep0": d[7],
                "num_configurations": d[17],
            }
        elif dtype == DT_CONFIG and length >= 9:
            cfg = {
                "value": d[5],
                "num_interfaces": d[4],
                "attributes": f"0x{d[7]:02x}",
                "max_power_units": d[8],
                "interfaces": [],
            }
            configs.append(cfg)
            intf = None
        elif dtype == DT_INTERFACE and length >= 9 and cfg is not None:
            intf = {
                "number": d[2],
                "alt_setting": d[3],
                "class": d[5],
                "subclass": d[6],
                "protocol": d[7],
                "class_name": CLASS_NAMES.get(d[5], f"0x{d[5]:02x}"),
                "is_gip": (d[5], d[6], d[7]) == (gip.USB_CLASS, gip.USB_SUBCLASS, gip.USB_PROTOCOL),
                "endpoints": [],
                "extra_descriptors_hex": "",
            }
            cfg["interfaces"].append(intf)
        elif dtype == DT_ENDPOINT and length >= 7 and intf is not None:
            addr, attr = d[2], d[3]
            intf["endpoints"].append({
                "address": f"0x{addr:02x}",
                "direction": "in" if addr & 0x80 else "out",
                "type": ENDPOINT_TYPES[attr & 0x03],
                "max_packet": d[4] | (d[5] << 8),
                "interval": d[6],
            })
        elif intf is not None:
            intf["extra_descriptors_hex"] += d.hex()
        pos += length
    return {"device_descriptor": device, "configurations": configs}


def list_devices():
    devices = []
    if not SYSFS_USB.exists():
        return devices
    for dev_dir in sorted(SYSFS_USB.iterdir()):
        if ":" in dev_dir.name:
            continue  # interface entries, not devices
        vid = _read(dev_dir / "idVendor")
        if vid is None:
            continue
        try:
            raw = (dev_dir / "descriptors").read_bytes()
        except OSError:
            raw = b""
        dev = {
            "sysfs_name": dev_dir.name,
            "busnum": int(_read(dev_dir / "busnum") or 0),
            "devnum": int(_read(dev_dir / "devnum") or 0),
            "vid": vid,
            "pid": _read(dev_dir / "idProduct"),
            "bcd_device": _read(dev_dir / "bcdDevice"),
            "usb_version": _read(dev_dir / "version"),
            "speed_mbps": _read(dev_dir / "speed"),
            "manufacturer": _read(dev_dir / "manufacturer"),
            "product": _read(dev_dir / "product"),
            "serial": _read(dev_dir / "serial"),
            "drivers": _interface_drivers(dev_dir),
            "descriptors_hex": raw.hex(),
        }
        dev.update(parse_descriptors(raw))
        devices.append(dev)
    return devices


def interfaces(dev):
    for cfg in dev.get("configurations", []):
        yield from cfg["interfaces"]


def is_gip_device(dev):
    return any(i["is_gip"] for i in interfaces(dev))


def is_audio_device(dev):
    return any(i["class"] == 0x01 for i in interfaces(dev))


def is_hub(dev):
    desc = dev.get("device_descriptor") or {}
    return desc.get("class") == 0x09
