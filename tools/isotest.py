#!/usr/bin/env python3
"""Decisive test: can FunctionFS on this Pi expose an ISOCHRONOUS endpoint?

The Xbox streams headset audio over isochronous endpoints. If FunctionFS can
declare one, accept the descriptors, create the endpoint file, and bind to the
UDC, the gadget-audio approach is viable. If it rejects iso, we need another
path (a uac2 configfs function or a kernel module).

Run on the Pi as root (nothing connects to the Xbox; this only tests locally):
    sudo python3 tools/isotest.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bridge import controller_gadget as cg, ffs  # noqa: E402


def audio_iface_descriptors():
    """Interface 1: alt 0 (no endpoints) + alt 1 (iso IN + iso OUT), GIP audio."""
    alt0 = ffs.interface(number=1, num_endpoints=0,
                         cls=0xff, subclass=0x47, protocol=0xd0, alt=0)
    alt1_iface = ffs.interface(number=1, num_endpoints=2,
                              cls=0xff, subclass=0x47, protocol=0xd0, alt=1)
    # iso endpoints, sizes like the dongle's GIP audio interface from the probe
    ep_out = ffs.endpoint(0x02, ffs.XFER_ISO, 228, 1)
    ep_in = ffs.endpoint(0x83, ffs.XFER_ISO, 64, 1)
    return [alt0, alt1_iface, ep_out, ep_in]


def main():
    if os.geteuid() != 0:
        print("needs root: sudo python3 tools/isotest.py", file=sys.stderr)
        sys.exit(1)

    # Reuse the gadget machinery but add the audio interface after the data one.
    def data_iface():
        iface = ffs.interface(0, 2, 0xff, 0x47, 0xd0)
        return [iface,
                ffs.endpoint(0x81, ffs.XFER_INTERRUPT, 64, 4),
                ffs.endpoint(0x01, ffs.XFER_INTERRUPT, 64, 4)]

    descs = data_iface() + audio_iface_descriptors()

    # Monkeypatch the gadget's descriptor builder for this test.
    cg._gip_interface_descriptors = lambda: descs
    print("Trying to create a gadget with an isochronous audio interface...")
    try:
        ep0, udc = cg.setup()
    except Exception as e:  # noqa: BLE001
        print(f"  [!!] kernel REJECTED the descriptors: {e}")
        print("  => FunctionFS cannot expose iso this way. Need uac2/kernel route.")
        cg.teardown()
        sys.exit(2)

    ok = True
    print(f"  [OK] descriptors accepted; gadget bound to {udc}")
    # Endpoint files: ep1 (int IN), ep2 (int OUT), ep3 (iso OUT), ep4 (iso IN)
    for name in ("ep1", "ep2", "ep3", "ep4"):
        exists = (cg.FFS_MOUNT / name).exists()
        print(f"  [{'OK' if exists else '!!'}] endpoint file {name}")
        ok = ok and exists
    bound = (cg.GADGET / "UDC").read_text().strip()
    print(f"  UDC bound: {bound or '(none)'}")

    ep0.close()
    cg.teardown()
    print()
    if ok:
        print("RESULT: ISO_OK - FunctionFS can expose the audio endpoints. "
              "The gadget-audio approach is viable.")
    else:
        print("RESULT: ISO_PARTIAL - descriptors took but an endpoint file is "
              "missing. Needs a closer look.")
    sys.exit(0 if ok else 3)


if __name__ == "__main__":
    main()
