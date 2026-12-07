#!/usr/bin/env python3
"""Wake the Xbox over the network (SmartGlass "power on" request).

The Pi 4's USB device driver (dwc2) can't send a USB remote wakeup, so the
bridge can't wake the console the way a wired controller does. Instead, when the
controller is turned on while the console sleeps, the Pi sends the Xbox's local
network power-on packet, the one the Xbox app used to send.

Packet layout (from the open-source xbox-smartglass-core library), UDP port 5050,
all big-endian:
    header:  u16 type, u16 payload length, u16 version (0)
    PowerOnRequest   type 0xDD02, payload: u16 len + Live ID (utf-8) + 0x00
    DiscoveryRequest type 0xDD00, payload: u32 flags, u16 client type,
                                           u16 min version, u16 max version
    DiscoveryResponse 0xDD01: u32 flags, u16 type, name, uuid, u32 last error,
                              u16 len + DER certificate (Live ID = subject CN)

Console requirements: Power mode "Sleep" (not "Energy saver"), and Remote
features enabled (Settings > Devices & connections > Remote features).

One-time setup, with the console ON and on the same network as the Pi:
    python3 -m bridge.xboxwake --discover --save
Then test it with the console asleep:
    python3 -m bridge.xboxwake --wake
"""

import argparse
import json
import socket
import struct
import time
from pathlib import Path

PORT = 5050
BROADCAST = "255.255.255.255"
MULTICAST = "239.255.255.250"
CONFIG = Path(__file__).resolve().parent.parent / "xbox-wake.json"

TYPE_DISCOVERY_REQ = 0xDD00
TYPE_DISCOVERY_RESP = 0xDD01
TYPE_POWER_ON = 0xDD02
CLIENT_ANDROID = 0x8


def _sg_string(s):
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b + b"\x00"


def _message(pkt_type, payload):
    return struct.pack(">HHH", pkt_type, len(payload), 0) + payload


def power_on_packet(liveid):
    return _message(TYPE_POWER_ON, _sg_string(liveid))


def discovery_packet():
    return _message(TYPE_DISCOVERY_REQ,
                    struct.pack(">IHHH", 0, CLIENT_ANDROID, 0, 2))


def _read_sg_string(buf, pos):
    (n,) = struct.unpack_from(">H", buf, pos)
    s = buf[pos + 2:pos + 2 + n].decode("utf-8", "replace")
    return s, pos + 2 + n + 1          # skip the trailing 0x00


def _cert_common_name(der):
    """Live ID = the subject's CN. Minimal DER scan, no crypto library: take the
    last CN (OID 2.5.4.3) in the certificate, since the subject follows the
    issuer."""
    oid = b"\x06\x03\x55\x04\x03"
    cn = None
    pos = der.find(oid)
    while pos != -1:
        p = pos + len(oid)
        if p + 2 <= len(der) and der[p] in (0x0c, 0x13, 0x16):  # UTF8/Printable/IA5
            n = der[p + 1]
            cn = der[p + 2:p + 2 + n].decode("utf-8", "replace")
        pos = der.find(oid, pos + 1)
    return cn


def parse_discovery_response(buf):
    pkt_type, plen, _ = struct.unpack_from(">HHH", buf, 0)
    if pkt_type != TYPE_DISCOVERY_RESP:
        return None
    pos = 6
    flags, ctype = struct.unpack_from(">IH", buf, pos)
    pos += 6
    name, pos = _read_sg_string(buf, pos)
    uuid, pos = _read_sg_string(buf, pos)
    (last_error,) = struct.unpack_from(">I", buf, pos)
    pos += 4
    (clen,) = struct.unpack_from(">H", buf, pos)
    der = buf[pos + 2:pos + 2 + clen]
    return {"name": name, "uuid": uuid, "liveid": _cert_common_name(der),
            "flags": flags, "type": ctype, "last_error": last_error}


def _socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
    return s


def discover(timeout=3.0, address=None):
    """Find consoles on the local network (they must be on, not asleep)."""
    s = _socket()
    s.settimeout(0.25)
    pkt = discovery_packet()
    found = {}
    end = time.monotonic() + timeout
    next_send = 0.0
    while time.monotonic() < end:
        if time.monotonic() >= next_send:
            for addr in filter(None, (BROADCAST, MULTICAST, address)):
                try:
                    s.sendto(pkt, (addr, PORT))
                except OSError:
                    pass
            next_send = time.monotonic() + 0.5
        try:
            data, (ip, _) = s.recvfrom(4096)
        except socket.timeout:
            continue
        try:
            info = parse_discovery_response(data)
        except (struct.error, IndexError):
            info = None
        if info:
            info["address"] = ip
            found[ip] = info
    s.close()
    return list(found.values())


def power_on(liveid, address=None, tries=5):
    """Send the power-on request (broadcast, multicast and, if known, direct)."""
    s = _socket()
    pkt = power_on_packet(liveid)
    sent = 0
    for _ in range(tries):
        for addr in filter(None, (BROADCAST, MULTICAST, address)):
            try:
                s.sendto(pkt, (addr, PORT))
                sent += 1
            except OSError:
                pass
        time.sleep(0.1)
    s.close()
    return sent


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return None


def wake_from_config(tries=5):
    """Power on the saved console. Returns a short status string."""
    cfg = load_config()
    if not cfg or not cfg.get("liveid"):
        return "no xbox-wake.json (run: python3 -m bridge.xboxwake --discover --save)"
    n = power_on(cfg["liveid"], cfg.get("address"), tries=tries)
    return f"sent {n} power-on packets to {cfg.get('name') or cfg['liveid']}"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--discover", action="store_true",
                    help="find consoles on the network (console must be on)")
    ap.add_argument("--save", action="store_true",
                    help="with --discover: save the console to xbox-wake.json")
    ap.add_argument("--address", help="console IP, if broadcast doesn't reach it")
    ap.add_argument("--wake", action="store_true",
                    help="send the power-on request to the saved console")
    args = ap.parse_args()

    if args.discover:
        consoles = discover(address=args.address)
        if not consoles:
            print("No console answered. Is it on (not asleep), on the same network, "
                  "with Remote features enabled?")
            return
        for c in consoles:
            print(f"Found {c['name']} at {c['address']} (Live ID {c['liveid']})")
        if args.save:
            c = consoles[0]
            CONFIG.write_text(json.dumps(
                {"name": c["name"], "address": c["address"], "liveid": c["liveid"]},
                indent=2) + "\n")
            print(f"Saved to {CONFIG}")
    elif args.wake:
        print(wake_from_config(tries=10))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
